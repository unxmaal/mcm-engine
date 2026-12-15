"""#301 part C: every unprompted observation in a transcript is labelled by whether its entries were opened."""
from __future__ import annotations

import json

from mcm_engine.eval import hook_outcomes as ho

from .test_hook_outcomes_293 import STOP, _cli, _write, ctx, res, use

LINE = "[MCM observation C2PZ] Decision knowledge#41 (release-path) depended on rule#12. rule#12 was replaced by rule#31 on 12 December."
GET = "mcp__mcm-engine__get_entry"
T0 = "2026-12-15T10:00:00.000Z"


def at(record, stamp=T0, **extra):
    return {**record, "timestamp": stamp, **extra}


def notice(line=LINE, stamp=T0):
    return at(ctx("hook-1", line, event="UserPromptSubmit"), stamp)


def wake(line=LINE, stamp=T0):
    text = f"<system-reminder>\nUserPromptSubmit hook blocking error from command: \"mcm-hook prepared cognition-wake\":\n{line}\n</system-reminder>"
    return at({"type": "user", "message": {"role": "user", "content": [{"type": "text", "text": text}]}}, stamp)


def busy(n, prefix="b"):
    return [x for i in range(n) for x in (use(f"{prefix}{i}", command="ls"), res(f"{prefix}{i}"))]


def one(*records, **kw):
    (row,) = [r for r in ho.label_records(list(records), **kw) if r["kind"] == "observation"]
    return row


def test_a_notice_followed_by_a_get_entry_on_one_of_its_references_is_opened():
    row = one(notice(), use("t1", command="ls"), res("t1"), use("t2", GET, entity_type="rule", entry_id=31), res("t2"))
    assert (row["kind"], row["outcome"], row["notice"], row["channel"]) == ("observation", "opened", "C2PZ", "context")
    assert row["ids"] == ["knowledge:41", "rule:12", "rule:31"] and row["fetched"] is True
    assert "text" not in row and "release-path" not in json.dumps(row)


def test_reading_some_other_entry_or_failing_to_read_is_not_opened():
    tail = busy(4)
    assert one(notice(), use("t1", GET, entity_type="rule", entry_id=99), res("t1"), *tail)["outcome"] == "not_opened"
    assert one(notice(), use("t1", GET, entity_type="rule", entry_id=12), res("t1", "NOT_FOUND", True), *tail)["outcome"] == "not_opened"
    assert one(notice(), use("t1", "mcp__mcm-engine__search", query="rule#12"), res("t1"), *tail)["outcome"] == "not_opened"


def test_a_read_after_five_main_calls_is_outside_the_window():
    recs = [notice(), *busy(5), use("g", GET, entity_type="rule", entry_id=12), res("g")]
    row = one(*recs)
    assert (row["outcome"], row["fetched"]) == ("not_opened", False)
    assert one(*recs, window=6)["outcome"] == "opened"


def test_a_read_more_than_thirty_minutes_later_is_outside_the_window():
    late = at(use("g", GET, entity_type="rule", entry_id=12), "2026-12-15T10:30:01.000Z")
    assert one(notice(), late, res("g"))["outcome"] == "not_opened"
    just = at(use("g", GET, entity_type="rule", entry_id=12), "2026-12-15T10:29:59.000Z")
    assert one(notice(), just, res("g"))["outcome"] == "opened"


def test_a_transcript_that_ends_before_five_calls_is_unknown():
    assert one(notice())["outcome"] == "unknown"
    assert one(notice(), *busy(4))["outcome"] == "unknown"
    assert one(notice(), *busy(5))["outcome"] == "not_opened"
    quiet = at({"type": "user", "message": {"content": "next"}}, "2026-12-15T11:00:00.000Z")
    assert one(notice(), *busy(2), quiet)["outcome"] == "not_opened"


