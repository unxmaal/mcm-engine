"""Build, install and time the Go hook binary (#294)."""
from __future__ import annotations

import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import zipfile
from pathlib import Path
from typing import Iterable, Optional, Sequence

TARGETS = (("linux", "amd64"), ("linux", "arm64"), ("darwin", "amd64"), ("darwin", "arm64"),
           ("windows", "amd64"), ("windows", "arm64"))
RELEASE_URL = "https://github.com/unxmaal/mcm-engine/releases/download"
SUMS = "SHA256SUMS"
EVENTS = {"PreToolUse": "hook", "SessionStart": "session-start", "SessionEnd": "session-end",
          "PreCompact": "pre-compact", "UserPromptSubmit": "user-prompt-submit",
          "PostToolUseFailure": "post-tool-use-failure"}
_ARCH = {"x86_64": "amd64", "amd64": "amd64", "arm64": "arm64", "aarch64": "arm64"}


class HookBinaryError(RuntimeError):
    pass


def asset_name(goos: str, goarch: str) -> str:
    return f"mcm-hook-{goos}-{goarch}" + (".exe" if goos == "windows" else "")


def host_target() -> tuple[str, str]:
    goos = platform.system().lower()
    arch = _ARCH.get(platform.machine().lower())
    if goos not in {o for o, _ in TARGETS} or not arch:
        raise HookBinaryError(f"no hook binary for {platform.system()} {platform.machine()}")
    return goos, arch


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def build(src: Path, out: Path, *, version: str,
          targets: Iterable[tuple[str, str]] = TARGETS, go: str = "go") -> list[Path]:
    """Cross-compile the hook for each target into ``out`` and write SHA256SUMS."""
    out = Path(out).resolve()
    out.mkdir(parents=True, exist_ok=True)
    built = []
    for goos, goarch in targets:
        dest = out / asset_name(goos, goarch)
        p = subprocess.run(
            [go, "build", "-trimpath", "-ldflags", f"-s -w -X main.version={version}", "-o", str(dest), "."],
            cwd=str(src), capture_output=True, text=True, encoding="utf-8", errors="replace",
            env={**os.environ, "CGO_ENABLED": "0", "GOOS": goos, "GOARCH": goarch, "GOFLAGS": "-buildvcs=false"})
        if p.returncode != 0:
            raise HookBinaryError(f"go build failed for {goos}/{goarch}: {p.stderr.strip()[-2000:]}")
        built.append(dest)
    lines = [f"{_sha256(p)}  {p.name}" for p in sorted(built, key=lambda p: p.name)]
    (out / SUMS).write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    return built


def _fetch(source: str, timeout: float) -> bytes:
    if "://" not in source:
        try:
            return Path(source).read_bytes()
        except OSError as e:
            raise HookBinaryError(f"cannot read {source}: {e.strerror or e}") from e
    try:
        with urllib.request.urlopen(source, timeout=timeout) as resp:
            return resp.read()
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise HookBinaryError(f"download failed for {source}: {e}") from e


