"""#301 part B: the Go hook hands over one unprompted observation at a quiet prompt, and changes nothing when off."""
from __future__ import annotations

import json
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from mcm_engine import hookbin

from .test_hook_prepared_297 import GO, REPO, _project, _run, binary, needs_go, store  # noqa: F401

BG = {"type": "command", "command": '"/opt/mcm-hook" prepare', "async": True, "timeout": 15}
LEDGER = ".claude/mcm-cognition.json"
SCAN = ".claude/mcm-picture/cognition.json"
EVENTS = ".claude/mcp-enforcement-events.jsonl"
STATE = ".claude/mcp-enforcement-state.json"


def test_the_prepared_snippet_has_no_wake_hook_unless_asked():
    snip = hookbin.settings_snippet(Path("/opt/mcm-hook"), prepared=True)["hooks"]
    assert "cognition" not in json.dumps(snip) and "asyncRewake" not in json.dumps(snip)
    assert snip == hookbin.settings_snippet(Path("/opt/mcm-hook"), prepared=True, wake=False)["hooks"]


def test_the_wake_snippet_adds_one_rewake_hook_and_takes_the_scan_from_the_prompt_prepare():
    plain = hookbin.settings_snippet(Path("/opt/mcm-hook"), prepared=True)["hooks"]
    snip = hookbin.settings_snippet(Path("/opt/mcm-hook"), prepared=True, wake=True)["hooks"]
    blocking, background, wake = snip["UserPromptSubmit"][0]["hooks"]
    assert blocking == plain["UserPromptSubmit"][0]["hooks"][0]
    assert background == {**BG, "command": '"/opt/mcm-hook" noscan prepare'}
    assert wake == {"type": "command", "command": '"/opt/mcm-hook" prepared cognition-wake', "asyncRewake": True, "timeout": 15}
    assert snip["PostToolUse"] == [{"hooks": [BG]}]
    assert {k: v for k, v in snip.items() if k != "UserPromptSubmit"} == {k: v for k, v in plain.items() if k != "UserPromptSubmit"}


def test_a_wake_hook_without_prepared_mode_is_refused():
    with pytest.raises(ValueError, match="prepared"):
        hookbin.settings_snippet(Path("/opt/mcm-hook"), wake=True)


def _cli(*args):
    return subprocess.run([sys.executable, "-m", "mcm_engine.cli", *args], capture_output=True, text=True,
                          encoding="utf-8", cwd=str(REPO))


@needs_go
def test_install_hook_prints_the_wake_hook_only_with_the_flag(tmp_path):
    out = tmp_path / "dist"
    hookbin.build(REPO / "hook", out, version="1.2.3", targets=[hookbin.host_target()])
    base = ("install-hook", "--from-dir", str(out), "--version", "1.2.3", "--dir", str(tmp_path / "bin"), "--prepared")
    p = _cli(*base)
    assert p.returncode == 0 and "cognition-wake" not in p.stdout
    p = _cli(*base, "--wake")
    assert p.returncode == 0, p.stderr
    hooks = json.loads(p.stdout.split("settings.json:\n", 1)[1])["hooks"]["UserPromptSubmit"][0]["hooks"]
    assert [h.get("asyncRewake") for h in hooks] == [None, None, True]
    assert hooks[2]["command"].endswith("prepared cognition-wake") and hooks[1]["command"].endswith("noscan prepare")
    p = _cli(*base[:-1], "--wake")
    assert p.returncode != 0 and "--prepared" in p.stderr


@needs_go
def test_the_bench_can_time_the_prompt_hook_with_cognition_off_and_live(binary):
    assert "prepared user-prompt-submit live" not in hookbin.bench([str(binary)], runs=2, warmup=1)
    rep = hookbin.bench([str(binary)], runs=6, warmup=1, cognition=True)
    assert set(rep) == set(hookbin.BENCH_EVENTS) | set(hookbin.COGNITION_BENCH)
    assert set(hookbin.COGNITION_BENCH) == {"prepared user-prompt-submit", "prepared user-prompt-submit live"}
    p = _cli("hook-bench", "--hook-cmd", str(binary), "--runs", "4", "--cognition", "--json")
    assert p.returncode == 0 and "prepared user-prompt-submit live" in json.loads(p.stdout)


