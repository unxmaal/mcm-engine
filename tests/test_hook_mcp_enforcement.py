"""Tests for the PreToolUse enforcement hook.

The hook's contract:
  - Built-in tool calls (Edit, Write, NotebookEdit, Bash) increment a
    per-session counter at <cwd>/.claude/mcp-enforcement-state.json.
  - Compliance MCP reads (search, report_error, sync_rules, session_start,
    get_resume_context, read_rule on ANY server name) reset the counter.
  - Warning at WARN_THRESHOLD built-in calls without a compliance read.
  - At BLOCK_THRESHOLD mutator calls the hook records a `consultation_gap`
    event but ALWAYS allows the edit (exit 0, fail-open — see issue #19).
  - Server-name agnostic: works for mcp__mcm-engine__search,
    mcp__knowledge__search, mcp__anything-else__search.
"""
from __future__ import annotations

import io
import json
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from mcm_engine.hooks.mcp_enforcement import (
    BLOCK_THRESHOLD,
    STATE_TTL_SECONDS,
    WARN_THRESHOLD,
    _decide,
    _events_path,
    _find_project_root,
    _is_compliance_mcp_tool,
    _normalize_builtin_tool,
    _prune_stale,
    _read_state,
    _state_path,
    main,
)

@pytest.fixture
def count_nag(monkeypatch):
    monkeypatch.setenv("MCM_COUNT_NAG", "1")


def _read_events(path):
    """Parse the JSONL event log into a list of dicts (empty if absent)."""
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


# ---------------------------------------------------------------------------
# Server-name regex — must handle whatever the user names their MCP server.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("tool_name", [
    "mcp__mcm-engine__search",
    "mcp__knowledge__search",
    "mcp__my-cool-server__search",
    "mcp__server.with.dots__search",
])
def test_compliance_tool_matches_any_server_name(tool_name):
    assert _is_compliance_mcp_tool(tool_name) is True


@pytest.mark.parametrize("compliance_tool", [
    "search",
    "report_error",
    "sync_rules",
    "session_start",
    "get_resume_context",
    "read_rule",
])
def test_each_documented_compliance_tool_matches(compliance_tool):
    assert _is_compliance_mcp_tool(f"mcp__mcm-engine__{compliance_tool}") is True


@pytest.mark.parametrize("non_compliance", [
    "mcp__mcm-engine__add_rule",         # writes don't reset the counter
    "mcp__mcm-engine__add_knowledge",
    "mcp__mcm-engine__pin_item",
    "mcp__mcm-engine__save_snapshot",
    "mcm-engine_add_rule",               # opencode-style write doesn't reset either
    "mcm-engine_pin_item",
    "Edit",                               # built-in, not MCP
    "Bash",
    "mcp__mcm-engine__",                  # malformed
    "",
])
def test_non_compliance_tools_do_not_match(non_compliance):
    assert _is_compliance_mcp_tool(non_compliance) is False


# ---------------------------------------------------------------------------
# Counter behavior — _decide is the pure-function core.
# ---------------------------------------------------------------------------


def _empty_state():
    return {"builtin_calls": 0, "last_reset_at": 0.0}


def test_compliance_read_resets_counter():
    s = {"builtin_calls": 15, "last_reset_at": 0.0}
    exit_code, msg = _decide("mcp__mcm-engine__search", s)
    assert exit_code == 0
    assert msg == ""
    assert s["builtin_calls"] == 0


def test_compliance_read_resets_even_at_block_threshold():
    """Even past the block point, an MCP read counts. The model can get
    unstuck by calling search."""
    s = {"builtin_calls": BLOCK_THRESHOLD + 5, "last_reset_at": 0.0}
    exit_code, _ = _decide("mcp__mcm-engine__report_error", s)
    assert exit_code == 0
    assert s["builtin_calls"] == 0


def test_edit_below_warn_threshold_is_silent():
    s = _empty_state()
    for _ in range(WARN_THRESHOLD - 1):
        exit_code, msg = _decide("Edit", s)
        assert exit_code == 0
        assert msg == ""
    assert s["builtin_calls"] == WARN_THRESHOLD - 1


@pytest.mark.usefixtures("count_nag")
def test_edit_at_warn_threshold_emits_warning_but_allows():
    s = {"builtin_calls": WARN_THRESHOLD - 1, "last_reset_at": 0.0}
    exit_code, msg = _decide("Edit", s)
    assert exit_code == 0
    # Warning must name the offending counts and direct the agent to act.
    # No specific format pinned — message wording is allowed to evolve so
    # long as it's directive, not a runway metric.
    assert msg != ""
    assert "STOP" in msg or "search" in msg
    assert s["builtin_calls"] == WARN_THRESHOLD


