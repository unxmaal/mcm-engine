"""hook-outcomes scores the asks for an unstored fix and the subagent hand-overs (#381)."""
from __future__ import annotations

import json

import pytest

from mcm_engine.eval import hook_outcomes as ho

DRAFT = ("[mcm-engine] A fix was not stored. `uv run pytest -q` failed with:\n  KeyError: 'x'\n"
         "and passed after edits to a.py.\nIf it would bite again, store it now with add_rule.")
HANDED = DRAFT.replace("A fix was not stored.", "A subagent (general-purpose) made a fix and did not store it.")
BARE = DRAFT.replace("A fix was not stored.", "A subagent made a fix and did not store it.")
RULE = "mcp__mcm-engine__add_rule"


def use(tid, name="Bash", agent=None):
    rec = {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": tid, "name": name, "input": {}}]}}
    return {**rec, "agentId": agent, "isSidechain": True} if agent else rec


def res(tid):
    return {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": tid, "content": "ok"}]}}


def note(tid, text):
    return {"type": "attachment", "attachment": {"type": "hook_additional_context", "content": [text],
                                                 "hookName": "PreToolUse", "toolUseID": tid, "hookEvent": "PreToolUse"}}


def block(text, event="Stop", uuid="u1", agent=None):
    rec = {"type": "attachment", "uuid": uuid, "attachment": {
        "type": "hook_blocking_error", "hookName": event, "hookEvent": event, "toolUseID": "x-" + uuid,
        "blockingError": {"blockingError": text, "command": '"/h/mcm-hook" prepared stop'}}}
    return {**rec, "agentId": agent, "isSidechain": True} if agent else rec


def one(*records, **kw):
    (row,) = ho.label_records(list(records), **kw)
    return row


@pytest.mark.parametrize("after, outcome", [
    ([use("t2", RULE)], "stored"),
    ([use("t2", "mcp__mcm-engine__add_negative")], "stored"),
    ([use("t2", "mcp__mcm-engine__report_error"), use("t3")], "reported"),
    ([use("t2", "mcp__mcm-engine__report_error"), use("t3", RULE)], "stored"),
    ([use("t2"), use("t3", "Read")], "not_stored"),
    ([], "no_followup"),
])
def test_a_fix_draft_before_a_tool_call_is_scored_by_what_the_agent_does_next(after, outcome):
    row = one(use("t1"), note("t1", DRAFT), res("t1"), *after)
    assert (row["kind"], row["where"], row["outcome"]) == ("fix_draft", "pretool", outcome)


def test_a_store_outside_the_window_does_not_count():
    recs = [use("t1"), note("t1", DRAFT), res("t1"), use("a"), use("b"), use("c", RULE)]
    assert one(*recs, window=2)["outcome"] == "not_stored"
    assert one(*recs, window=3)["outcome"] == "stored"


def test_a_stop_block_is_read_and_says_where_it_was_asked():
    row = one(use("t1"), res("t1"), block(DRAFT), use("t2", RULE))
    assert (row["kind"], row["where"], row["outcome"]) == ("fix_draft", "stop", "stored")
    row = one(use("t1", agent="a1"), block(DRAFT, "SubagentStop", agent="a1"))
    assert (row["kind"], row["where"], row["outcome"]) == ("fix_draft", "subagent_stop", "no_followup")


@pytest.mark.parametrize("text", [HANDED, BARE])
def test_a_hand_over_is_its_own_kind_at_a_tool_call_and_at_the_stop(text):
    row = one(use("t1"), note("t1", text), res("t1"), use("t2", RULE))
    assert (row["kind"], row["where"], row["outcome"]) == ("handover", "pretool", "stored")
    row = one(use("t1"), res("t1"), block(text), use("t2"))
    assert (row["kind"], row["where"], row["outcome"]) == ("handover", "stop", "not_stored")


def test_only_the_asked_agents_own_calls_count():
    recs = [use("t1", agent="a1"), note("t1", DRAFT), res("t1"), use("p1", RULE), use("t2", "Read", agent="a1")]
    recs[1]["agentId"] = "a1"
    assert one(*recs)["outcome"] == "not_stored"


def test_asks_inside_subagent_files_are_counted_and_the_report_splits_them_by_place(tmp_path):
    def write(path, records):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8", newline="\n")

    write(tmp_path / "s1.jsonl", [use("t1"), note("t1", HANDED), res("t1"), use("t2", RULE),
                                  use("t3"), res("t3"), block(DRAFT, uuid="u2"), use("t4")])
    write(tmp_path / "s1" / "subagents" / "agent-a1.jsonl", [
        use("q1", agent="a1"), {**note("q1", DRAFT), "agentId": "a1"}, res("q1"), use("q2", RULE, agent="a1"),
        block(DRAFT, "SubagentStop", uuid="u3", agent="a1")])
    got = ho.label_paths([tmp_path])
    rep = ho.summarize(got)
    assert rep["fix_asks"] == {
        "handover pretool": {"stored": 1},
        "fix_draft stop": {"not_stored": 1},
        "fix_draft pretool (subagent)": {"stored": 1},
        "fix_draft subagent_stop (subagent)": {"no_followup": 1},
    }
    text = ho.format_report(rep)
    assert "fix asks" in text and "fix_draft subagent_stop (subagent)" in text and "stored 1" in text
