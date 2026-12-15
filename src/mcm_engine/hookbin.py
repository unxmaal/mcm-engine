"""Build, install and time the Go hook binary (#294)."""
from __future__ import annotations

import hashlib
import json
import os
import platform
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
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
PREPARE_ON = ("UserPromptSubmit", "PostToolUse")


def settings_snippet(binary: Path, prepared: bool = False) -> dict:
    """The settings.json hooks block that runs every hook command through ``binary``. With ``prepared``
    the blocking hooks read a local file and a background ``prepare`` fills it (#297)."""
    exe = f'"{binary.as_posix()}"'
    hooks = {event: [{"hooks": [{"type": "command", "timeout": 5, "command":
                                 f"{exe} {'prepared ' if prepared and event in PREPARED_BLOCKING else ''}{command}"}]}]
             for event, command in EVENTS.items()}
    if prepared:
        background = {"type": "command", "command": f"{exe} prepare", "async": True, "timeout": 15}
        for event in PREPARE_ON:
            hooks.setdefault(event, [{"hooks": []}])[0]["hooks"].append(background)
        hooks["Stop"] = [{"hooks": [{"type": "command", "timeout": 5, "command": f"{exe} prepared stop"}]}]
    return {"hooks": hooks}


def _bench_events(cwd: Path) -> dict[str, tuple[dict, str]]:
    """Per command: an event that makes the hook do work, and the file that work leaves."""
    base = {"session_id": "bench", "cwd": str(cwd)}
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
        "prepare": ({**base, "hook_event_name": "UserPromptSubmit", "prompt": "Write a Dockerfile for the uploader",
                     "transcript_path": str(cwd / "transcript.jsonl")}, ".claude/mcm-picture/bench.json"),
        "prepared stop": ({**base, "hook_event_name": "Stop", "transcript_path": str(cwd / "transcript.jsonl")},
                          ".claude/mcm-picture/bench.json"),
    }


GO_ONLY = ("prepared hook", "prepare", "prepared stop")
BENCH_EVENTS = tuple(EVENTS.values()) + GO_ONLY


def _full_candidates(cwd: Path) -> None:
    """A candidates file as large as prepare ever writes, so the prepared hook is timed at its worst."""
    block = ("[RULE #{n}] Every Dockerfile sets USER 65532 before CMD (containers)\n"
             "  A Dockerfile that ends as root fails the image scan. Fix: add USER 65532 before CMD.\n")
    texts = ["\n".join(block.format(n=q * 10 + i) for i in range(8)) for q in range(8)]
    path = cwd / ".claude" / "mcm-picture" / "bench.cand.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"version": 1, "at": time.time(), "ask": "", "ms": 0, "entries": [],
                                "queries": [f"q{q}" for q in range(8)], "texts": texts}), encoding="utf-8")


def bench(hook_cmd: Sequence[str], *, runs: int = 40, warmup: int = 5) -> dict[str, dict]:
    """Wall time per command with no server: process start, state read and write."""
    env = {k: v for k, v in os.environ.items() if not k.startswith(("MCM_", "CLAUDE"))}
    rep = {}
    with tempfile.TemporaryDirectory() as tmp:
        cwd = Path(tmp).resolve()
        (cwd / ".git").mkdir()
        usage = json.dumps({"message": {"usage": {"input_tokens": 1200, "output_tokens": 300}}})
        (cwd / "transcript.jsonl").write_text((usage + "\n") * 500, encoding="utf-8", newline="\n")
        env.update(HOME=str(cwd), USERPROFILE=str(cwd))
        _full_candidates(cwd)
        is_go = subprocess.run([*hook_cmd, "version"], input=b"", capture_output=True,
                               env=env).stdout.startswith(b"mcm-hook")
        for command, (event, leaves) in _bench_events(cwd).items():
            if command in GO_ONLY and not is_go:
                continue
            raw = json.dumps(event).encode("utf-8")
            times = []
            for i in range(warmup + runs):
                t0 = time.perf_counter()
                p = subprocess.run([*hook_cmd, *command.split()], input=raw, capture_output=True, env=env)
                elapsed = (time.perf_counter() - t0) * 1000.0
                if p.returncode != 0 or not (cwd / leaves).exists():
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
    return [name for name, r in rep.items() if r["p95_ms"] > budget_ms]


def format_bench(rep: dict[str, dict], budget_ms: Optional[float] = None,
                 start: Optional[float] = None) -> str:
    lines = [f"{'command':<24}{'p50 ms':>9}{'p95 ms':>9}{'max ms':>9}"]
    if start is not None:
        lines.append(f"{'(start only)':<24}{start:>9.1f}")
    for name, r in rep.items():
        mark = "  over" if budget_ms is not None and r["p95_ms"] > budget_ms else ""
        lines.append(f"{name:<24}{r['p50_ms']:>9.1f}{r['p95_ms']:>9.1f}{r['max_ms']:>9.1f}{mark}")
    if budget_ms is not None:
        lines.append(f"budget: p95 under {budget_ms:g} ms per command")
    return "\n".join(lines)