def test_edit_at_gap_threshold_is_allowed_and_recorded():
    """Fail-open (#19): at the consultation-gap threshold the edit is ALLOWED
    (exit 0) with a message; it is never blocked. The mutator count still
    advances so the gap can be recorded."""
    s = {"builtin_calls": BLOCK_THRESHOLD - 1,
         "mutator_calls": BLOCK_THRESHOLD - 1, "last_reset_at": 0.0}
    exit_code, msg = _decide("Edit", s)
    assert exit_code == 0
    assert msg != ""
    assert "BLOCKED" not in msg
    assert s["mutator_calls"] == BLOCK_THRESHOLD


def test_write_gap_allowed_same_as_edit():
    s = {"builtin_calls": BLOCK_THRESHOLD - 1,
         "mutator_calls": BLOCK_THRESHOLD - 1, "last_reset_at": 0.0}
    exit_code, _ = _decide("Write", s)
    assert exit_code == 0


def test_notebook_edit_gap_allowed_same_as_edit():
    s = {"builtin_calls": BLOCK_THRESHOLD - 1,
         "mutator_calls": BLOCK_THRESHOLD - 1, "last_reset_at": 0.0}
    exit_code, _ = _decide("NotebookEdit", s)
    assert exit_code == 0


@pytest.mark.usefixtures("count_nag")
def test_bash_counts_but_never_blocks():
    """Bash-heavy sessions are common (git, grep, ls). Bash contributes
    to the budget but isn't itself subject to the block."""
    s = {"builtin_calls": BLOCK_THRESHOLD - 1, "last_reset_at": 0.0}
    exit_code, msg = _decide("Bash", s)
    assert exit_code == 0           # not blocked
    assert s["builtin_calls"] == BLOCK_THRESHOLD
    # But the warning message should still appear above WARN_THRESHOLD.
    assert msg != ""


def test_uncounted_tool_does_nothing():
    s = {"builtin_calls": 5, "last_reset_at": 0.0}
    exit_code, msg = _decide("Read", s)
    assert exit_code == 0
    assert msg == ""
    assert s["builtin_calls"] == 5    # untouched


# ---------------------------------------------------------------------------
# Project-root discovery for state file location.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("marker", [".git", "pyproject.toml", ".claude"])
def test_find_project_root_walks_up_to_marker(tmp_path, marker):
    """A deep cwd inside a project resolves to the marker's directory."""
    project = tmp_path / "myproject"
    project.mkdir()
    if marker == "pyproject.toml":
        (project / marker).write_text("[project]\nname = 'x'\n", encoding="utf-8")
    else:
        (project / marker).mkdir()
    deep = project / "src" / "nested" / "deeper"
    deep.mkdir(parents=True)

    assert _find_project_root(deep) == project.resolve()


def test_find_project_root_returns_cwd_when_no_marker(tmp_path):
    """Without any marker in the ancestor chain, fall back to the original
    cwd so the state file lands somewhere predictable rather than at /."""
    deep = tmp_path / "no" / "markers" / "here"
    deep.mkdir(parents=True)

    assert _find_project_root(deep) == deep


def test_find_project_root_does_not_ascend_past_home(tmp_path, monkeypatch):
    """Walk must stop at $HOME to avoid clobbering /Users/ or /. Even if a
    marker exists above HOME, the walk must not surface it."""
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))
    # Marker placed ABOVE the fake home — it should NOT be discovered.
    (tmp_path / ".git").mkdir()
    deep = fake_home / "projects" / "foo"
    deep.mkdir(parents=True)

    assert _find_project_root(deep) == deep


def test_find_project_root_inner_marker_wins(tmp_path):
    """If an inner repo is nested under an umbrella project that also has a
    marker, the inner one wins — each repo gets its own state."""
    umbrella = tmp_path / "umbrella"
    umbrella.mkdir()
    (umbrella / ".claude").mkdir()
    inner = umbrella / "repo"
    inner.mkdir()
    (inner / ".git").mkdir()
    deep = inner / "src"
    deep.mkdir()

    assert _find_project_root(deep) == inner.resolve()