def _files(root: Path) -> list[str]:
    return sorted(p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file())


_TIMES = re.compile(r'\d{9,}\.\d+|\d{4}-\d\d-\d\dT[0-9:.]+(?:\+00:00|Z)?')


def _play(hook: Path, root: Path, extra_env: dict) -> dict:
    """The fixed off-mode events through one binary: what it wrote to stdout and left on disk."""
    shutil.rmtree(root, ignore_errors=True)
    (root / ".git").mkdir(parents=True)
    base = {"session_id": "s", "cwd": str(root)}
    edit = {**base, "tool_name": "Edit", "tool_input": {"file_path": str(root / "a.py"), "old_string": "a", "new_string": "b"}}
    events = [
        (["user-prompt-submit"], {**base, "prompt": "tidy the changelog"}),
        (["prepared", "user-prompt-submit"], {**base, "prompt": "tidy the changelog"}),
        (["user-prompt-submit"], {**base, "prompt": "do the same thing as last time with the widget_frobnicator"}),
        (["prepared", "user-prompt-submit"], {**base, "prompt": "do the same thing as last time"}),
        (["prepared", "user-prompt-submit"], {**base, "prompt": "tidy the changelog", "agent_id": "a7", "agent_type": "Explore"}),
        (["user-prompt-submit"], {**base, "prompt": "tidy the changelog", "agent_id": "a7"}),
        (["prepared", "hook"], {**base, "tool_name": "Bash", "tool_input": {"command": "git add -A"}}),
        (["hook"], {**base, "tool_name": "Bash", "tool_input": {"command": "git add -A"}}),
        *[(["prepared", "hook"], edit)] * 22,
        (["prepare"], {**base, "hook_event_name": "UserPromptSubmit", "prompt": "tidy the changelog"}),
        (["prepare"], {**base, "hook_event_name": "PostToolUse", "tool_name": "mcp__mcm-engine__get_entry",
                       "tool_input": {"entity_type": "rule", "entry_id": 12}, "tool_response": "#12 [rule] x"}),
        (["session-start"], {**base, "source": "compact"}),
        (["prepared", "user-prompt-submit"], {**base, "prompt": "tidy the changelog"}),
        (["prepared", "stop"], {**base}),
    ]
    env = {"MCM_MCP_URL": "http://127.0.0.1:1/mcp", "MCM_KB_RULES": "0", "MCM_LESSONS": "0", "HOME": str(root), "USERPROFILE": str(root),
           **extra_env}
    out = []
    for args, event in events:
        p = _run(hook, args, event, env)
        out.append((args, p.returncode, p.stdout.decode("utf-8"), p.stderr.decode("utf-8")))
    left = {name: _TIMES.sub("T", (root / name).read_text(encoding="utf-8")) for name in _files(root)
            if not name.endswith(".lock")}
    return {"out": out, "files": sorted(left), "state": left.get(STATE), "events": left.get(EVENTS), "left": left}


@pytest.fixture(scope="module")
def main_binary(tmp_path_factory):
    """The hook as it is on origin/main, built from git."""
    if GO is None:
        pytest.skip("no Go toolchain")
    src = tmp_path_factory.mktemp("mainhook")

    def git(*args):
        return subprocess.run(["git", *args], cwd=str(REPO), capture_output=True)

    for ref in ("origin/main", "main"):
        listed = git("ls-tree", "-r", "--name-only", ref, "hook")
        if listed.returncode == 0 and listed.stdout.strip():
            break
    else:
        pytest.skip("no origin/main to build from")
    for name in listed.stdout.decode("utf-8").split("\n"):
        if name:
            dest = src / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(git("show", f"{ref}:{name}").stdout)
    out = src / ("mcm-hook-main.exe" if os.name == "nt" else "mcm-hook-main")
    p = subprocess.run([GO, "build", "-o", str(out), "."], cwd=str(src / "hook"), capture_output=True, text=True,
                       env={**os.environ, "CGO_ENABLED": "0", "GOFLAGS": "-buildvcs=false"})
    assert p.returncode == 0, p.stderr
    return out


