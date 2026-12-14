"""#315, #316: repeated records are one call; a fetch is read by the tool's real input names."""
from __future__ import annotations

from mcm_engine.eval import hook_outcomes as ho


def use(tid, name="Bash", **inp):
    return {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": tid, "name": name, "input": inp}]}}


def res(tid, text="ok", is_error=False):
    return {"type": "user", "message": {"content": [
        {"type": "tool_result", "tool_use_id": tid, "content": text, "is_error": is_error}]}}


def ctx(tid, text):
    return {"type": "attachment", "attachment": {"type": "hook_additional_context", "content": [text],
                                                 "toolUseID": tid, "hookEvent": "PreToolUse"}}


def rows(*records, **kw):
    return ho.label_records(list(records), **kw)


def one(*records, **kw):
    (row,) = rows(*records, **kw)
    return row

NAG = "[mcm-engine] STOP. Project contract requires a knowledge-base search."


def test_a_repeat_of_the_hooked_call_after_its_result_is_not_the_next_action():
    row = one(use("t1", "Edit"), ctx("t1", NAG), res("t1"), use("t1", "Edit"), use("t2", "mcp__mcm-engine__search"))
    assert row["outcome"] == "complied"
    assert one(use("t1", "Edit"), ctx("t1", NAG), res("t1"), use("t1", "Edit"), use("t2", "Bash"))["outcome"] == "ignored"


def test_a_deny_followed_by_its_own_repeat_and_then_a_new_command_is_changed():
    deny = res("t1", "PreToolUse:Bash hook error: [mcm-engine] DENIED (git-add-all, NEGATIVE #7): `git add -A` "
                     "sweeps. Instead: stage the named files.", True)
    got = rows(use("t1", command="git add -A"), deny, use("t1", command="git add -A"),
               use("t2", command="git add a.py"), res("t2"))
    assert [r["outcome"] for r in got] == ["changed"]


def test_a_repeat_does_not_use_up_the_fetch_window():
    lesson = "[mcm-engine] Lessons matching this action (verify relevance):\n- RULE #7: x"
    calls = [use("t1"), ctx("t1", lesson), res("t1")]
    for n in range(2, 6):
        calls += [use(f"t{n}"), res(f"t{n}"), use(f"t{n}")]
    calls.append(use("t6", "mcp__mcm-engine__get_entry", entity_type="rule", entry_id=7))
    assert one(*calls, window=5)["fetched"] is True


def test_the_report_says_how_many_repeats_were_dropped(tmp_path):
    import json
    p = tmp_path / "s.jsonl"
    recs = [use("t1", "Edit"), ctx("t1", NAG), res("t1"), use("t1", "Edit"), use("t2", "Bash"), use("t2", "Bash")]
    p.write_text("\n".join(json.dumps(r) for r in recs) + "\n", encoding="utf-8")
    rep = ho.summarize(ho.label_paths([p]))
    assert rep["repeated_calls"] == 2
    assert "2 repeated tool_use records dropped" in ho.format_report(rep)
    assert ho.summarize([])["repeated_calls"] == 0


LESSON = "[mcm-engine] Lessons matching this action (verify relevance):\n- RULE #7: x"


def _fetch(tid="t2", **inp):
    return use(tid, "mcp__mcm-engine__get_entry", **inp)


def test_a_fetch_is_seen_under_the_tools_real_input_names():
    for inp in ({"entity_type": "rule", "entry_id": 7}, {"entry_type": "RULE", "entry_id": "7"},
                {"entity_type": "rule", "entity_id": 7}, {"kind": "rule", "entry_id": 7}, {"type": "rule", "id": 7}):
        assert one(use("t1"), ctx("t1", LESSON), res("t1"), _fetch(**inp), res("t2"))["fetched"] is True, inp
    assert one(use("t1"), ctx("t1", LESSON), res("t1"), _fetch(entity_type="rule", entry_id=8))["fetched"] is False
    assert one(use("t1"), ctx("t1", LESSON), res("t1"), _fetch(entity_type="negative", entry_id=7))["fetched"] is False


def test_a_fetch_that_errored_is_not_a_fetch():
    row = one(use("t1"), ctx("t1", LESSON), res("t1"), _fetch(entity_type="rule", entry_id=7),
              res("t2", "unknown entity", is_error=True))
    assert row["fetched"] is False


def test_a_late_second_copy_of_the_result_does_not_move_the_next_action():
    row = one(use("t1", "Edit"), ctx("t1", NAG), res("t1"), use("t2", "mcp__mcm-engine__search"), res("t2"),
              use("t3"), res("t3"), res("t1"), use("t4"), res("t4"))
    assert row["outcome"] == "complied"