def test_state_path_uses_discovered_root(tmp_path):
    """End-to-end: state file lands under the project root, not at the
    arbitrary deep cwd where a built-in tool happened to fire."""
    project = tmp_path / "proj"
    project.mkdir()
    (project / ".git").mkdir()
    deep = project / "themes" / "art-nouveau-jade" / "fonts"
    deep.mkdir(parents=True)

    sp = _state_path(deep)
    assert sp == project.resolve() / ".claude" / "mcp-enforcement-state.json"


# ---------------------------------------------------------------------------
# End-to-end main() via stdin/stdout
# ---------------------------------------------------------------------------


def _invoke(tool_name, *, session_id="test-session-uuid", cwd=None) -> tuple[int, str]:
    """Drive main() with a synthetic PreToolUse event, return (exit, stderr)."""
    event = {
        "hook_event_name": "PreToolUse",
        "tool_name": tool_name,
        "tool_input": {},
        "session_id": session_id,
    }
    if cwd is not None:
        event["cwd"] = str(cwd)

    stdin = io.StringIO(json.dumps(event))
    stderr = io.StringIO()
    with patch.object(sys, "stdin", stdin), patch.object(sys, "stderr", stderr):
        rc = main()
    return rc, stderr.getvalue()


def test_main_persists_state_to_disk(tmp_path):
    rc, _ = _invoke("Edit", cwd=tmp_path)
    assert rc == 0

    state = _read_state(_state_path(tmp_path))
    assert "test-session-uuid" in state
    assert state["test-session-uuid"]["builtin_calls"] == 1


def test_main_accumulates_across_calls(tmp_path):
    for _ in range(5):
        rc, _ = _invoke("Bash", cwd=tmp_path)
        assert rc == 0
    state = _read_state(_state_path(tmp_path))
    assert state["test-session-uuid"]["builtin_calls"] == 5


def test_main_never_blocks_records_gap(tmp_path):
    """Fail-open (#19): even past the mutator threshold, main() ALWAYS exits 0
    — the hook records the gap, it never blocks the edit."""
    rcs = []
    for _ in range(BLOCK_THRESHOLD + 2):
        rc, _ = _invoke("Edit", cwd=tmp_path)
        rcs.append(rc)
    assert all(rc == 0 for rc in rcs)
    events = _read_events(_events_path(tmp_path))
    assert any(e.get("action") == "consultation_gap" for e in events)


def test_main_compliance_read_resets_disk_state(tmp_path):
    for _ in range(BLOCK_THRESHOLD - 1):
        _invoke("Edit", cwd=tmp_path)
    _invoke("mcp__mcm-engine__search", cwd=tmp_path)
    state = _read_state(_state_path(tmp_path))
    assert state["test-session-uuid"]["builtin_calls"] == 0


def test_main_separate_sessions_have_separate_counters(tmp_path):
    for _ in range(5):
        _invoke("Edit", cwd=tmp_path, session_id="session-A")
    for _ in range(2):
        _invoke("Edit", cwd=tmp_path, session_id="session-B")

    state = _read_state(_state_path(tmp_path))
    assert state["session-A"]["builtin_calls"] == 5
    assert state["session-B"]["builtin_calls"] == 2


def test_main_handles_malformed_event_gracefully():
    """A garbage stdin payload must fail open — never brick the harness."""
    stdin = io.StringIO("not-valid-json")
    stderr = io.StringIO()
    with patch.object(sys, "stdin", stdin), patch.object(sys, "stderr", stderr):
        rc = main()
    assert rc == 0


def test_main_handles_empty_stdin():
    stdin = io.StringIO("")
    stderr = io.StringIO()
    with patch.object(sys, "stdin", stdin), patch.object(sys, "stderr", stderr):
        rc = main()
    assert rc == 0


def test_main_handles_corrupt_state_file(tmp_path):
    """If the state file gets corrupted, the hook should still work."""
    sp = _state_path(tmp_path)
    sp.parent.mkdir(parents=True, exist_ok=True)
    sp.write_text("not valid json {{{", encoding="utf-8")

    rc, _ = _invoke("Edit", cwd=tmp_path)
    assert rc == 0
    # And the state file should have been rebuilt.
    state = _read_state(sp)
    assert state["test-session-uuid"]["builtin_calls"] == 1


# ---------------------------------------------------------------------------
# State file pruning — old session entries get dropped so the file doesn't
# grow forever.
# ---------------------------------------------------------------------------


# A realistic "now" timestamp comfortably past `STATE_TTL_SECONDS` from
# the unix epoch, so `now - ttl` stays positive and an epoch-0 entry
# actually qualifies as stale.
_NOW = 1_700_000_000.0


