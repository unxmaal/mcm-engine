"""#305: a state file of the wrong shape never fails a hook."""
from __future__ import annotations

import json
import subprocess
import sys

import pytest

STATES = [
    "[1]", "null", '"s"', "5", '{"s1": 5}', '{"s1": null}',
    '{"s1": {"builtin_calls": "x"}}',
    '{"s1": {"builtin_calls": 1, "mutator_calls": null, "last_reset_at": "soon"}}',
    '{"s1": {"metrics": 3, "edited_files": [], "covered_topics": 1, "lessons_shown": [], "lesson_calls": "a"}}',
    '{"s1": {"injected_topics": [], "failure_lookups": 2, "ambient_suggested": {}, "fixation_run": "x"}}',
    '{"s1": {"covered_topics": {"app": "then"}, "last_compaction_at": "x", "interval_only_warns": "q"}}',
    '{"other": 7, "s1": {"builtin_calls": 7}}',
]
COMMANDS = ["hook", "user-prompt-submit", "post-tool-use-failure", "session-start",
            "session-end", "pre-compact"]


def _run(tmp_path, command, state):
    (tmp_path / ".git").mkdir(exist_ok=True)
    (tmp_path / ".claude").mkdir(exist_ok=True)
    sp = tmp_path / ".claude" / "mcp-enforcement-state.json"
    sp.write_text(state, encoding="utf-8")
    event = {
        "session_id": "s1", "cwd": str(tmp_path), "tool_name": "Edit",
        "tool_input": {"file_path": str(tmp_path / "app.py"), "new_string": "x"},
        "prompt": "continue with #168", "error": "Exit code 1\nerror: bad_thing",
        "source": "compact",
    }
    p = subprocess.run(
        [sys.executable, "-m", "mcm_engine.cli", command], input=json.dumps(event),
        capture_output=True, text=True, encoding="utf-8",
        env={"PATH": "/usr/bin:/bin", "HOME": str(tmp_path),
             "MCM_MCP_URL": "http://127.0.0.1:9/mcp", "MCM_AMBIENT_RECALL": "1"},
    )
    return p, sp


@pytest.mark.parametrize("state", STATES)
@pytest.mark.parametrize("command", COMMANDS)
def test_a_wrong_shaped_state_file_never_fails_a_hook(tmp_path, command, state):
    p, _ = _run(tmp_path, command, state)
    assert p.returncode == 0, p.stderr[-400:]
    assert "Traceback" not in p.stderr


@pytest.mark.parametrize("state", STATES)
def test_the_pretooluse_hook_heals_the_file(tmp_path, state):
    _, sp = _run(tmp_path, "hook", state)
    healed = json.loads(sp.read_text(encoding="utf-8"))
    assert isinstance(healed, dict)
    assert all(isinstance(v, dict) for v in healed.values())
    assert healed["s1"]["builtin_calls"] >= 1 and healed["s1"]["mutator_calls"] >= 1
    assert isinstance(healed["s1"]["last_reset_at"], float)


def test_a_well_formed_entry_is_kept_whole(tmp_path):
    entry = {"builtin_calls": 3, "mutator_calls": 1, "last_reset_at": 1.0e12, "warn_emitted": True,
             "metrics": {"loc_added": 4}, "edited_files": {"a.py": 2}, "covered_topics": {"t": 1.0e12},
             "lessons_shown": {"rule:1": 2}, "lesson_calls": 5, "ambient_suggested": ["k"],
             "first_seen_at": "2026-01-01T00:00:00+00:00", "fixation_locus": None, "someone_elses": [1]}
    _, sp = _run(tmp_path, "hook", json.dumps({"s1": entry, "s2": entry}))
    healed = json.loads(sp.read_text(encoding="utf-8"))
    assert healed["s2"] == entry
    kept = ("warn_emitted", "lessons_shown", "ambient_suggested", "first_seen_at", "someone_elses")
    assert {k: healed["s1"][k] for k in kept} == {k: entry[k] for k in kept}
    assert healed["s1"]["covered_topics"]["t"] == entry["covered_topics"]["t"]
    assert healed["s1"]["builtin_calls"] == 4 and healed["s1"]["mutator_calls"] == 2


@pytest.mark.parametrize("command,module", [
    ("hook", "mcm_engine.hooks.mcp_enforcement"),
    ("session-start", "mcm_engine.hooks.session_start"),
    ("session-end", "mcm_engine.hooks.session_end"),
    ("pre-compact", "mcm_engine.hooks.pre_compact"),
    ("user-prompt-submit", "mcm_engine.hooks.user_prompt_submit"),
    ("post-tool-use-failure", "mcm_engine.hooks.post_tool_use_failure"),
])
def test_an_unexpected_fault_in_a_hook_exits_0_and_says_nothing(command, module, monkeypatch, capsys):
    import importlib

    from mcm_engine import cli

    def boom(*a, **k):
        raise RuntimeError("unexpected")

    monkeypatch.setattr(importlib.import_module(module), "main", boom)
    monkeypatch.setattr(sys, "argv", ["mcm-engine", command])
    with pytest.raises(SystemExit) as e:
        cli.main()
    assert e.value.code == 0
    out = capsys.readouterr()
    assert out.out == "" and out.err == ""