def install(dest_dir: Path, *, version: str, from_dir: Optional[Path] = None,
            base_url: str = RELEASE_URL, target: Optional[tuple[str, str]] = None,
            timeout: float = 30.0) -> Path:
    """Put the hook binary for ``target`` in ``dest_dir`` after its checksum matches."""
    goos, goarch = target or host_target()
    asset = asset_name(goos, goarch)
    root = str(from_dir) if from_dir is not None else f"{base_url}/v{version}"
    sep = "/" if "://" in root else os.sep
    sums = _fetch(f"{root}{sep}{SUMS}", timeout).decode("utf-8", "replace")
    want = {name: digest for digest, name in
            (line.split("  ", 1) for line in sums.split("\n") if "  " in line)}.get(asset)
    data = _fetch(f"{root}{sep}{asset}", timeout)
    if not want or hashlib.sha256(data).hexdigest() != want:
        raise HookBinaryError(f"checksum does not match for {asset}; nothing installed")
    dest_dir = Path(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / ("mcm-hook.exe" if goos == "windows" else "mcm-hook")
    fd, tmp = tempfile.mkstemp(dir=str(dest_dir), prefix=".mcm-hook.")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.chmod(tmp, 0o755)
        os.replace(tmp, dest)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return dest


PREPARED_BLOCKING = ("PreToolUse", "UserPromptSubmit")
PREPARED_EVENTS = PREPARED_BLOCKING + ("SessionStart",)
PREPARE_ON = ("UserPromptSubmit", "PostToolUse")


def hook_plan(prepared: bool = False, wake: bool = False) -> dict[str, list[dict]]:
    """Per event, the hook handlers to wire: each is a handler with ``args`` where its command goes.
    The settings block and the plugin's hooks file are both rendered from this (#304)."""
    if wake and not prepared:
        raise ValueError("the wake hook needs prepared mode")
    plan = {event: [{"type": "command", "timeout": 5,
                     "args": (["prepared"] if prepared and event in PREPARED_EVENTS else []) + [command]}]
            for event, command in EVENTS.items()}
    if prepared:
        background = {"type": "command", "args": ["prepare"], "async": True, "timeout": 15}
        for event in PREPARE_ON:
            plan.setdefault(event, []).append(dict(background))
        for event, command in (("Stop", "stop"), ("SubagentStart", "subagent-start"), ("SubagentStop", "subagent-stop")):
            plan[event] = [{"type": "command", "timeout": 5, "args": ["prepared", command]}]
    if wake:
        on_prompt = plan["UserPromptSubmit"]
        on_prompt[-1] = {**background, "args": ["noscan", "prepare"]}
        on_prompt.append({"type": "command", "args": ["prepared", "cognition-wake"], "asyncRewake": True, "timeout": 15})
    return plan


def _render(plan: dict[str, list[dict]], command) -> dict:
    return {"hooks": {event: [{"hooks": [{k: v for key, value in h.items()
                                          for k, v in (command(value) if key == "args" else {key: value}).items()}
                                         for h in handlers]}]
                      for event, handlers in plan.items()}}


def render_shell(plan: dict[str, list[dict]], binary: Path) -> dict:
    """Shell form: one quoted command line per handler, as settings.json takes it."""
    exe = f'"{binary.as_posix()}"'
    return _render(plan, lambda args: {"command": " ".join([exe, *args])})


def render_exec(plan: dict[str, list[dict]], binary: str) -> dict:
    """Exec form: the binary and its argument list, so no shell runs on any system."""
    return _render(plan, lambda args: {"command": binary, "args": list(args)})


def settings_snippet(binary: Path, prepared: bool = False, wake: bool = False) -> dict:
    """The settings.json hooks block that runs every hook command through ``binary``. With ``prepared``
    the blocking hooks read a local file and a background ``prepare`` fills it (#297). With ``wake`` a
    rewake hook may give the model a turn nobody asked for, so it is never added unasked (#301)."""
    return render_shell(hook_plan(prepared, wake), binary)


PLUGIN_SUMS = "SHA256SUMS.plugins"
PLUGIN_ROOT = "${CLAUDE_PLUGIN_ROOT}"
PLUGIN_DIR = "libexec"
MARKETPLACE = "mcm-engine"
OWNER = "unxmaal"
HOMEPAGE = "https://github.com/unxmaal/mcm-engine"
PLUGIN_SAYS = "mcm-engine hook for {goos} {goarch}: looks things up in the knowledge base before a tool call needs them."
_ZIP_TIME = (1980, 1, 1, 0, 0, 0)


def plugin_name(goos: str, goarch: str) -> str:
    return f"mcm-hook-{goos}-{goarch}"


def _plugin_binary(goos: str) -> str:
    return "mcm-hook.exe" if goos == "windows" else "mcm-hook"


def plugin_plan(plan: dict[str, list[dict]]) -> dict[str, list[dict]]:
    """The same handlers in the form that leaves prepared mode to the PREPARED switch."""
    return {event: [{**h, "args": ["plugin", *(a for a in h["args"] if a != "prepared")]} for h in handlers]
            for event, handlers in plan.items()}


def plugin_hooks(goos: str, wake: bool = False) -> dict:
    """The plugin's hooks/hooks.json: every event of the prepared plan, run from the plugin's own directory."""
    return {"description": "mcm-engine hook",
            **render_exec(plugin_plan(hook_plan(True, wake)), f"{PLUGIN_ROOT}/{PLUGIN_DIR}/{_plugin_binary(goos)}")}


def switches(src: Path) -> dict:
    """The hook's own list of stage switches, plugin options and other settings (hook/switches.json)."""
    try:
        return json.loads((Path(src) / "switches.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise HookBinaryError(f"cannot read the switch list in {src}: {e}") from e


def format_switches(stages: Sequence[dict]) -> str:
    head = ("stage", "issue", "switch", "default", "acceptance", "values")
    rows = [(s["stage"], f"#{s['issue']}", f"MCM_{s['switch']}", s["default"] + (" (stage on)" if s["on_by_default"] else ""),
             s["acceptance"], s["values"]) for s in stages]
    widths = [max(len(r[i]) for r in [head, *rows]) for i in range(len(head) - 1)]
    lines = []
    for row, stage in zip([head, *rows], [None, *stages]):
        lines.append("  ".join([*(c.ljust(w) for c, w in zip(row, widths)), row[-1]]).rstrip())
        if stage:
            lines.append(f"       {stage['evidence']}" + (f" {stage['note']}" if stage["note"] else ""))
    return "\n".join(lines)


MCP_SERVER = "mcm-engine"


def mcp_snippet(binary: str, *before: str) -> dict:
    """The MCP server entry that starts the adapter as a command: no address and no token in it (#455)."""
    return {"mcpServers": {MCP_SERVER: {"command": binary, "args": [*before, "mcp"]}}}


def plugin_manifest(goos: str, goarch: str, version: str, options: Sequence[dict] = ()) -> dict:
    config = {o["name"].lower(): {"type": "string", "title": o["title"], "description": o["description"],
                                  **({"sensitive": True} if o.get("sensitive") else {})} for o in options}
    return {"name": plugin_name(goos, goarch), "version": version,
            "description": PLUGIN_SAYS.format(goos=goos, goarch=goarch),
            "author": {"name": OWNER}, "homepage": HOMEPAGE, "repository": HOMEPAGE, "license": "MIT",
            **mcp_snippet(f"{PLUGIN_ROOT}/{PLUGIN_DIR}/{_plugin_binary(goos)}", "plugin"),
            **({"userConfig": config} if config else {})}


def link_state(binary: Path, timeout: float = 30.0) -> dict:
    """What the installed hook says of this machine's link (`status --json`); path unknown when it cannot say."""
    try:
        ran = subprocess.run([str(binary), "status", "--json"], capture_output=True, text=True, encoding="utf-8",
                             errors="replace", timeout=timeout)
        said = json.loads(ran.stdout)
    except (OSError, ValueError, subprocess.SubprocessError):
        return {"path": "unknown"}
    return said if isinstance(said, dict) and isinstance(said.get("path"), str) else {"path": "unknown"}


def link_guidance(binary: Path, state: dict) -> str:
    """What to tell the person who just installed the hook about the agent's MCP server. Nothing is written."""
    exe = Path(binary).as_posix()
    if state.get("path") == "paired":
        said = (f"This machine is paired with {state.get('server', 'the server')}. For the agent's own calls, put "
                "this in the project's .mcp.json (or in the host's MCP settings); it needs no address and no token:\n"
                + json.dumps(mcp_snippet(exe)))
        if state.get("old_address_still_set"):
            said += (f"\n{state['old_address_still_set']} here still has an entry with a \"url\": take that entry "
                     "out when you add the one above, or the agent keeps using the old address.")
        else:
            said += "\nAn entry there with a \"url\" for this server is the old address: take it out when you add this one."
        return said
    if state.get("path") == "unknown":
        return (f"Whether this machine is paired could not be told. `{exe} status` says, and names the next step.")
    return ("This machine is not paired with a server yet, so nothing is given for .mcp.json. To pair it: on the "
            f"server run `mcm-engine pair --name NAME`, which prints one line; here run `{exe} pair` and paste it. "
            "Then run install-hook again for the lines to add. Until then an existing \"url\" entry keeps working "
            "in this release.")


def _json_bytes(doc: dict) -> bytes:
    return (json.dumps(doc, indent=2) + "\n").encode("utf-8")


MARKET_SAYS = "The mcm-engine hook, one plugin per system. Install the one that matches this machine."


def repo_marketplace(version: str) -> dict:
    """The marketplace the repository itself serves: each plugin is that release's zip, no checksum (#304)."""
    return {"name": MARKETPLACE, "owner": {"name": OWNER}, "description": MARKET_SAYS,
            "plugins": [{"name": plugin_name(goos, goarch),
                         "source": {"source": "archive",
                                    "url": f"{RELEASE_URL}/v{version}/{plugin_name(goos, goarch)}.zip"},
                         "version": version, "description": PLUGIN_SAYS.format(goos=goos, goarch=goarch)}
                        for goos, goarch in TARGETS]}


def _zip(dest: Path, files: dict[str, bytes]) -> None:
    """A zip whose bytes depend on the file contents only: fixed order, times and modes."""
    with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as z:
        for name in sorted(files):
            info = zipfile.ZipInfo(name, _ZIP_TIME)
            info.create_system = 3
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = (0o100755 if name.startswith(PLUGIN_DIR + "/") else 0o100644) << 16
            z.writestr(info, files[name], compresslevel=9)


def parse_targets(text: str) -> list[tuple[str, str]]:
    """``all`` or a comma list of os/arch, each of which must be a release target."""
    if text.strip() in ("", "all"):
        return list(TARGETS)
    picked = []
    for item in text.split(","):
        pair = tuple(item.strip().split("/"))
        if pair not in TARGETS:
            raise HookBinaryError(f"{item.strip()} is not a hook target; the targets are "
                                  + ", ".join(f"{o}/{a}" for o, a in TARGETS))
        picked.append(pair)
    return picked


def plugin_build(src: Path, out: Path, *, version: str, targets: Iterable[tuple[str, str]] = TARGETS,
                 base_url: str = "", wake: bool = False, dist: Optional[Path] = None, go: str = "go") -> list[Path]:
    """One Claude Code plugin directory and zip per target, their checksums and a marketplace file (#304).
    With ``base_url`` the marketplace names each zip there by its checksum; without, each directory beside it."""
    targets = list(targets)
    options = switches(src)["options"]
    out = Path(out).resolve()
    out.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        if dist is None:
            dist = Path(tmp)
            build(src, dist, version=version, targets=targets, go=go)
        zips, entries = [], []
        for goos, goarch in targets:
            name, asset = plugin_name(goos, goarch), Path(dist) / asset_name(goos, goarch)
            try:
                binary = asset.read_bytes()
            except OSError as e:
                raise HookBinaryError(f"no binary {asset.name} to package: {e.strerror or e}") from e
            files = {".claude-plugin/plugin.json": _json_bytes(plugin_manifest(goos, goarch, version, options)),
                     "hooks/hooks.json": _json_bytes(plugin_hooks(goos, wake)),
                     f"{PLUGIN_DIR}/{_plugin_binary(goos)}": binary}
            root = out / name
            if root.exists():
                shutil.rmtree(root)
            for rel, data in files.items():
                path = root / rel
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(data)
                os.chmod(path, 0o755 if rel.startswith(PLUGIN_DIR + "/") else 0o644)
            _zip(out / f"{name}.zip", files)
            zips.append(out / f"{name}.zip")
            digest = _sha256(zips[-1])
            source = ({"source": "archive", "url": f"{base_url.rstrip('/')}/{name}.zip", "sha256": digest}
                      if base_url else f"./{name}")
            entries.append({"name": name, "source": source, "version": version,
                            "description": PLUGIN_SAYS.format(goos=goos, goarch=goarch)})
    lines = [f"{_sha256(p)}  {p.name}" for p in sorted(zips, key=lambda p: p.name)]
    (out / PLUGIN_SUMS).write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    market = {"name": MARKETPLACE, "owner": {"name": OWNER},
              "description": MARKET_SAYS,
              "plugins": entries}
    local, hosted = out / ".claude-plugin" / "marketplace.json", out / "marketplace.json"
    stale, dest = (local, hosted) if base_url else (hosted, local)
    stale.unlink(missing_ok=True)
    if stale is local and local.parent.is_dir() and not any(local.parent.iterdir()):
        local.parent.rmdir()
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(_json_bytes(market))
    return zips


def _bench_events(cwd: Path) -> dict[str, tuple[dict, str]]:
    """Per command: an event that makes the hook do work, and the file that work leaves."""
    base = {"session_id": "bench", "cwd": str(cwd)}
    parent = {**base, "session_id": PARENT, "transcript_path": str(cwd / "parent.jsonl")}
    state, events = ".claude/mcp-enforcement-state.json", ".claude/mcp-enforcement-events.jsonl"
    return {
        "hook": ({**base, "tool_name": "Edit", "tool_input": {
            "file_path": str(cwd / "src" / "app.py"), "old_string": "a = 1", "new_string": "a = 2\n# why"}}, state),
        "session-start": ({**base, "source": "compact"}, state),
        "session-end": ({**base, "transcript_path": str(cwd / "transcript.jsonl")}, state),
        "pre-compact": ({**base, "trigger": "auto"}, state),
        "user-prompt-submit": ({**base, "prompt": "do the same thing as last time"}, events),
        "post-tool-use-failure": ({**base, "tool_name": "Bash",
                                  "error": "Exit code 1\nbash: frobnicate_widget: command not found"}, state),
        "prepared hook": ({**base, "tool_name": "Write", "tool_input": {
            "file_path": str(cwd / "Dockerfile"), "content": "FROM python:3.12-slim\n"}}, state),
        "prepared hook feedback": ({**base, "session_id": FEEDBACK, "tool_name": "Write", "tool_input": {
            "file_path": str(cwd / "Dockerfile"), "content": "FROM python:3.12-slim\n"}}, state),
        "prepare": ({**base, "hook_event_name": "UserPromptSubmit", "prompt": "Write a Dockerfile for the uploader",
                     "transcript_path": str(cwd / "transcript.jsonl")}, ".claude/mcm-picture/bench.json"),
        "prepared stop": ({**base, "hook_event_name": "Stop", "transcript_path": str(cwd / "transcript.jsonl")},
                          ".claude/mcm-picture/bench.json"),
        "prepared subagent-start": ({**parent, "hook_event_name": "SubagentStart", "agent_id": "a1",
                                     "agent_type": "general-purpose"}, events),
        "prepared subagent-stop": ({**parent, "hook_event_name": "SubagentStop", "agent_id": "a1", "agent_type": "general-purpose",
                                    "agent_transcript_path": str(cwd / "transcript.jsonl")}, ".claude/mcm-picture/bench-parent_a1.json"),
        "prepared session-start": ({**parent, "hook_event_name": "SessionStart", "source": "compact"}, state),
    }


GO_ONLY = ("prepared hook", "prepared hook feedback", "prepare", "prepared stop", "prepared subagent-start", "prepared subagent-stop",
           "prepared session-start")
SAYS = {"prepared subagent-start": b"From the parent session", "prepared session-start": b"Still failing",
        "prepared hook feedback": b"Lessons matching this action"}
PARENT = "bench-parent"
FEEDBACK = "bench-feedback"
USEFULNESS_MAX = 2000
BENCH_EVENTS = tuple(EVENTS.values()) + GO_ONLY


def _full_candidates(cwd: Path, session: str = "bench", ask: str = "") -> None:
    """A candidates file as large as prepare ever writes, so the prepared hook is timed at its worst."""
    block = ("[RULE #{n}] Every Dockerfile sets USER 65532 before CMD (containers)\n"
             "  A Dockerfile that ends as root fails the image scan. Fix: add USER 65532 before CMD.\n")
    texts = ["\n".join(block.format(n=q * 10 + i) for i in range(8)) for q in range(8)]
    path = cwd / ".claude" / "mcm-picture" / f"{session}.cand.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"version": 1, "at": time.time(), "ask": ask, "ms": 0, "entries": [],
                                "queries": [f"q{q}" for q in range(8)], "texts": texts}), encoding="utf-8")