def test_prune_drops_entries_older_than_ttl():
    state = {
        "fresh-session": {"builtin_calls": 3, "last_reset_at": _NOW - 60},
        "stale-session": {"builtin_calls": 7, "last_reset_at": _NOW - STATE_TTL_SECONDS - 1},
        "ancient-session": {"builtin_calls": 1, "last_reset_at": 0.0},
    }
    _prune_stale(state, now=_NOW)
    assert "fresh-session" in state
    assert "stale-session" not in state
    assert "ancient-session" not in state


def test_prune_keeps_entries_at_ttl_boundary():
    """Entries exactly at the boundary stay — only strictly older drops."""
    state = {
        "boundary-session": {"builtin_calls": 1, "last_reset_at": _NOW - STATE_TTL_SECONDS},
    }
    _prune_stale(state, now=_NOW)
    assert "boundary-session" in state


def test_prune_tolerates_missing_last_reset_at():
    """An entry missing last_reset_at counts as fresh (we don't know when
    it was last touched, so don't penalize it)."""
    state = {"weird-session": {"builtin_calls": 5}}
    _prune_stale(state, now=_NOW)
    assert "weird-session" in state


def test_prune_tolerates_non_dict_entries():
    """If something garbage ended up in the state file, don't blow up."""
    state = {"weird-session": "not-a-dict", "good-session": {"last_reset_at": _NOW}}
    _prune_stale(state, now=_NOW)
    # The non-dict entry is kept untouched (we only know how to evaluate dicts).
    assert "good-session" in state


def test_main_invocation_prunes_stale_entries(tmp_path):
    """End-to-end: a stale entry on disk gets evicted when the hook fires."""
    sp = _state_path(tmp_path)
    sp.parent.mkdir(parents=True, exist_ok=True)
    sp.write_text(json.dumps({
        "stale": {"builtin_calls": 99, "last_reset_at": 0.0},
        "fresh": {"builtin_calls": 2, "last_reset_at": 9_999_999_999.0},  # year 2286
    }), encoding="utf-8")

    rc, _ = _invoke("Edit", cwd=tmp_path, session_id="brand-new")
    assert rc == 0

    state = _read_state(sp)
    assert "stale" not in state
    assert "fresh" in state
    assert "brand-new" in state


# ---------------------------------------------------------------------------
# CLI subcommand — `mcm-engine hook` must route to the hook's main().
# ---------------------------------------------------------------------------


def test_mcm_engine_hook_subcommand_invokes_hook(tmp_path, monkeypatch):
    """`mcm-engine hook` reads stdin and runs the enforcement script. The
    user-facing wiring in settings.local.json points at this command;
    if it stops dispatching, every hook in the world silently breaks."""
    from mcm_engine.cli import main as cli_main

    event = json.dumps({
        "tool_name": "Edit",
        "session_id": "cli-route-test",
        "cwd": str(tmp_path),
    })
    monkeypatch.setattr(sys, "argv", ["mcm-engine", "hook"])
    monkeypatch.setattr(sys, "stdin", io.StringIO(event))

    with pytest.raises(SystemExit) as exc:
        cli_main()
    assert exc.value.code == 0

    state = _read_state(_state_path(tmp_path))
    assert state["cli-route-test"]["builtin_calls"] == 1


# ---------------------------------------------------------------------------
# opencode compatibility — lowercase built-in names + <server>_<tool> MCP.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("opencode_tool", [
    "edit",
    "write",
    "bash",
    "apply_patch",
])
def test_opencode_lowercase_builtins_recognized(opencode_tool):
    assert _normalize_builtin_tool(opencode_tool) == opencode_tool


@pytest.mark.parametrize("claude_tool, normalized", [
    ("Edit", "edit"),
    ("Write", "write"),
    ("Bash", "bash"),
    ("NotebookEdit", "notebookedit"),
])
def test_claude_capitalized_builtins_normalize_to_lowercase(claude_tool, normalized):
    assert _normalize_builtin_tool(claude_tool) == normalized


def test_unknown_tool_does_not_normalize():
    assert _normalize_builtin_tool("read") is None       # opencode read is NOT counted
    assert _normalize_builtin_tool("Read") is None       # nor is Claude's Read
    assert _normalize_builtin_tool("grep") is None
    assert _normalize_builtin_tool("") is None


@pytest.mark.parametrize("opencode_mcp_tool", [
    "mcm-engine_search",
    "knowledge_report_error",
    "any-server-name_sync_rules",
    "myserver_session_start",
    "myserver_get_resume_context",
    "myserver_read_rule",
])
def test_opencode_mcp_compliance_format_recognized(opencode_mcp_tool):
    assert _is_compliance_mcp_tool(opencode_mcp_tool) is True