@needs_go
@pytest.mark.parametrize("mode", [{}, {"MCM_COGNITION": ""}, {"MCM_COGNITION": "off"}])
def test_off_is_what_the_hook_on_main_does_byte_for_byte(binary, main_binary, tmp_path, mode):
    root = (tmp_path / "proj").resolve()
    was = _play(main_binary, root, {})
    now = _play(binary, root, mode)
    asks = [o for _, _, o, _ in now["out"] if '"permissionDecision":"ask"' in o]
    denies = [o for _, _, o, _ in now["out"] if '"permissionDecision":"deny"' in o]
    assert asks and denies, "the probe must hold an ask and a deny"
    assert now["out"] == was["out"]
    assert now["files"] == was["files"] and not [f for f in now["files"] if "cognition" in f]
    assert now["state"] == was["state"] and now["state"]
    assert now["events"] == was["events"] and now["events"]
    assert now["left"] == was["left"]


@needs_go
def test_the_off_comparison_would_see_cognition_if_it_were_on(binary, tmp_path):
    root = (tmp_path / "proj").resolve()
    was = _play(binary, root, {})
    now = _play(binary, root, {"MCM_COGNITION": "live"})
    assert now["events"] != was["events"] and LEDGER in now["files"] and LEDGER not in was["files"]
    assert '"action":"cognition_' in now["events"] and '"action":"cognition_' not in was["events"]
    assert not [o for _, _, o, _ in now["out"] if "MCM observation" in o]


def _events(root: Path, action: str) -> list[dict]:
    path = root / EVENTS
    if not path.exists():
        return []
    return [r for r in map(json.loads, filter(None, path.read_text(encoding="utf-8").split("\n"))) if r.get("action") == action]


def _id(text: str) -> int:
    return int(re.search(r"#(\d+)", text).group(1))


