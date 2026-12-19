"""#356 step 2: the built Go hook shows a beads tracker's claimed and ready work at session start; MCM_WORK_STATE=0 turns it off."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from .test_hook_prepared_297 import binary, needs_go  # noqa: F401

REPO = Path(__file__).resolve().parents[1]
FIXTURES = REPO / "hook" / "testdata" / "beads"


def _project(tmp_path, name, tool=None):
    root = tmp_path / name
    (root / ".git").mkdir(parents=True)
    (root / ".claude").mkdir()
    if tool:
        (root / ".beads").mkdir()
        shutil.copy(FIXTURES / tool / "issues.jsonl", root / ".beads" / "issues.jsonl")
    return root


def _start(binary, root, env, *, words=(), source="startup"):
    event = {"hook_event_name": "SessionStart", "session_id": "s1", "cwd": str(root), "source": source}
    clean = {k: v for k, v in os.environ.items() if not k.startswith(("MCM_", "CLAUDE_"))}
    p = subprocess.run([str(binary), *words, "session-start"], input=json.dumps(event).encode(), capture_output=True,
                       env={**clean, "MCM_MCP_URL": "", "HOME": str(root.parent), "USERPROFILE": str(root.parent), **env})
    assert p.returncode == 0 and p.stderr == b""
    return json.loads(p.stdout)["hookSpecificOutput"]["additionalContext"]


def _rows(root):
    log = root / ".claude" / "mcp-enforcement-events.jsonl"
    if not log.exists():
        return []
    return [r for r in map(json.loads, log.read_text(encoding="utf-8").splitlines()) if r.get("action") == "work"]


def _ids(tool, name):
    data = json.loads((FIXTURES / tool / name).read_text(encoding="utf-8"))
    return sorted(i["id"] for i in (data if isinstance(data, list) else data["issues"]))


@needs_go
@pytest.mark.parametrize("words", [(), ("prepared",)])
@pytest.mark.parametrize("source", ["startup", "compact"])
@pytest.mark.parametrize("tool", ["bd", "br"])
def test_the_built_hook_shows_what_the_tools_own_commands_list(binary, tmp_path, tool, source, words):
    plain = _start(binary, _project(tmp_path, "plain"), {"MCM_WORK_STATE": "1"}, words=words, source=source)
    root = _project(tmp_path, "tracked", tool)
    text = _start(binary, root, {"MCM_WORK_STATE": "1"}, words=words, source=source)
    assert text.startswith(plain + "\n\n[mcm-engine] Work state from "), "what a session start said before is kept"
    block = text[len(plain) + 2:]
    assert len(block.encode()) <= 1200
    claimed, ready = _ids(tool, "cmd-list-in_progress.json"), _ids(tool, "cmd-ready.json")
    lines = block.split("\n")
    at = lines.index(next(l for l in lines if l.startswith("Ready")))
    assert sorted(l.split()[1] for l in lines[2:at]) == claimed and lines[1] == f"Claimed ({len(claimed)}):"
    assert sorted(l.split()[1] for l in lines[at + 1:] if l.startswith("- ")) == ready
    (row,) = _rows(root)
    assert (row["status"], row["claimed"], row["ready"], row["left_out"]) == ("shown", len(claimed), len(ready), 0)
    assert "demo-" not in json.dumps(row) and str(root.name) not in json.dumps(row)


@needs_go
@pytest.mark.parametrize("words", [(), ("prepared",)])
@pytest.mark.parametrize("env", [{"MCM_WORK_STATE": "0"}, {"MCM_WORK_STATE": "off"}, {"CLAUDE_PLUGIN_OPTION_WORK_STATE": "0"}])
def test_switched_off_a_tracker_changes_nothing(binary, tmp_path, env, words):
    plain = _start(binary, _project(tmp_path, "plain"), env, words=words)
    root = _project(tmp_path, "tracked", "br")
    assert _start(binary, root, env, words=words) == plain
    assert _rows(root) == []
    assert "Work state" in _start(binary, root, {"CLAUDE_PLUGIN_OPTION_WORK_STATE": "1"}, words=words), \
        "the fixture proves nothing unless the switch shows the block here"


@needs_go
@pytest.mark.parametrize("words", [(), ("prepared",)])
@pytest.mark.parametrize("env", [{}, {"MCM_WORK_STATE": ""}, {"CLAUDE_PLUGIN_OPTION_WORK_STATE": ""}])
def test_on_is_the_default_and_without_a_tracker_nothing_changes(binary, tmp_path, env, words):
    root = _project(tmp_path, "tracked", "br")
    assert "Work state" in _start(binary, root, env, words=words)
    bare = _project(tmp_path, "plain")
    assert _start(binary, bare, env, words=words) == _start(binary, bare, {"MCM_WORK_STATE": "0"}, words=words)
    assert _rows(bare) == []


def _call(binary, home, cwd, env, *, tool="Bash", tool_input=None, session="s1"):
    event = {"hook_event_name": "PreToolUse", "session_id": session, "cwd": str(cwd), "tool_name": tool,
             "tool_input": tool_input or {"command": "ls"}}
    clean = {k: v for k, v in os.environ.items() if not k.startswith(("MCM_", "CLAUDE_"))}
    p = subprocess.run([str(binary), "hook"], input=json.dumps(event).encode(), capture_output=True,
                       env={**clean, "MCM_MCP_URL": "", "MCM_LESSONS": "0", "MCM_COVERAGE_GATE": "0", "HOME": str(home),
                            "USERPROFILE": str(home), **env})
    assert p.returncode == 0 and p.stderr == b""


def _shown(root):
    path = (root / ".beads" / "issues.jsonl").resolve().as_posix()
    return path if len(path.encode()) <= 100 else "..." + path[-97:]


def _child(parent, name, tool="br"):
    root = parent / "github" / name
    (root / ".git").mkdir(parents=True)
    (root / ".beads").mkdir()
    shutil.copy(FIXTURES / tool / "issues.jsonl", root / ".beads" / "issues.jsonl")
    return root


@needs_go
@pytest.mark.parametrize("words", [(), ("prepared",)])
def test_after_a_compaction_a_session_started_above_its_repos_is_shown_the_one_it_worked_in(binary, tmp_path, words):
    parent = _project(tmp_path, "parent")
    env = {"MCM_WORK_STATE": "1", "CLAUDE_PROJECT_DIR": parent.as_posix()}
    plain = _start(binary, parent, env, words=words, source="compact")
    assert "Work state" not in plain, "nothing is remembered yet"
    older, newer = _child(parent, "older", "bd"), _child(parent, "newer", "br")
    _call(binary, tmp_path, older, env)
    _call(binary, tmp_path, parent, env, tool="Edit",
          tool_input={"file_path": (newer / "src" / "a.py").as_posix(), "old_string": "a", "new_string": "b"})
    _call(binary, tmp_path, parent, env)
    text = _start(binary, parent, env, words=words, source="compact")
    assert text.startswith(plain + "\n\n[mcm-engine] Work state from "), "what a session start said before is kept"
    block = text[len(plain) + 2:]
    assert len(block.encode()) <= 1200
    lines = block.split("\n")
    assert lines[0].startswith(f"[mcm-engine] Work state from {_shown(newer)}, as of ")
    assert "none is above the session's directory, this one was last used by this session " in lines[0]
    claimed = _ids("br", "cmd-list-in_progress.json")
    assert lines[1] == f"Claimed ({len(claimed)}):" and sorted(l.split()[1] for l in lines[2:2 + len(claimed)]) == claimed
    n_claimed, n_ready = len(_ids("bd", "cmd-list-in_progress.json")), len(_ids("bd", "cmd-ready.json"))
    assert lines[-1].startswith(f"Also used by this session: {_shown(older)}, ")
    assert lines[-1].endswith(f": {n_claimed} claimed, {n_ready} ready.")
    row = _rows(parent)[-1]
    assert (row["status"], row["from"], row["claimed"], row["others"]) == ("shown", "session", len(claimed), 1)
    assert "demo-" not in json.dumps(row) and "newer" not in json.dumps(row)
    assert "Work state" not in _start(binary, parent, {**env, "MCM_WORK_STATE": "0"}, words=words, source="compact")
    fresh = {"hook_event_name": "SessionStart", "session_id": "s2", "cwd": str(parent), "source": "startup"}
    p = subprocess.run([str(binary), *words, "session-start"], input=json.dumps(fresh).encode(), capture_output=True,
                       env={k: v for k, v in os.environ.items() if not k.startswith(("MCM_", "CLAUDE_"))} |
                           {"MCM_MCP_URL": "", "HOME": str(tmp_path), "USERPROFILE": str(tmp_path), **env})
    assert b"Work state" not in p.stdout, "a session that made no calls remembers nothing"


def test_the_python_hook_keeps_what_the_go_hook_remembers(tmp_path, monkeypatch):
    from mcm_engine.hooks import mcp_enforcement as hook

    path = tmp_path / "state.json"
    seen = {"/srv/repo": 1797370000.5}
    path.write_text(json.dumps({"s1": {"builtin_calls": 2, "last_reset_at": 1797370000.0, "work_seen": seen},
                                "s2": {"builtin_calls": 1, "last_reset_at": 1797370000.0, "work_seen": "odd"}}),
                    encoding="utf-8")
    state = hook._read_state(path)
    assert state["s1"]["work_seen"] == seen and state["s2"]["builtin_calls"] == 1
    state["s1"]["builtin_calls"] = 3
    monkeypatch.setattr(hook.time, "time", lambda: 1797370001.0)
    hook._write_state(path, state, "s1")
    after = json.loads(path.read_text(encoding="utf-8"))
    assert after["s1"]["work_seen"] == seen and after["s1"]["builtin_calls"] == 3


def test_hook_switches_lists_the_switch_as_on_by_default():
    p = subprocess.run([sys.executable, "-m", "mcm_engine.cli", "hook-switches", "--json"], capture_output=True, text=True,
                       encoding="utf-8")
    assert p.returncode == 0, p.stderr
    (row,) = [s for s in json.loads(p.stdout) if s["switch"] == "WORK_STATE"]
    assert (row["issue"], row["on_by_default"], row["default"]) == (356, True, "unset")
    assert row["note"]