@pytest.mark.parametrize("bare_tool", [
    "search",
    "report_error",
    "sync_rules",
    "session_start",
    "get_resume_context",
    "read_rule",
])
def test_bare_compliance_name_recognized(bare_tool):
    """Useful for tests + harnesses that don't prefix at all."""
    assert _is_compliance_mcp_tool(bare_tool) is True


def test_opencode_apply_patch_gap_allowed_at_threshold():
    """apply_patch is opencode-only and mutates files — it advances the
    mutator count like edit/write, but is still allowed (fail-open)."""
    s = {"builtin_calls": BLOCK_THRESHOLD - 1,
         "mutator_calls": BLOCK_THRESHOLD - 1, "last_reset_at": 0.0}
    exit_code, msg = _decide("apply_patch", s)
    assert exit_code == 0
    assert "BLOCKED" not in msg


def test_opencode_lowercase_edit_gap_allowed_at_threshold():
    s = {"builtin_calls": BLOCK_THRESHOLD - 1,
         "mutator_calls": BLOCK_THRESHOLD - 1, "last_reset_at": 0.0}
    exit_code, _ = _decide("edit", s)
    assert exit_code == 0


def test_opencode_lowercase_bash_counts_but_does_not_block():
    s = {"builtin_calls": BLOCK_THRESHOLD - 1, "last_reset_at": 0.0}
    exit_code, _ = _decide("bash", s)
    assert exit_code == 0
    assert s["builtin_calls"] == BLOCK_THRESHOLD


def test_opencode_mcp_search_resets_counter():
    s = {"builtin_calls": 15, "last_reset_at": 0.0}
    exit_code, _ = _decide("mcm-engine_search", s)
    assert exit_code == 0
    assert s["builtin_calls"] == 0


def test_mixed_session_claude_and_opencode_naming(tmp_path):
    """Pathological scenario: a session that somehow sees both naming
    styles (impossible in practice, but proves the hook is style-agnostic
    end-to-end). All file mutations must count regardless of casing."""
    for tool in ["Edit", "edit", "Write", "write", "Bash", "bash"]:
        _invoke(tool, cwd=tmp_path, session_id="mixed")
    state = _read_state(_state_path(tmp_path))
    assert state["mixed"]["builtin_calls"] == 6


def test_mcm_engine_hook_subcommand_fail_open_at_gap(tmp_path, monkeypatch):
    """Fail-open (#19): even loaded past the mutator threshold, the CLI hook
    exits 0 — it never blocks, so a down backend can never brick edits."""
    from mcm_engine.cli import main as cli_main

    sp = _state_path(tmp_path)
    sp.parent.mkdir(parents=True, exist_ok=True)
    sp.write_text(json.dumps({
        "gap-session": {"builtin_calls": BLOCK_THRESHOLD - 1,
                        "mutator_calls": BLOCK_THRESHOLD - 1, "last_reset_at": 9e9},
    }), encoding="utf-8")

    event = json.dumps({
        "tool_name": "Edit",
        "session_id": "gap-session",
        "cwd": str(tmp_path),
    })
    monkeypatch.setattr(sys, "argv", ["mcm-engine", "hook"])
    monkeypatch.setattr(sys, "stdin", io.StringIO(event))

    with pytest.raises(SystemExit) as exc:
        cli_main()
    assert exc.value.code == 0


# ---------------------------------------------------------------------------
# Mutator-only block: Bash inflates the warn budget but must NOT drive the
# block. Only file mutators (edit/write/notebookedit/apply_patch) can block.
# ---------------------------------------------------------------------------


def test_bash_increments_total_not_mutator_count():
    s = _empty_state()
    _decide("Bash", s)
    assert s["builtin_calls"] == 1
    assert s.get("mutator_calls", 0) == 0


def test_edit_increments_both_counters():
    s = _empty_state()
    _decide("Edit", s)
    assert s["builtin_calls"] == 1
    assert s["mutator_calls"] == 1


def test_bash_inflation_does_not_block_a_later_edit():
    # Read-only Bash drove the total high, but mutator_calls is low — a
    # subsequent Edit must NOT block. This is the real false-block this
    # change fixes.
    s = {"builtin_calls": 100, "mutator_calls": 3, "last_reset_at": 0.0}
    exit_code, _ = _decide("Edit", s)
    assert exit_code == 0
    assert s["mutator_calls"] == 4