@needs_go
def test_a_decision_whose_rule_was_replaced_is_observed_once_at_a_quiet_prompt(binary, store, tmp_path):
    from mcm_engine.hooks.mcp_http import call_tools

    def tool(name, **args):
        return call_tools(store, [(name, args)], timeout=30)[0]

    old, new = 1, 2
    tool("add_rule", title="Deploys go through the blue pool", keywords="deploy, pool", content="Deploy to the blue pool first.")
    tool("add_rule", title="Deploys go through the canary ring", keywords="deploy, canary", content="Deploy to the canary ring first.")
    assert f"#{old} [rule] Deploys go through the blue pool" in tool("get_entry", entity_type="rule", entry_id=old)
    decision = _id(tool("record_decision", topic="release-path", scenario="Picking how the uploader ships.",
                        reasoning="The blue pool rule says so.", outcome="Ship through the blue pool.",
                        based_on=[f"rule#{old}"]))
    shown = tool("get_entry", entity_type="knowledge", entry_id=decision)
    assert f"#{decision} [knowledge]" in shown
    tool("supersede_rule", old_id=old, new_id=new)

    root = _project(tmp_path, "live")
    live = {"MCM_MCP_URL": store, "MCM_COGNITION_PROJECT": "t", "MCM_COGNITION": "live", "MCM_KB_RULES": "0", "HOME": str(root), "USERPROFILE": str(root)}
    dead = {**live, "MCM_MCP_URL": "http://127.0.0.1:1/mcp"}
    base = {"session_id": "s", "cwd": str(root)}
    _run(binary, ["prepare"], {**base, "hook_event_name": "PostToolUse", "tool_name": "mcp__mcm-engine__get_entry",
                               "tool_input": {"entity_type": "knowledge", "entry_id": decision},
                               "tool_response": json.dumps({"result": shown})}, live)
    assert f"knowledge#{decision}" in json.loads((root / LEDGER).read_text(encoding="utf-8"))["watched"]
    assert not (root / SCAN).exists(), "a tool call scanned"

    p = _run(binary, ["prepare"], {**base, "hook_event_name": "UserPromptSubmit", "prompt": "Write a Dockerfile for the uploader"}, live)
    assert p.returncode == 0 and p.stdout == b""
    (scan,) = _events(root, "cognition_scan")
    assert scan["status"] == "ok" and scan["producers"]["changed_basis"] >= 1 and scan["watched"] == 1, scan
    assert scan["project"] == "t"
    found = json.loads((root / SCAN).read_text(encoding="utf-8"))
    assert found["cursor"] and any(c["fact_type"] == "basis_replaced" for c in found["candidates"])

    p = _run(binary, ["prepared", "user-prompt-submit"], {**base, "prompt": "why is the moon bright tonight?"}, dead)
    line = json.loads(p.stdout)["hookSpecificOutput"]["additionalContext"]
    assert re.fullmatch(rf"\[MCM observation [0-9A-Z]{{4}}\] Decision knowledge#{decision}(?: \([^)]*\))? depended on rule#{old}\. "
                        rf"rule#{old} was replaced by rule#{new}(?: \([^)]*\))?(?: on \d+ [A-Z][a-z]+)?\.", line), line
    assert len(line.encode("utf-8")) <= 320
    (notice,) = _events(root, "cognition_notice")
    assert set(notice["references"]) == {f"knowledge#{decision}", f"rule#{old}", f"rule#{new}"} and notice["channel"] == "context"

    again = _run(binary, ["prepared", "user-prompt-submit"], {**base, "prompt": "why is the moon bright tonight?"}, dead)
    assert again.stdout == b"" and again.returncode == 0
    other = _run(binary, ["prepared", "user-prompt-submit"], {**base, "session_id": "s2", "prompt": "tidy the changelog"}, dead)
    assert other.stdout == b""
    assert len(_events(root, "cognition_notice")) == 1
    log = "\n".join(line for line in (root / EVENTS).read_text(encoding="utf-8").split("\n") if '"action":"cognition_' in line)
    assert log.count("\n") >= 4
    for word in ("Dockerfile", "uploader", "moon", "blue pool", "canary", "release-path"):
        assert word not in log, word


@needs_go
def test_the_wake_command_exits_2_with_the_line_on_stderr_against_a_real_store(binary, store, tmp_path):
    from mcm_engine.hooks.mcp_http import call_tools

    def tool(name, **args):
        return call_tools(store, [(name, args)], timeout=30)[0]

    old, new = 1, 2
    tool("add_rule", title="Deploys go through the blue pool", keywords="deploy", content="Blue first.")
    tool("add_rule", title="Deploys go through the canary ring", keywords="canary", content="Canary first.")
    decision = _id(tool("record_decision", topic="release-path", scenario="How the uploader ships.",
                        reasoning="The blue pool rule.", outcome="Blue pool.", based_on=[f"rule#{old}"]))
    shown = tool("get_entry", entity_type="knowledge", entry_id=decision)
    tool("supersede_rule", old_id=old, new_id=new)
    root = _project(tmp_path, "wake")
    live = {"MCM_MCP_URL": store, "MCM_COGNITION_PROJECT": "t", "MCM_COGNITION": "live", "MCM_KB_RULES": "0", "HOME": str(root), "USERPROFILE": str(root)}
    base = {"session_id": "s", "cwd": str(root)}
    _run(binary, ["prepare"], {**base, "hook_event_name": "PostToolUse", "tool_name": "mcp__mcm-engine__get_entry",
                               "tool_input": {"entity_type": "knowledge", "entry_id": decision}, "tool_response": shown}, live)
    prompt = {**base, "hook_event_name": "UserPromptSubmit", "prompt": "tidy the changelog"}
    p = _run(binary, ["prepared", "cognition-wake"], prompt, live)
    assert p.returncode == 2 and p.stdout == b"", (p.returncode, p.stdout, p.stderr)
    said = p.stderr.decode("utf-8")
    assert said.startswith("[MCM observation ") and f"Decision knowledge#{decision}" in said and said.count("\n") == 1
    assert f"rule#{old} was replaced by rule#{new}" in said
    assert _run(binary, ["noscan", "prepare"], prompt, live).returncode == 0
    assert len(_events(root, "cognition_scan")) == 1
    p = _run(binary, ["prepared", "cognition-wake"], prompt, live)
    assert (p.returncode, p.stdout, p.stderr) == (0, b"", b"")
    assert _run(binary, ["prepared", "user-prompt-submit"], prompt, live).stdout == b""


