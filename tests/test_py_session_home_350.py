"""#350: the Python hook keeps a session's files where the session started, as the Go hook does (#349)."""
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
GO = shutil.which("go")
SID = "5e550000-0000-4000-8000-000000000350"
PY = [sys.executable, "-c", "import sys; from mcm_engine.cli import main; sys.argv = ['mcm-engine', 'hook']; main()"]


def listing(root: Path) -> list[str]:
    return sorted(p.relative_to(root).as_posix() for p in root.rglob("*"))


@pytest.fixture
def dirs(tmp_path):
    home, visited = tmp_path / "home dir", tmp_path / "visited"
    for d in (home, visited):
        (d / ".git").mkdir(parents=True)
        (d / "a.txt").write_text("a\n", encoding="utf-8")
    return home, visited


def env_for(tmp_path, home=None):
    env = {k: v for k, v in os.environ.items() if not k.startswith(("MCM_", "CLAUDE"))}
    user = tmp_path / "user"
    user.mkdir(exist_ok=True)
    env.update({"HOME": str(user), "USERPROFILE": str(user), "MCM_MCP_URL": "",
                "PYTHONPATH": str(REPO / "src")})
    if home is not None:
        env["CLAUDE_PROJECT_DIR"] = home.as_posix()
    return env


def call(argv, env, cwd: Path):
    event = {"session_id": SID, "cwd": cwd.as_posix(), "hook_event_name": "PreToolUse", "tool_name": "Bash",
             "tool_input": {"command": "ls"}}
    p = subprocess.run(argv, input=json.dumps(event).encode("utf-8"), capture_output=True, env=env, cwd=str(cwd),
                       timeout=60)
    assert p.returncode == 0, p.stderr


def state(root: Path) -> dict:
    return json.loads((root / ".claude" / "mcp-enforcement-state.json").read_text(encoding="utf-8"))


@pytest.mark.gauntlet("each-half-verified-against-its-own-spec-the-seam-against-nothing", site="env:CLAUDE_PROJECT_DIR")
def test_the_python_hook_keeps_one_state_for_a_session_that_moves(dirs, tmp_path):
    home, visited = dirs
    before = listing(visited)
    env = env_for(tmp_path, home)
    for cwd in (home, visited, home, visited):
        call(PY, env, cwd)
    assert listing(visited) == before
    entry = state(home)[SID]
    assert entry["builtin_calls"] == 4, entry


def test_without_the_project_dir_the_python_hook_keeps_files_per_directory_as_before(dirs, tmp_path):
    home, visited = dirs
    env = env_for(tmp_path)
    for cwd in (home, visited, home):
        call(PY, env, cwd)
    assert state(home)[SID]["builtin_calls"] == 2
    assert state(visited)[SID]["builtin_calls"] == 1


@pytest.mark.parametrize("value", ["relative/dir", "{missing}", "{file}"])
def test_an_unusable_project_dir_falls_back_to_the_events_directory(dirs, tmp_path, value):
    home, visited = dirs
    env = env_for(tmp_path)
    env["CLAUDE_PROJECT_DIR"] = value.format(missing=(tmp_path / "gone").as_posix(), file=(home / "a.txt").as_posix())
    call(PY, env, visited)
    assert state(visited)[SID]["builtin_calls"] == 1
    assert not (home / ".claude").exists()


def test_the_python_hook_finds_the_server_config_of_the_home_from_a_visited_repo(dirs, tmp_path, monkeypatch):
    from mcm_engine.hooks import mcp_enforcement as m

    home, visited = dirs
    (home / ".mcp.json").write_text(json.dumps(
        {"mcpServers": {"mcm-engine": {"type": "http", "url": "http://127.0.0.1:9/mcp"}}}), encoding="utf-8")
    monkeypatch.delenv("MCM_MCP_URL", raising=False)
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", home.as_posix())
    assert m._mcp_http_endpoint(visited)[0] == "http://127.0.0.1:9/mcp"


@pytest.mark.skipif(GO is None, reason="needs the Go toolchain")
def test_both_hooks_put_a_moving_sessions_files_in_the_same_place(dirs, tmp_path):
    home, visited = dirs
    binary = tmp_path / ("mcm-hook.exe" if os.name == "nt" else "mcm-hook")
    p = subprocess.run([GO, "build", "-o", str(binary), "."], cwd=str(REPO / "hook"), capture_output=True, text=True,
                       env={**os.environ, "CGO_ENABLED": "0"})
    assert p.returncode == 0, p.stderr
    seen = {}
    for name, argv in (("python", PY), ("go", [str(binary), "hook"])):
        for d in (home, visited):
            shutil.rmtree(d / ".claude", ignore_errors=True)
        (tmp_path / name).mkdir()
        env = env_for(tmp_path / name, home)
        for cwd in (home, visited):
            call(argv, env, cwd)
        seen[name] = ((home / ".claude" / "mcp-enforcement-state.json").exists(), (visited / ".claude").exists(),
                      state(home)[SID]["builtin_calls"])
    assert seen["python"] == seen["go"] == (True, False, 2), seen
