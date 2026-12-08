"""Issue #242: the hooks never inject a miss, the prompt hook forgets what it
injected at a compaction, its byte cap is a cap, and its state write is keyed."""
from __future__ import annotations

import io
import json

import pytest

from mcm_engine.hooks import coverage, mcp_enforcement, post_tool_use_failure
from mcm_engine.hooks import user_prompt_submit as ups
from mcm_engine.hooks.mcp_enforcement import (
    _coverage_gate,
    _read_state,
    _state_path,
    _write_state,
    stamp_compaction_boundary,
)

PROMPT = "why did we change save_snapshot again"
HIT = "[RULE #1] the answer for save_snapshot"


def _prompt(monkeypatch, capsys, tmp_path, search, *, prompt=PROMPT, sid="s"):
    event = {"prompt": prompt, "cwd": str(tmp_path), "session_id": sid}
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(event)))
    assert ups.main(search=search) == 0
    out = capsys.readouterr().out
    return json.loads(out)["hookSpecificOutput"]["additionalContext"] if out.strip() else ""


def test_miss_prefix_is_what_the_server_sends(tmp_path):
    """The real search tool, on an empty store, opens its answer with the
    prefix the hooks test for."""
    import inspect

    from mcm_engine.db import KnowledgeDB
    from mcm_engine.schema import migrate_core
    from mcm_engine.tools.search import register_search_tools
    from mcm_engine.tracker import NudgeConfig, SessionTracker

    class Mcp:
        tools: dict = {}

        def tool(self):
            def deco(fn):
                self.tools[fn.__name__] = fn
                return fn
            return deco

    db = KnowledgeDB(str(tmp_path / "k.db"))
    migrate_core(db)
    mcp = Mcp()
    register_search_tools(mcp, db, SessionTracker(NudgeConfig()), [], "proj")
    text = mcp.tools["search"](query="zzqqnothing")
    if inspect.isawaitable(text):
        import asyncio
        text = asyncio.run(text)
    assert text.startswith(coverage.MISS_PREFIX)
    assert coverage.hits(text) == ""
    assert coverage.hits("[RULE #1] x") == "[RULE #1] x"


@pytest.mark.parametrize("miss", [
    "No results for 'save_snapshot'.",
    "No results for 'save_snapshot'.\n\n---\nstore your findings",
    "",
])
def test_miss_injects_nothing_and_marks_nothing(monkeypatch, capsys, tmp_path, miss):
    assert _prompt(monkeypatch, capsys, tmp_path, lambda q, c: miss) == ""
    assert _read_state(_state_path(tmp_path)) == {}
    # the entry is added later: the same prompt now injects it
    assert HIT in _prompt(monkeypatch, capsys, tmp_path, lambda q, c: HIT)


def test_repeat_prompt_does_not_search(monkeypatch, capsys, tmp_path):
    calls = []

    def search(q, c):
        calls.append(q)
        return HIT

    assert HIT in _prompt(monkeypatch, capsys, tmp_path, search)
    assert _prompt(monkeypatch, capsys, tmp_path, search) == ""
    assert calls == ["save_snapshot"]


@pytest.mark.parametrize("stamp", ["pre_compact", "session_start"])
def test_compaction_clears_the_injected_mark(monkeypatch, capsys, tmp_path, stamp):
    assert HIT in _prompt(monkeypatch, capsys, tmp_path, lambda q, c: HIT)
    assert _prompt(monkeypatch, capsys, tmp_path, lambda q, c: HIT) == ""

    stamp_compaction_boundary({"cwd": str(tmp_path), "session_id": "s"})
    entry = _read_state(_state_path(tmp_path))["s"]
    assert coverage.is_covered(entry, "save_snapshot") is False

    # a prompt that finds nothing must not make the topic resident again
    assert _prompt(monkeypatch, capsys, tmp_path, lambda q, c: "") == ""
    entry = _read_state(_state_path(tmp_path))["s"]
    assert coverage.is_covered(entry, "save_snapshot") is False

    assert HIT in _prompt(monkeypatch, capsys, tmp_path, lambda q, c: HIT)
    entry = _read_state(_state_path(tmp_path))["s"]
    assert coverage.is_covered(entry, "save_snapshot") is True