@needs_go
def test_a_server_without_the_tool_is_remembered_as_such(binary, tmp_path):
    import uvicorn
    from mcp.server.fastmcp import FastMCP

    app = FastMCP("old", stateless_http=True)

    @app.tool()
    def search(query: str = "") -> str:
        return "No results for 'x'."

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    uv = uvicorn.Server(uvicorn.Config(app.streamable_http_app(), host="127.0.0.1", port=port, log_level="error"))
    th = threading.Thread(target=uv.run, daemon=True)
    th.start()
    deadline = time.monotonic() + 15
    while not uv.started and time.monotonic() < deadline:
        time.sleep(0.02)
    try:
        root = _project(tmp_path, "old")
        env = {"MCM_MCP_URL": f"http://127.0.0.1:{port}/mcp", "MCM_COGNITION": "live", "MCM_KB_RULES": "0",
               "HOME": str(root), "USERPROFILE": str(root)}
        _run(binary, ["prepare"], {"session_id": "s", "cwd": str(root), "hook_event_name": "UserPromptSubmit",
                                   "prompt": "tidy the changelog"}, env)
        (scan,) = _events(root, "cognition_scan")
        assert scan["status"] == "no_tool" and scan["fails"] == 3, scan
    finally:
        uv.should_exit = True
        th.join(timeout=5)


class Mute:
    """A port that accepts every connection and never answers."""

    def __init__(self):
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(16)
        self.sock.settimeout(0.2)
        self.held, self.stop = [], False
        self.url = f"http://127.0.0.1:{self.sock.getsockname()[1]}/mcp"
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def _run(self):
        while not self.stop:
            try:
                self.held.append(self.sock.accept()[0])
            except OSError:
                continue

    def close(self):
        self.stop = True
        self.thread.join(timeout=2)
        for conn in self.held:
            conn.close()
        self.sock.close()


@needs_go
def test_against_a_server_that_never_answers_each_command_ends_inside_its_budget(binary, tmp_path):
    mute = Mute()
    try:
        root = _project(tmp_path, "mute")
        env = {"MCM_MCP_URL": mute.url, "MCM_COGNITION": "live", "MCM_KB_RULES": "0", "HOME": str(root), "USERPROFILE": str(root)}
        prompt = {"session_id": "s", "cwd": str(root), "hook_event_name": "UserPromptSubmit", "prompt": "tidy the changelog"}
        t0 = time.monotonic()
        p = _run(binary, ["prepared", "cognition-wake"], prompt, env)
        took = time.monotonic() - t0
        assert (p.returncode, p.stdout, p.stderr) == (0, b"", b"") and took < 2.5, took
        (scan,) = _events(root, "cognition_scan")
        assert scan["status"] == "timeout" and 700 <= scan["ms"] <= 1500, scan
        seen = len(mute.held)
        assert seen >= 1
        t0 = time.monotonic()
        p = _run(binary, ["prepared", "user-prompt-submit"], prompt, env)
        assert p.returncode == 0 and p.stdout == b"" and time.monotonic() - t0 < 1.0
        assert len(mute.held) == seen, "the blocking prompt hook opened a connection"
        assert _run(binary, ["noscan", "prepare"], {**prompt, "prompt": ""}, env).returncode == 0
        assert len(mute.held) == seen, "a prepare inside the backoff asked again"
    finally:
        mute.close()


def test_the_setting_is_in_the_readme_table():
    readme = (REPO / "README.md").read_text(encoding="utf-8")
    (row,) = [line for line in readme.split("\n") if line.startswith("| `MCM_COGNITION`")]
    assert "live" in row and "off" in row.lower()