def full_usefulness(now: float = 0.0) -> dict:
    """A usefulness file as large as the hook keeps: the bench candidates with a history, the rest filler."""
    entries = {f"rule:{n}": {"s": 5 + n % 7, "e": n % 3, "t": now - 60.0, "h": f"{n:08x}"} for n in range(64)}
    entries.update({f"negative:{100000 + n}": {"s": 12, "e": 3, "t": now - 3600.0, "h": f"{n:08x}"}
                    for n in range(USEFULNESS_MAX - len(entries))})
    return {"version": 1, "at": now, "entries": entries}


def _forget_sessions(cwd: Path) -> None:
    """No session has been shown anything yet, so the admission runs in full on every timed call."""
    state = cwd / ".claude" / "mcp-enforcement-state.json"
    if state.exists():
        os.remove(state)


BENCH_AS = {"prepared hook feedback": (["prepared", "hook"], {"MCM_FEEDBACK": "live"}, _forget_sessions)}


def _parent_session(cwd: Path, hook_cmd: Sequence[str], env: dict) -> None:
    """A parent session with an open failure, a file in play and full candidates, pictured by the hook itself."""
    ask = "Write a Dockerfile for the uploader"
    records = [{"type": "user", "message": {"content": ask}}]
    for i in range(3):
        records += [
            {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": f"t{i}", "name": "Bash", "input": {
                "command": f"uv run pytest tests/test_{i}.py -q"}}]}},
            {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": f"t{i}", "is_error": True, "content":
                                                      f"Exit code 1\nFAILED tests/test_{i}.py::test_x - KeyError: 'tier'"}]}}]
    records += [
        {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "e1", "name": "Edit", "input": {
            "file_path": str(cwd / "Dockerfile"), "old_string": "a", "new_string": "b"}}]}},
        {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "e1", "content": "ok"}]}}]
    (cwd / "parent.jsonl").write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8", newline="\n")
    event = {"session_id": PARENT, "cwd": str(cwd), "transcript_path": str(cwd / "parent.jsonl")}
    subprocess.run([*hook_cmd, "picture"], input=json.dumps(event).encode("utf-8"), capture_output=True, env=env)
    _full_candidates(cwd, PARENT, ask)