def test_gap_is_driven_by_mutator_count_only():
    s = _empty_state()
    for _ in range(BLOCK_THRESHOLD - 1):
        rc, _ = _decide("Edit", s)
        assert rc == 0
    rc, msg = _decide("Edit", s)
    assert rc == 0                       # fail-open: never blocks
    assert msg != ""
    assert s["mutator_calls"] == BLOCK_THRESHOLD


def test_many_bash_then_edit_not_blocked(tmp_path):
    """Regression for the real false-block: a long run of read-only Bash
    followed by a single Edit must be allowed. Under the old total-counter
    behavior this blocked at the 20th built-in call."""
    for _ in range(BLOCK_THRESHOLD + 10):
        _invoke("Bash", cwd=tmp_path, session_id="bashy")
    rc, _ = _invoke("Edit", cwd=tmp_path, session_id="bashy")
    assert rc == 0


def test_compliance_read_resets_both_counters():
    s = {"builtin_calls": 30, "mutator_calls": 15, "last_reset_at": 0.0}
    _decide("mcp__mcm-engine__search", s)
    assert s["builtin_calls"] == 0
    assert s["mutator_calls"] == 0


# ---------------------------------------------------------------------------
# Event logging: warn + block events append to a JSONL diagnostic log so the
# thresholds can be tuned from real data rather than guesswork.
# ---------------------------------------------------------------------------


def test_consultation_gap_event_is_logged(tmp_path):
    for _ in range(BLOCK_THRESHOLD):
        _invoke("Edit", cwd=tmp_path, session_id="gap")
    events = _read_events(_events_path(tmp_path))
    gaps = [e for e in events if e.get("action") == "consultation_gap"]
    assert len(gaps) >= 1
    assert gaps[-1]["tool"].lower() == "edit"
    assert gaps[-1]["mutator_calls"] == BLOCK_THRESHOLD
    assert gaps[-1]["session_id"] == "gap"


@pytest.mark.usefixtures("count_nag")
def test_warn_event_is_logged(tmp_path):
    for _ in range(WARN_THRESHOLD):
        _invoke("Edit", cwd=tmp_path, session_id="wrn")
    events = _read_events(_events_path(tmp_path))
    assert any(e.get("action") == "warn" for e in events)


def test_silent_allow_is_not_logged(tmp_path):
    _invoke("Edit", cwd=tmp_path, session_id="silent")  # 1 edit, below warn
    assert _read_events(_events_path(tmp_path)) == []


def test_compliance_read_is_not_logged(tmp_path):
    _invoke("mcp__mcm-engine__search", cwd=tmp_path, session_id="cr")
    assert _read_events(_events_path(tmp_path)) == []


# ---------------------------------------------------------------------------
# The nudge has to actually reach the model
# ---------------------------------------------------------------------------
# Diagnosed 2026-09-07: this hook was registered, ran in 0.33s against a 2s
# timeout, and counted correctly -- and wrote every nudge to STDERR with EXIT 0.
# Claude Code surfaces a PreToolUse hook's stderr to the model only on exit 2
# (block); on exit 0 it is debug output the model never sees. The agent received
# ZERO nudges across several hundred built-in tool calls in a full session.
#
# The hook is deliberately fail-open (issue #19), so exit 2 is not an option:
# a warning that blocks is not a warning. The non-blocking channel is JSON on
# STDOUT, which is what hooks/session_start.py already uses successfully.

def _drive_json(tmp_path, tool="Bash", n=1, session="jsonprobe"):
    """Drive main() and return (exit_code, parsed stdout json or None)."""
    import io
    import json as _json
    import sys as _sys
    from unittest.mock import patch

    # Return the last NON-EMPTY stdout payload seen across the n calls. Under
    # once-per-crossing (issue #144) most calls after the crossing are silent,
    # so the final call's payload is usually empty; what the model actually saw
    # is the most recent non-empty one.
    out = None
    for _ in range(n):
        stdin = io.StringIO(_json.dumps({
            "session_id": session, "tool_name": tool,
            "tool_input": {"command": "echo x"}, "cwd": str(tmp_path)}))
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch.object(_sys, "stdin", stdin), \
             patch.object(_sys, "stdout", stdout), \
             patch.object(_sys, "stderr", stderr):
            rc = main()
        text = stdout.getvalue().strip()
        if text:
            out = _json.loads(text)
    return rc, out