def test_a_compaction_before_five_calls_is_unknown_even_if_the_entry_is_read_later():
    for cut in ({"type": "system", "subtype": "compact_boundary"},
                {"type": "user", "isCompactSummary": True, "message": {"content": "summary"}}):
        recs = [notice(), *busy(2), cut, use("g", GET, entity_type="rule", entry_id=12), res("g"), *busy(4, "c")]
        assert one(*recs)["outcome"] == "unknown"
    before = [notice(), use("g", GET, entity_type="rule", entry_id=12), res("g"), {"type": "system", "subtype": "compact_boundary"}]
    assert one(*before)["outcome"] == "opened"


def test_a_subagents_calls_neither_open_the_entry_nor_use_up_the_window():
    side = at(use("s1", GET, entity_type="rule", entry_id=12), isSidechain=True)
    assert one(notice(), side, res("s1"), *busy(5))["outcome"] == "not_opened"
    agent = at(use("s2", GET, entity_type="rule", entry_id=12), agentId="a7")
    assert one(notice(), agent, res("s2"), *busy(5))["outcome"] == "not_opened"
    noise = [at(use(f"s{i}", command="ls"), isSidechain=True) for i in range(6)]
    assert one(notice(), *noise, use("g", GET, entity_type="rule", entry_id=12), res("g"))["outcome"] == "opened"


def test_the_wake_form_is_recognised():
    row = one(wake(), use("g", GET, entity_type="knowledge", entry_id=41), res("g"))
    assert (row["outcome"], row["channel"], row["notice"], row["event"]) == ("opened", "wake", "C2PZ", "UserPromptSubmit")
    async_form = at({"type": "attachment", "attachment": {"type": "async_hook_response", "hookEvent": "UserPromptSubmit",
                     "hookName": "UserPromptSubmit", "exitCode": 2, "stderr": LINE + "\n", "stdout": "", "response": {}}})
    assert one(async_form, *busy(5))["channel"] == "wake"


def test_one_notice_delivered_in_two_records_is_one_row():
    got = [r for r in ho.label_records([wake(), {**wake(), "uuid": "u2"}, notice(), *busy(5)]) if r["kind"] == "observation"]
    assert len(got) == 1


def test_a_notice_quoted_in_a_tool_result_or_typed_by_the_user_is_not_a_notice():
    quoted = [use("t1", command="cat events"), res("t1", LINE), use("t2", command="ls"),
              at({"type": "user", "message": {"content": "what does this mean: " + LINE}})]
    assert [r for r in ho.label_records(quoted) if r["kind"] == "observation"] == []


def test_other_hook_messages_are_labelled_as_before_beside_a_notice():
    got = ho.label_records([use("t1", command="ls"), ctx("t1", STOP), res("t1"), notice(), use("t2", "mcp__mcm-engine__search", query="x")])
    assert [(r["kind"], r["outcome"]) for r in got] == [("gate", "complied"), ("observation", "unknown")]


def test_summary_and_ledger_count_notices_under_their_own_kind(tmp_path):
    _write(tmp_path / "a.jsonl", [notice(), use("g", GET, entity_type="rule", entry_id=12), res("g"),
                                  notice(LINE.replace("C2PZ", "D3QA")), *busy(5), notice(LINE.replace("C2PZ", "E4RB"))])
    p = _cli(str(tmp_path), "--out", str(tmp_path / "ledger.jsonl"))
    assert p.returncode == 0, p.stderr
    assert "observation" in p.stdout and "opened" in p.stdout and "helpful" not in p.stdout
    rep = json.loads(_cli(str(tmp_path), "--json").stdout)
    assert rep["by_kind"]["observation"] == {"opened": 1, "not_opened": 1, "unknown": 1}
    assert (rep["messages"], rep["labelled"]) == (3, 2)
    ledger = [json.loads(line) for line in (tmp_path / "ledger.jsonl").read_text(encoding="utf-8").split("\n") if line]
    assert [(r["kind"], r["notice"], r["outcome"]) for r in ledger] == [
        ("observation", "C2PZ", "opened"), ("observation", "D3QA", "not_opened"), ("observation", "E4RB", "unknown")]