COGNITION_BENCH = ("prepared user-prompt-submit", "prepared user-prompt-submit live")
_COGNITION_FILES = (".claude/mcm-cognition.json", ".claude/mcm-picture/cognition.json")


def _full_cognition(cwd: Path) -> None:
    """A scan file as large as the hook keeps, and no ledger, so every run takes the whole path to a notice."""
    cands = [{"version": 1, "producer": "changed_basis", "fact_type": "basis_replaced",
              "references": [f"knowledge#{4100 + i}", f"rule#{1200 + i}", f"rule#{3100 + i}"],
              "observed_at": "2026-12-15T00:00:00+00:00", "evidence_at": "2026-12-12T09:00:00+00:00",
              "expires_at": "2099-01-01T00:00:00+00:00", "confidence": "verified", "urgency": "invalidated",
              "template": "basis.decision_replaced", "fingerprint": f"{i:016x}",
              "params": {"decision": f"knowledge#{4100 + i}", "basis": f"rule#{1200 + i}", "successor": f"rule#{3100 + i}"},
              "labels": {f"knowledge#{4100 + i}": "Release path for the uploader", f"rule#{3100 + i}": "Deploys go through the canary ring"}}
             for i in range(16)]
    ledger, scan = (cwd / name for name in _COGNITION_FILES)
    if ledger.exists():
        os.remove(ledger)
    scan.parent.mkdir(parents=True, exist_ok=True)
    picture = scan.parent / "bench.json"
    if picture.exists():
        (scan.parent / "bench-quiet.json").write_bytes(picture.read_bytes())
    now = time.time()
    scan.write_text(json.dumps({"version": 1, "at": now, "tried": now, "fails": 0, "scans": 1, "scan": "bench", "status": "ok",
                                "cursor": "1:knowledge:9:0", "candidates": cands}), encoding="utf-8")