@pytest.mark.usefixtures("count_nag")
def test_a_nudge_is_emitted_as_json_on_stdout(tmp_path):
    """stderr on exit 0 is invisible to the model. JSON on stdout is not."""
    rc, payload = _drive_json(tmp_path, n=WARN_THRESHOLD + 1)
    assert rc == 0, "the hook is fail-open and must never block"
    assert payload is not None, "nudge went nowhere the model can see it"
    hso = payload["hookSpecificOutput"]
    assert hso["hookEventName"] == "PreToolUse"
    assert "mcm-engine" in hso["additionalContext"]


def test_a_quiet_call_emits_no_json(tmp_path):
    """Only speak when there is something to say; an empty payload on every
    single tool call is noise the agent learns to skip."""
    rc, payload = _drive_json(tmp_path, n=1, session="quietprobe")
    assert rc == 0
    assert payload is None


@pytest.mark.usefixtures("count_nag")
def test_the_nudge_names_a_tool_that_actually_exists(tmp_path):
    """It said `mcp__knowledge__search`. The tool in this deployment is
    `mcp__mcm-engine__search`, so an agent obeying literally would call
    something that does not exist."""
    _, payload = _drive_json(tmp_path, n=WARN_THRESHOLD + 1, session="nameprobe")
    text = payload["hookSpecificOutput"]["additionalContext"]
    assert "mcp__knowledge__search" not in text


# ---------------------------------------------------------------------------
# Escalate a consultation gap to the human, not to a dead end
# ---------------------------------------------------------------------------
# Item 1(b), 2026-09-07. The hook has never blocked. RULE #61 records the reason
# as fail-open safety -- a block would strand the agent when the knowledge
# backend is down, "the one moment it cannot call a reset tool". TESTED AND
# FALSE: the counter resets in _decide on the PreToolUse ATTEMPT, before the
# tool runs and regardless of whether it succeeds, so a down backend traps
# nothing.
#
# What IS a real trap, and was never written down: a subagent with a restricted
# toolset. `statusline-setup` ships with Tools: Read, Edit and no MCP tools at
# all, so a hard deny would strand it permanently with no reset available to it.
#
# So the gap escalates with permissionDecision "ask": the tool still is not
# denied by the hook, the human decides. Worst case becomes one click rather
# than a stuck agent, which also covers the restricted-subagent trap.

def test_a_consultation_gap_asks_the_human(tmp_path):
    rc, payload = _drive_json(tmp_path, tool="Edit",
                              n=BLOCK_THRESHOLD + 1, session="gapask")
    assert rc == 0, "still never a hard deny; the human is the escape hatch"
    hso = payload["hookSpecificOutput"]
    assert hso["permissionDecision"] == "ask"
    assert "mcm-engine" in hso["permissionDecisionReason"]


@pytest.mark.usefixtures("count_nag")
def test_a_mere_warning_does_not_ask(tmp_path):
    """Warnings are for the model to read, not for Eric to click through."""
    _, payload = _drive_json(tmp_path, tool="Bash",
                             n=WARN_THRESHOLD + 1, session="warnonly")
    hso = payload["hookSpecificOutput"]
    assert "permissionDecision" not in hso
    assert "additionalContext" in hso


@pytest.mark.usefixtures("count_nag")
def test_bash_never_asks_however_many_calls(tmp_path):
    """Only file mutators can reach a gap. Read-only investigation must never
    put a permission prompt in front of the user."""
    _, payload = _drive_json(tmp_path, tool="Bash",
                             n=BLOCK_THRESHOLD + 5, session="bashnoask")
    assert "permissionDecision" not in payload["hookSpecificOutput"]


def test_the_thresholds_match_what_the_contract_advertises(tmp_path):
    """CLAUDE.md has always said warn at 8, block at 20. The code drifted to 3
    and 6, and warn-at-3 fired twice inside one turn of read-only work."""
    assert WARN_THRESHOLD == 8
    assert BLOCK_THRESHOLD == 20


# ---------------------------------------------------------------------------
# Once per threshold crossing + per-agent counters (issue #144)
# ---------------------------------------------------------------------------
# Before this, once a streak passed WARN_THRESHOLD the full ~1 KB nudge was
# re-attached to EVERY later built-in call until a reset tool ran — 3,457 times
# in one measured session. And subagents share the parent's session_id, so a
# fresh subagent inherited the parent's streak and was nudged for calls it never
# made. The fix: full text once per crossing, throttled one-line reminders
# after, and state keyed per agent.

_FULL_NUDGE_MARK = "STOP. Project contract requires"
_FULL_GAP_MARK = "CONSULTATION GAP recorded"


