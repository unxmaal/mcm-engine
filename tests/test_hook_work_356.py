"""#356 step 2: the built Go hook shows a beads tracker's claimed and ready work at session start, behind MCM_WORK_STATE."""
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
@pytest.mark.parametrize("env", [{}, {"MCM_WORK_STATE": ""}, {"MCM_WORK_STATE": "0"}, {"CLAUDE_PLUGIN_OPTION_WORK_STATE": ""}])
def test_off_is_the_default_and_a_tracker_then_changes_nothing(binary, tmp_path, env, words):
    plain = _start(binary, _project(tmp_path, "plain"), env, words=words)
    root = _project(tmp_path, "tracked", "br")
    assert _start(binary, root, env, words=words) == plain
    assert _rows(root) == []
    assert "Work state" in _start(binary, root, {"CLAUDE_PLUGIN_OPTION_WORK_STATE": "1"}, words=words), \
        "the fixture proves nothing unless the switch shows the block here"


def test_hook_switches_lists_the_switch_as_off():
    p = subprocess.run([sys.executable, "-m", "mcm_engine.cli", "hook-switches", "--json"], capture_output=True, text=True,
                       encoding="utf-8")
    assert p.returncode == 0, p.stderr
    (row,) = [s for s in json.loads(p.stdout) if s["switch"] == "WORK_STATE"]
    assert (row["issue"], row["on_by_default"], row["default"]) == (356, False, "unset")