def bench(hook_cmd: Sequence[str], *, runs: int = 40, warmup: int = 5, cognition: bool = False) -> dict[str, dict]:
    """Wall time per command with no server: process start, state read and write. With ``cognition``
    also the prepared prompt hook, off and live (#301); the live case reaches a notice on every run."""
    env = {k: v for k, v in os.environ.items() if not k.startswith(("MCM_", "CLAUDE"))}
    rep = {}
    with tempfile.TemporaryDirectory() as tmp:
        cwd = Path(tmp).resolve()
        (cwd / ".git").mkdir()
        usage = json.dumps({"message": {"usage": {"input_tokens": 1200, "output_tokens": 300}}})
        (cwd / "transcript.jsonl").write_text((usage + "\n") * 500, encoding="utf-8", newline="\n")
        env.update(HOME=str(cwd), USERPROFILE=str(cwd))
        _full_candidates(cwd)
        _full_candidates(cwd, FEEDBACK)
        (cwd / ".claude" / "mcm-usefulness.json").write_text(json.dumps(full_usefulness(time.time())), encoding="utf-8")
        is_go = subprocess.run([*hook_cmd, "version"], input=b"", capture_output=True,
                               env=env).stdout.startswith(b"mcm-hook")
        if is_go:
            _parent_session(cwd, hook_cmd, env)
        cases = {}
        for name, (event, leaves) in _bench_events(cwd).items():
            args, extra, before = BENCH_AS.get(name, (name.split(), {}, None))
            cases[name] = (args, event, leaves, extra, before)
        if cognition and is_go:
            prompt = {"session_id": "bench-quiet", "cwd": str(cwd), "hook_event_name": "UserPromptSubmit",
                      "prompt": "tidy the changelog"}
            off, live = COGNITION_BENCH
            cases[off] = (off.split(), prompt, ".git", {}, None)
            cases[live] = (off.split(), prompt, _COGNITION_FILES[0], {"MCM_COGNITION": "live"}, _full_cognition)
        for command, (args, event, leaves, extra, before) in cases.items():
            if command in GO_ONLY and not is_go:
                continue
            raw = json.dumps(event).encode("utf-8")
            times = []
            for i in range(warmup + runs):
                if before:
                    before(cwd)
                t0 = time.perf_counter()
                p = subprocess.run([*hook_cmd, *args], input=raw, capture_output=True, env={**env, **extra})
                elapsed = (time.perf_counter() - t0) * 1000.0
                says = SAYS.get(command, b"MCM observation" if before else b"")
                if p.returncode != 0 or not (cwd / leaves).exists() or says not in p.stdout:
                    raise HookBinaryError(f"{command}: the hook did not do its work (exit {p.returncode})")
                if i >= warmup:
                    times.append(elapsed)
            times.sort()
            rep[command] = {"runs": runs, "p50_ms": round(times[len(times) // 2], 3),
                            "p95_ms": round(times[min(len(times) - 1, int(len(times) * 0.95))], 3),
                            "max_ms": round(times[-1], 3)}
    return rep


def start_ms(hook_cmd: Sequence[str], *, runs: int = 40) -> float:
    """Median wall time to start the hook and have it do nothing."""
    times = []
    for _ in range(runs):
        t0 = time.perf_counter()
        subprocess.run([*hook_cmd, "version"], input=b"", capture_output=True)
        times.append((time.perf_counter() - t0) * 1000.0)
    return round(sorted(times)[len(times) // 2], 3)


def over_budget(rep: dict[str, dict], budget_ms: float) -> list[str]:
    return [name for name, r in rep.items() if r["p50_ms"] > budget_ms]


def format_bench(rep: dict[str, dict], budget_ms: Optional[float] = None,
                 start: Optional[float] = None) -> str:
    lines = [f"{'command':<24}{'p50 ms':>9}{'p95 ms':>9}{'max ms':>9}"]
    if start is not None:
        lines.append(f"{'(start only)':<24}{start:>9.1f}")
    for name, r in rep.items():
        mark = "  over" if budget_ms is not None and r["p50_ms"] > budget_ms else ""
        lines.append(f"{name:<24}{r['p50_ms']:>9.1f}{r['p95_ms']:>9.1f}{r['max_ms']:>9.1f}{mark}")
    if budget_ms is not None:
        lines.append(f"budget: p50 under {budget_ms:g} ms per command (p95 and max are reported, not gated)")
    return "\n".join(lines)


LINK_BENCH = ("failure lookup, mcp address", "failure lookup, paired link")


def _free_port() -> int:
    import socket

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _requests(log: Path) -> int:
    """Requests the server has logged, read once the count stops moving."""
    seen = -1
    for _ in range(50):
        now = log.read_text(encoding="utf-8", errors="replace").count(' HTTP/1.1" ')
        if now == seen:
            break
        seen = now
        time.sleep(0.1)
    return seen


def bench_link(hook_cmd: Sequence[str], *, runs: int = 40, warmup: int = 5) -> dict[str, dict]:
    """Wall time of one hook event that asks a real server, over the MCP address and over a pairing.
    Each run is a new process, so each pays for its own connection and, when paired, its own TLS handshake."""
    import socket

    rep = {}
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp).resolve()
        port, tls_port, log = _free_port(), _free_port(), root / "serve.log"
        (root / "mcm-engine.yaml").write_text("project_name: bench\ndb_path: bench.db\n", encoding="utf-8")
        base = [sys.executable, "-m", "mcm_engine.cli"]
        where = ["--config", str(root / "mcm-engine.yaml"), "--project-root", str(root)]
        served = {**os.environ, "MCM_IDENTITY_DIR": str(root / "identity"), "PYTHONUNBUFFERED": "1"}
        with log.open("w", encoding="utf-8") as out:
            server = subprocess.Popen([*base, "serve", *where, "--host", "127.0.0.1", "--port", str(port), "--tls-port",
                                       str(tls_port), "--transport", "streamable-http"], cwd=str(root), env=served,
                                      stdout=out, stderr=subprocess.STDOUT)
            try:
                deadline = time.monotonic() + 60
                while True:
                    try:
                        for p in (port, tls_port):
                            socket.create_connection(("127.0.0.1", p), timeout=1).close()
                        break
                    except OSError:
                        if server.poll() is not None or time.monotonic() > deadline:
                            raise HookBinaryError("the bench server did not start") from None
                        time.sleep(0.1)
                made = subprocess.run([*base, "pair", "--name", "bench", "--url", f"https://127.0.0.1:{tls_port}", *where],
                                      cwd=str(root), env=served, capture_output=True)
                keep = {k: v for k, v in os.environ.items() if not k.startswith(("MCM_", "CLAUDE"))}
                for name in LINK_BENCH:
                    home = root / ("paired" if name == LINK_BENCH[1] else "plain")
                    work = home / "work"
                    (work / ".git").mkdir(parents=True)
                    env = {**keep, "HOME": str(home), "USERPROFILE": str(home), "XDG_CONFIG_HOME": str(home / "config"),
                           "APPDATA": str(home / "appdata")}
                    if name == LINK_BENCH[1]:
                        paired = subprocess.run([*hook_cmd, "pair"], input=made.stdout, capture_output=True, env=env)
                        if made.returncode != 0 or paired.returncode != 0 or not paired.stdout.startswith(b"mcm-hook: paired"):
                            raise HookBinaryError("the hook did not pair with the bench server (the Go hook is needed)")
                    else:
                        env["MCM_MCP_URL"] = f"http://127.0.0.1:{port}/mcp"
                    events, times, before = work / ".claude" / "mcp-enforcement-events.jsonl", [], _requests(log)
                    for i in range(warmup + runs):
                        raw = json.dumps({"session_id": "bench", "cwd": str(work), "tool_name": "Bash",
                                          "error": f"Exit code 1\nbash: benchword{i}tool: command not found"}).encode("utf-8")
                        t0 = time.perf_counter()
                        p = subprocess.run([*hook_cmd, "post-tool-use-failure"], input=raw, capture_output=True, env=env)
                        elapsed = (time.perf_counter() - t0) * 1000.0
                        asked = events.read_text(encoding="utf-8").count('"failure_lookup"') if events.exists() else 0
                        if p.returncode != 0 or asked != i + 1:
                            raise HookBinaryError(f"{name}: the hook did not do its work (exit {p.returncode})")
                        if i >= warmup:
                            times.append(elapsed)
                    times.sort()
                    rep[name] = {"runs": runs, "p50_ms": round(times[len(times) // 2], 3),
                                 "p95_ms": round(times[min(len(times) - 1, int(len(times) * 0.95))], 3),
                                 "max_ms": round(times[-1], 3),
                                 "requests": round((_requests(log) - before) / (warmup + runs), 2)}
            finally:
                server.terminate()
                try:
                    server.wait(timeout=30)
                except subprocess.TimeoutExpired:
                    server.kill()
                    server.wait(timeout=30)
    return rep


def format_link(rep: dict[str, dict], budget_ms: Optional[float] = None) -> str:
    lines = [f"{'event and link':<30}{'p50 ms':>9}{'p95 ms':>9}{'max ms':>9}{'requests':>10}"]
    for name, r in rep.items():
        mark = "  over" if budget_ms is not None and r["p50_ms"] > budget_ms else ""
        lines.append(f"{name:<30}{r['p50_ms']:>9.1f}{r['p95_ms']:>9.1f}{r['max_ms']:>9.1f}{r['requests']:>10.2f}{mark}")
    lines.append("each run is a new process; requests is what the server logged per event")
    return "\n".join(lines)