def _drive_collect(tmp_path, tool="Bash", n=1, session="collect", agent_id=None):
    """Drive main() n times and return the list of per-call stdout payloads
    (None for a silent call), so a test can count what the model actually saw."""
    import io
    import json as _json
    import sys as _sys
    from unittest.mock import patch

    payloads = []
    for _ in range(n):
        event = {"session_id": session, "tool_name": tool,
                 "tool_input": {"command": "echo x"}, "cwd": str(tmp_path)}
        if agent_id is not None:
            event["agent_id"] = agent_id
        stdin = io.StringIO(_json.dumps(event))
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch.object(_sys, "stdin", stdin), \
             patch.object(_sys, "stdout", stdout), \
             patch.object(_sys, "stderr", stderr):
            main()
        text = stdout.getvalue().strip()
        payloads.append(_json.loads(text) if text else None)
    return payloads


def _ctx_of(payload):
    if not payload:
        return ""
    hso = payload.get("hookSpecificOutput", {})
    return hso.get("additionalContext") or hso.get("permissionDecisionReason") or ""


@pytest.mark.usefixtures("count_nag")
def test_full_nudge_fires_once_per_crossing(tmp_path):
    """A 40-call Bash streak yields exactly ONE full nudge, plus a bounded
    handful of short reminders — not 33 copies of the full text."""
    payloads = _drive_collect(tmp_path, tool="Bash", n=40, session="streak")
    full = [p for p in payloads if _FULL_NUDGE_MARK in _ctx_of(p)]
    spoken = [p for p in payloads if _ctx_of(p)]
    assert len(full) == 1, f"full nudge should fire once, fired {len(full)}x"
    # Everything else the model saw is a short reminder, and there are few.
    full_len = len(_ctx_of(full[0]))
    shorts = [p for p in spoken if _FULL_NUDGE_MARK not in _ctx_of(p)]
    assert len(shorts) <= 5
    assert all(len(_ctx_of(p)) < full_len for p in shorts)


@pytest.mark.usefixtures("count_nag")
def test_a_compliance_read_rearms_the_full_nudge(tmp_path):
    """After a look-first read resets the streak, the NEXT crossing must get the
    full text again — otherwise the nudge is a once-per-session event."""
    # First crossing.
    first = _drive_collect(tmp_path, tool="Bash", n=WARN_THRESHOLD, session="rearm")
    assert any(_FULL_NUDGE_MARK in _ctx_of(p) for p in first)
    # Compliance read resets the streak.
    _drive_collect(tmp_path, tool="mcp__mcm-engine__search", n=1, session="rearm")
    # Second crossing after the reset.
    second = _drive_collect(tmp_path, tool="Bash", n=WARN_THRESHOLD, session="rearm")
    assert any(_FULL_NUDGE_MARK in _ctx_of(p) for p in second), \
        "the full nudge must re-arm after a compliance reset"


@pytest.mark.usefixtures("count_nag")
def test_a_subagent_starts_at_zero(tmp_path):
    """A subagent shares the parent's session_id but carries its own agent_id.
    Keying on agent_id means it does not inherit the parent's streak."""
    # Parent drives well past the threshold under the bare session_id.
    _drive_collect(tmp_path, tool="Bash", n=WARN_THRESHOLD + 5, session="shared")
    # A subagent (same session_id, distinct agent_id) makes its first few calls.
    sub = _drive_collect(tmp_path, tool="Bash", n=WARN_THRESHOLD - 1,
                         session="shared", agent_id="sub-1")
    assert all(p is None for p in sub), \
        "subagent inherited the parent's nudge streak"
    # And it still gets nudged once it crosses on its OWN count.
    sub_cross = _drive_collect(tmp_path, tool="Bash", n=2,
                               session="shared", agent_id="sub-1")
    assert any(_FULL_NUDGE_MARK in _ctx_of(p) for p in sub_cross)


def test_gap_reason_is_terse_after_the_first(tmp_path):
    """The approval prompt still fires on every edit past the gap (that is the
    gate), but the full ~1 KB reason is sent only once per crossing."""
    payloads = _drive_collect(tmp_path, tool="Edit", n=BLOCK_THRESHOLD + 3,
                              session="gapterse")
    asks = [p for p in payloads
            if p and p.get("hookSpecificOutput", {}).get("permissionDecision") == "ask"]
    assert len(asks) >= 3, "every edit past the gap must still ask"
    full_gap = [p for p in asks if _FULL_GAP_MARK in _ctx_of(p)]
    assert len(full_gap) == 1, "the full gap reason fires once per crossing"
