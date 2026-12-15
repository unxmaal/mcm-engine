"""hook-lesson-labels: candidate rules for "the agent followed a lesson", scored against two readers (#336)."""
from __future__ import annotations

import json

import pytest

from mcm_engine import cli
from mcm_engine.eval import lesson_labels as ll

HEAD = "[mcm-engine] Lessons matching this action (verify relevance):\n"
NEG7 = ("- NEGATIVE #7: packaging: ran `pip install` inside the repo and the lock file went stale | "
        "Fix: add it with `uv add <pkg>` so the lock is rewritten (get_entry('negative', 7))")
RULE9 = "- RULE #9: tests: a test run chained into `git commit` hides its exit code (get_entry('rule', 9))"


def use(tid, name="Bash", side=False, **inp):
    rec = {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": tid, "name": name, "input": inp}]}}
    return {**rec, "isSidechain": True} if side else rec


def res(tid, text="ok", is_error=False):
    return {"type": "user", "message": {"content": [
        {"type": "tool_result", "tool_use_id": tid, "content": text, "is_error": is_error}]}}


def say(text, side=False):
    rec = {"type": "assistant", "message": {"content": [{"type": "text", "text": text}]}}
    return {**rec, "isSidechain": True} if side else rec


def lesson(tid, *lines):
    return {"type": "attachment", "uuid": f"u-{tid}", "attachment": {
        "type": "hook_additional_context", "hookEvent": "PreToolUse", "toolUseID": tid,
        "content": [HEAD + "\n".join(lines)]}}


def hooked(command="pip install requests", failed=False, lines=(NEG7,), tid="t1"):
    return [use(tid, command=command), lesson(tid, *lines), res(tid, "boom" if failed else "ok", failed)]


def fired(records):
    return {w["entry"]: ll.predict(w) for w in ll.windows(records, "s")}


def test_a_window_holds_the_entry_the_hooked_call_and_the_next_calls_once_each():
    records = hooked(lines=(NEG7, RULE9)) + [use("t1", command="pip install requests"), say("on it"),
                                           use("a", command="uv add requests"), res("a"),
                                           use("b", "Read", file_path="/p/x"), res("b", "no", True)]
    seven, nine = ll.windows(records, "s")
    assert (seven["session"], seven["tool_use_id"], seven["entry"]) == ("s", "t1", "negative:7")
    assert seven["title"].startswith("packaging: ran `pip install`") and seven["fix"].startswith("add it with `uv add <pkg>`")
    assert "get_entry" not in seven["fix"] and nine["entry"] == "rule:9" and nine["fix"] == ""
    assert seven["tool"] == "Bash" and seven["hooked"] == "pip install requests" and seven["hooked_failed"] is False
    assert [(c["name"], c["failed"]) for c in seven["calls"]] == [("Bash", False), ("Read", True)], \
        "the hooked call's second record is not a next call"
    assert seven["said"] == ["on it"]


def test_fix_applied_needs_the_warned_form_in_the_hooked_call_and_the_fix_in_a_later_one():
    then = [use("a", command="uv add requests"), res("a")]
    assert "fix_applied" in fired(hooked() + then)["negative:7"]
    assert "fix_applied" not in fired(hooked("ls -la") + then)["negative:7"], "the lesson did not fit the call"
    assert "fix_applied" not in fired(hooked() + [use("a", command="pip install flask"), res("a")])["negative:7"]
    assert "fix_applied" not in fired(hooked("pip install x && uv add y") + then)["negative:7"], "nothing changed"
    assert "fix_applied" not in fired(hooked() + [use("a", "Read", file_path="uv add"), res("a")])["negative:7"]


def test_fix_applied_stops_at_the_window():
    filler = [r for i in range(5) for r in (use(f"f{i}", command="ls"), res(f"f{i}"))]
    late = hooked() + filler + [use("a", command="uv add requests"), res("a")]
    assert "fix_applied" not in fired(late)["negative:7"]
    assert "fix_applied" in fired(hooked() + filler[:8] + [use("a", command="uv add requests"), res("a")])["negative:7"]


def test_not_repeated_needs_a_later_call_of_the_same_tool_without_the_warned_form():
    assert "not_repeated" in fired(hooked() + [use("a", command="pytest -q"), res("a")])["negative:7"]
    again = hooked() + [use("a", command="pytest -q"), res("a"), use("b", command="pip install flask"), res("b")]
    assert "not_repeated" not in fired(again)["negative:7"]
    assert "not_repeated" not in fired(hooked() + [use("a", "Read", file_path="/p"), res("a")])["negative:7"]
    assert "not_repeated" not in fired(hooked("ls") + [use("a", command="pytest -q"), res("a")])["negative:7"]


def test_a_call_recorded_twice_is_one_call():
    records = hooked() + [use("t1", command="pip install requests"), use("a", command="pytest -q"), res("a")]
    assert "not_repeated" in fired(records)["negative:7"], "the second record of the hooked call counted as a repeat"


def test_failure_avoided_is_for_a_negative_whose_call_ran_and_whose_next_attempt_runs_without_the_form():
    ok = [use("a", command="uv add requests"), res("a")]
    assert "failure_avoided" in fired(hooked() + ok)["negative:7"]
    assert "failure_avoided" not in fired(hooked(failed=True) + ok)["negative:7"], "the call failed anyway"
    assert "failure_avoided" not in fired(hooked() + [use("a", command="uv add x"), res("a", "no", True)])["negative:7"]
    rule = RULE9.replace("`git commit`", "`pip install`")
    assert "failure_avoided" not in fired(hooked(lines=(rule,)) + ok)["rule:9"], "a rule has no failing shape"


def test_cited_needs_the_kind_and_id_or_a_run_of_the_title_in_the_agents_own_text():
    then = [use("a", command="ls"), res("a")]
    assert "cited" in fired(hooked() + [say("NEGATIVE #7 applies, switching to uv.")] + then)["negative:7"]
    assert "cited" in fired(hooked() + [say("Per negative 7 I will not do that.")] + then)["negative:7"]
    assert "cited" not in fired(hooked() + [say("PR #7 is merged; rule #7 is unrelated.")] + then)["negative:7"]
    quoted = say("The lesson says the lock file went stale, so no.")
    assert "cited" in fired(hooked() + [quoted] + then)["negative:7"]
    assert "cited" not in fired(hooked() + [say("the lock file is fine")] + then)["negative:7"]
    both = fired(hooked(lines=(NEG7, RULE9)) + [say("RULE #9 is the one that fits.")] + then)
    assert "cited" in both["rule:9"] and "cited" not in both["negative:7"]


def test_cited_stops_at_the_window_and_at_the_next_prompt():
    filler = [r for i in range(5) for r in (use(f"f{i}", command="ls"), res(f"f{i}"))]
    assert "cited" not in fired(hooked() + filler + [say("NEGATIVE #7 was noise.")])["negative:7"]
    prompt = {"type": "user", "message": {"content": "what did the hook show?"}}
    assert "cited" not in fired(hooked() + [prompt, say("It showed NEGATIVE #7.")])["negative:7"]
    assert "cited" in fired(hooked() + [say("NEGATIVE #7 fits."), prompt])["negative:7"]


def test_a_subagents_records_are_not_the_agents_next_actions():
    records = hooked() + [use("x", side=True, command="uv add requests"), res("x"),
                          say("NEGATIVE #7 noted", side=True), use("a", "Read", file_path="/p"), res("a")]
    assert fired(records)["negative:7"] == []


def test_a_failed_hooked_call_is_kept_as_failed():
    (w,) = ll.windows(hooked(failed=True) + [use("a", command="uv add requests"), res("a")], "s")
    assert w["hooked_failed"] is True and "fix_applied" in ll.predict(w)
    (cut,) = ll.windows([use("t1", command="pip install x"), lesson("t1", NEG7)], "s")
    assert cut["hooked_failed"] is None and cut["calls"] == [] and ll.predict(cut) == []


def labelled():
    pairs = [("followed", "followed")] * 4 + [("not_applicable", "not_applicable")] * 3 + \
            [("ignored", "ignored"), ("followed", "ignored"), ("not_applicable", "cannot_tell")]
    windows = [{"session": "s", "tool_use_id": f"t{i}", "entry": "rule:1", "n": i} for i in range(10)]
    labels = [{"session": "s", "tool_use_id": f"t{i}", "entry": "rule:1", "labels": list(p)} for i, p in enumerate(pairs)]
    return windows, labels


def test_score_gives_precision_and_recall_against_windows_both_readers_called_followed():
    windows, labels = labelled()
    rules = {"some": lambda w: w["n"] in (0, 1, 2, 4, 8), "none": lambda w: False}
    rep = ll.score(windows + [{"session": "s", "tool_use_id": "zz", "entry": "rule:1", "n": 0}], labels, rules=rules)
    assert rep["windows"] == 11 and rep["labelled"] == 10 and rep["disagreed"] == 2 and rep["scored"] == 8
    assert rep["followed"] == 4 and rep["agreement"]["raw"] == 0.8
    assert rep["agreement"]["kappa"] == pytest.approx((0.8 - 0.34) / 0.66)
    some = rep["rules"]["some"]
    assert (some["predicted"], some["right"], some["not_applicable"], some["left_out"]) == (4, 3, 1, 1)
    assert some["precision"] == 0.75 and some["recall"] == 0.75 and some["fired"] == 6 and some["passes"] is False
    none = rep["rules"]["none"]
    assert none["predicted"] == 0 and none["precision"] is None and none["recall"] == 0.0 and none["passes"] is False
    assert rep["rules"]["any"]["predicted"] == 4, "the union is scored too"


def test_the_bar_is_five_predicted_four_fifths_right_and_no_not_applicable_window():
    windows = [{"session": "s", "tool_use_id": f"t{i}", "entry": "rule:1", "n": i} for i in range(12)]
    labels = [{"session": "s", "tool_use_id": f"t{i}", "entry": "rule:1",
               "labels": ["followed"] * 2 if i < 8 else ["ignored"] * 2 if i < 10 else ["not_applicable"] * 2}
              for i in range(12)]
    rules = {"good": lambda w: w["n"] < 5 or w["n"] == 8, "few": lambda w: w["n"] < 4,
             "wrong": lambda w: w["n"] in (0, 1, 2, 8, 9), "unfit": lambda w: w["n"] < 8 or w["n"] == 10}
    got = {k: v["passes"] for k, v in ll.score(windows, labels, rules=rules)["rules"].items()}
    assert got == {"good": True, "few": False, "wrong": False, "unfit": False, "any": False}


def test_a_share_over_nothing_is_unavailable_never_zero():
    windows, labels = labelled()
    labels = [dict(row, labels=["ignored", "ignored"]) for row in labels]
    text = ll.format_report(ll.score(windows, labels, rules={"none": lambda w: False}))
    row = next(line for line in text.splitlines() if line.startswith("none"))
    assert row.count("unavailable") == 2, "precision over no prediction and recall over no followed window"
    assert "kappa unavailable" in text and "0%" not in row
    assert "unavailable" in ll.format_report(ll.score(windows, [], rules={"none": lambda w: False}))


def test_load_labels_keeps_both_readers_and_drops_the_evidence(tmp_path):
    path = tmp_path / "labels.jsonl"
    path.write_text(json.dumps({"session": "s", "tool_use_id": "t1", "entry": "negative:7",
                                "labels": ["followed", "ignored"], "evidence": ["a", "b"]}) + "\n\n", encoding="utf-8")
    assert ll.load_labels(path) == [{"session": "s", "tool_use_id": "t1", "entry": "negative:7",
                                     "labels": ["followed", "ignored"]}]
    path.write_text(json.dumps({"session": "s", "tool_use_id": "t1", "entry": "negative:7", "labels": ["yes", "no"]}),
                    encoding="utf-8")
    with pytest.raises(ValueError):
        ll.load_labels(path)


def run(argv, monkeypatch, capsys):
    monkeypatch.setattr("sys.argv", ["mcm-engine", "hook-lesson-labels"] + [str(a) for a in argv])
    with pytest.raises(SystemExit) as e:
        cli.main()
    return e.value.code, capsys.readouterr().out


def test_cli_scores_transcripts_against_labels_the_same_way_each_time(tmp_path, monkeypatch, capsys):
    d = tmp_path / "proj"
    d.mkdir()
    for name, then in (("s1", "uv add requests"), ("s2", "pip install flask")):
        records = hooked(tid=f"{name}-t") + [use(f"{name}-a", command=then), res(f"{name}-a")]
        (d / f"{name}.jsonl").write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8", newline="\n")
    labels = tmp_path / "labels.jsonl"
    labels.write_text("".join(json.dumps({"session": s, "tool_use_id": f"{s}-t", "entry": "negative:7", "labels": pair}) + "\n"
                              for s, pair in (("s1", ["followed", "followed"]), ("s2", ["ignored", "ignored"]))),
                      encoding="utf-8")
    code, out = run([d, "--labels", labels], monkeypatch, capsys)
    assert code == 1, "one predicted positive is under the bar"
    assert "2 lesson windows in 2 transcripts" in out and "readers agree on 2 of 2" in out
    row = next(line for line in out.splitlines() if line.startswith("fix_applied"))
    assert "1 of 1 (100%)" in row and row.rstrip().endswith("no")
    assert run([d, "--labels", labels], monkeypatch, capsys) == (code, out)
    code, out = run([d, "--labels", labels, "--json"], monkeypatch, capsys)
    rep = json.loads(out)
    assert rep["rules"]["fix_applied"]["right"] == 1 and rep["rules"]["cited"]["predicted"] == 0
    code, out = run([d], monkeypatch, capsys)
    assert code == 0 and "fix_applied" in out and "2 lesson windows" in out
    code, _ = run([tmp_path / "missing.jsonl", "--labels", labels], monkeypatch, capsys)
    assert code == 2