@pytest.mark.parametrize("cap", [64, 200, 512, 2048])
@pytest.mark.parametrize("kwlen", [4, 60, 500, 3000])
@pytest.mark.parametrize("body", ["one", "many", "wide"])
def test_emitted_bytes_never_exceed_the_cap(monkeypatch, capsys, tmp_path, cap, kwlen, body):
    monkeypatch.setenv("MCM_INJECT_MAX_BYTES", str(cap))
    keyword = "k_" + "a" * (kwlen - 2)
    result = {
        "one": "[RULE #1] " + "Y" * 9000,
        "many": "\n\n".join(f"[NEGATIVE #{i}] " + "Y" * 300 for i in range(40)),
        "wide": "\n\n".join(f"[RULE #{i}] " + "\u00e9\u4e2d" * 200 for i in range(9)),
    }[body]
    ctx = _prompt(monkeypatch, capsys, tmp_path, lambda q, c: result,
                  prompt=f"why did we change {keyword} again")
    assert ctx
    assert len(ctx.encode("utf-8")) <= cap


def test_cap_zero_disables_the_cap(monkeypatch, capsys, tmp_path):
    monkeypatch.setenv("MCM_INJECT_MAX_BYTES", "0")
    big = "[RULE #1] " + "Y" * 9000
    assert big in _prompt(monkeypatch, capsys, tmp_path, lambda q, c: big)


def _other_agent_writes_during(monkeypatch, module, tmp_path):
    """Make the hook read the state, then let another agent write its entry
    before the hook writes."""
    sp = _state_path(tmp_path)
    real = module._read_state
    done = []

    def read_then_race(path):
        state = real(path)
        if not done:
            done.append(1)
            fresh = real(path)
            fresh["other"] = {"last_reset_at": 9e12, "mark": "kept"}
            _write_state(sp, fresh, "other")
        return state

    monkeypatch.setattr(module, "_read_state", read_then_race)
    return sp


def test_prompt_hook_state_write_is_keyed(monkeypatch, capsys, tmp_path):
    # warm the mark-free path: _already_injected reads once before the search
    sp = _state_path(tmp_path)
    real = ups._read_state
    reads = []

    def read_then_race(path):
        state = real(path)
        reads.append(1)
        if len(reads) == 2:  # the read inside _mark_injected
            fresh = mcp_enforcement._read_state(path)
            fresh["other"] = {"last_reset_at": 9e12, "mark": "kept"}
            _write_state(sp, fresh, "other")
        return state

    monkeypatch.setattr(ups, "_read_state", read_then_race)
    assert HIT in _prompt(monkeypatch, capsys, tmp_path, lambda q, c: HIT)
    state = mcp_enforcement._read_state(sp)
    assert state["other"]["mark"] == "kept"
    assert "save_snapshot" in state["s"]["injected_topics"]


def _failure(monkeypatch, capsys, tmp_path, search):
    event = {"tool_name": "Bash", "cwd": str(tmp_path), "session_id": "s",
             "error": "ModuleNotFoundError: No module named 'psycopg_pool'"}
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(event)))
    assert post_tool_use_failure.main(search=search) == 0
    return capsys.readouterr().out


def test_failure_hook_state_write_is_keyed(monkeypatch, capsys, tmp_path):
    sp = _other_agent_writes_during(monkeypatch, post_tool_use_failure, tmp_path)
    out = _failure(monkeypatch, capsys, tmp_path, lambda q, c: "[ERROR #3] known fix")
    assert "[ERROR #3]" in out
    state = mcp_enforcement._read_state(sp)
    assert state["other"]["mark"] == "kept"
    assert state["s"]["failure_lookups"]


def test_failure_hook_does_not_inject_a_miss(monkeypatch, capsys, tmp_path):
    out = _failure(monkeypatch, capsys, tmp_path,
                   lambda q, c: f"No results for '{q}'.")
    assert out.strip() == ""


def test_coverage_gate_does_not_inject_a_miss(tmp_path):
    event = {"tool_name": "Bash", "cwd": str(tmp_path), "session_id": "s",
             "tool_input": {"command": "git push --force origin main"}}
    seen = []

    def search(q, c):
        seen.append(q)
        return f"No results for '{q}'."

    msg = _coverage_gate("Bash", event, {}, tmp_path, now=1e9, search=search)
    assert seen, "the gate did not treat this op as consequential"
    assert msg is None
