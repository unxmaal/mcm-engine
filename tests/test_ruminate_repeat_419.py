"""#419, the client half as the server sees it: a run is named before anything is written, the same answers
posted twice change nothing, and the report is a capability whose questions go the same way."""
from __future__ import annotations

import json

import pytest

from mcm_engine import ruminate, ruminate_judge as rj, ruminate_report as rr, ruminate_steps as steps

from .test_ruminate_404 import filler, rule
from .test_ruminate_report_404 import NOW, old_rule, twins
from .test_ruminate_server_419 import ME, call, ctx, fixture, held, says, tools  # noqa: F401

AS_OF = NOW.date().isoformat()


def answered(got, verdict=None) -> list:
    return [{**{k: q[k] for k in ("source", "target", "source_rev", "target_rev")},
             "verdict": verdict or {True: "yes", False: "no", None: "unclear"}[rj.verdict(says(q["user"]))]}
            for q in got["questions"]]


def test_the_questions_name_the_run_before_anything_is_written(ctx, tools):
    fixture(ctx.storage)
    before = held(ctx.storage)
    got = call(tools, "ruminate_questions", judge=ME)
    assert steps.RUN_ID.fullmatch(got["run_id"]) and held(ctx.storage) == before
    again = call(tools, "ruminate_questions", judge=ME, run_id=got["run_id"])
    assert again["run_id"] == got["run_id"]
    out = call(tools, "ruminate_answers", judge=ME, answers=answered(got), question_rev=got["question_rev"],
               run_id=got["run_id"])
    assert out["run_id"] == got["run_id"] and out["written"] >= 1
    assert {o.run_id for o in ctx.storage.list_relation_origins()} == {got["run_id"]}


@pytest.mark.parametrize("verdict", [None, "yes", "no", "unclear", "failed"])
def test_the_same_answers_posted_twice_change_nothing_the_second_time(ctx, tools, verdict):
    fixture(ctx.storage)
    got = call(tools, "ruminate_questions", judge=ME)
    post = dict(judge=ME, answers=answered(got, verdict), question_rev=got["question_rev"], run_id=got["run_id"])
    first = call(tools, "ruminate_answers", **post)
    assert "error" not in first
    once = held(ctx.storage)
    origins = [(o.run_id, o.origin) for o in ctx.storage.list_relation_origins()]
    second = call(tools, "ruminate_answers", **post)
    assert "error" not in second and second["written"] == 0 and second["run_id"] == first["run_id"]
    assert held(ctx.storage) == once
    assert [(o.run_id, o.origin) for o in ctx.storage.list_relation_origins()] == origins
    assert len(ctx.storage.list_verdicts()) == len(once["verdicts"])


def test_answers_whose_reply_was_lost_are_not_asked_again_and_their_run_can_be_undone(ctx, tools):
    fixture(ctx.storage)
    got = call(tools, "ruminate_questions", judge=ME, limit=2)
    lost = call(tools, "ruminate_answers", judge=ME, answers=answered(got), question_rev=got["question_rev"],
                run_id=got["run_id"])
    assert lost["recorded"] == 2
    later = call(tools, "ruminate_questions", judge=ME)
    asked = {(q["source"], q["target"]) for q in got["questions"]}
    assert later["run_id"] != got["run_id"] and not asked & {(q["source"], q["target"]) for q in later["questions"]}
    wrote = len([o for o in ctx.storage.list_relation_origins() if o.run_id == got["run_id"]])
    assert call(tools, "ruminate_undo", run_id=got["run_id"])["removed"] == wrote


def dupes(s) -> None:
    filler(s)
    twins(s)
    rule(s, "relay retries", "frob_relay.py retries the snark_buffer flush three times before it gives up", days=2)
    rule(s, "relay flush", "The snark_buffer flush in frob_relay.py is tried again up to three times", days=40)
    old_rule(s, "an old one nobody opened")


def same(user: str) -> str:
    return "YES" if "frob_relay" in json.loads(user)["A"] else "NO"


def report_loop(tools, *, limit=0, answer=same, batch=0, **kw) -> tuple:
    posted, rounds, got = [], 0, None
    while True:
        got = call(tools, "ruminate_report", judge=ME, limit=limit, as_of=AS_OF, answers=posted,
                   question_rev=got["question_rev"] if got else "", **kw)
        assert "error" not in got, got
        if not got["questions"]:
            return got, posted, rounds
        rounds += 1
        assert rounds < 20
        for q in got["questions"][:batch or None]:
            said = {True: "yes", False: "no", None: "unclear"}[rj.verdict(answer(q["user"]))]
            posted.append({"a": q["a"], "b": q["b"], "a_rev": q["a_rev"], "b_rev": q["b_rev"], "verdict": said})


EXTRA = {"version", "question_rev", "system", "questions", "more", "text"}


def test_the_report_with_no_model_is_the_commands_report(ctx, tools):
    dupes(ctx.storage)
    want = rr.report(ruminate.reads_of(ctx.storage), None, "none", now=NOW)
    got = call(tools, "ruminate_report", as_of=AS_OF)
    assert {k: v for k, v in got.items() if k not in EXTRA} == want
    assert got["text"] == rr.format_report(want) and got["questions"] == [] and want["dead"]["proposed"] >= 1


@pytest.mark.parametrize("limit", [0, 1])
def test_the_report_through_questions_and_answers_is_the_commands_report(ctx, tools, limit):
    dupes(ctx.storage)
    seen = []

    def ask(q: dict) -> str:
        seen.append(q)
        return same(json.dumps(q))
    want = rr.report(ruminate.reads_of(ctx.storage), ask, ME, now=NOW, limit=limit or None)
    got, posted, rounds = report_loop(tools, limit=limit)
    assert len(seen) == (limit or 2) == len(posted) and rounds == 1
    assert {k: v for k, v in got.items() if k not in EXTRA} == want
    assert got["text"] == rr.format_report(want) and len(want["duplicates"]["pairs"]) == 1
    assert got["system"] == rr.SAME and got["question_rev"] == rr.question_rev()


def test_report_questions_are_what_the_model_is_sent_and_come_in_bounded_batches(ctx, tools, monkeypatch):
    dupes(ctx.storage)
    seen = []
    rr.report(ruminate.reads_of(ctx.storage), lambda q: seen.append(q) or "NO", ME, now=NOW)
    monkeypatch.setattr(steps, "QUESTIONS_MAX", 1)
    first = call(tools, "ruminate_report", judge=ME, as_of=AS_OF)
    assert [json.loads(q["user"]) for q in first["questions"]] == seen[:1] and first["more"] is True
    got, posted, rounds = report_loop(tools)
    assert rounds == 2 and len(posted) == 2 and got["more"] is False
    monkeypatch.setattr(steps, "QUESTIONS_MAX", 50)
    monkeypatch.setattr(steps, "QUESTIONS_BYTES", 10)
    assert len(call(tools, "ruminate_report", judge=ME, as_of=AS_OF)["questions"]) == 1


def test_a_final_report_asks_nothing_more_and_counts_what_was_not_read(ctx, tools):
    dupes(ctx.storage)
    first = call(tools, "ruminate_report", judge=ME, as_of=AS_OF)
    q = first["questions"][0]
    one = [{"a": q["a"], "b": q["b"], "a_rev": q["a_rev"], "b_rev": q["b_rev"], "verdict": "failed"}]
    got = call(tools, "ruminate_report", judge=ME, as_of=AS_OF, answers=one, question_rev=first["question_rev"],
               final=True)
    assert got["questions"] == [] and got["duplicates"]["failed"] == 1 and got["duplicates"]["unread"] == 2
    assert got["duplicates"]["pairs"] == []


def test_a_report_answer_for_a_changed_entry_or_a_pair_never_asked_is_not_used(ctx, tools):
    dupes(ctx.storage)
    first = call(tools, "ruminate_report", judge=ME, as_of=AS_OF)
    stale = [{"a": q["a"], "b": q["b"], "a_rev": "0" * len(q["a_rev"]), "b_rev": q["b_rev"], "verdict": "yes"}
             for q in first["questions"]]
    stray = [{"a": "rule#998", "b": "rule#999", "a_rev": "x", "b_rev": "y", "verdict": "yes"}, {"a": 7}, "no"]
    got = call(tools, "ruminate_report", judge=ME, as_of=AS_OF, answers=stale + stray,
               question_rev=first["question_rev"], final=True)
    assert got["duplicates"]["pairs"] == [] and got["duplicates"]["asked"] == 0
    assert got["refused"] == len(stale) + len(stray)


@pytest.mark.parametrize("kw,code", [
    ({"judge": "whoever"}, "bad_judge"),
    ({"judge": ME, "answers": [{"a": "rule#1", "b": "rule#2", "a_rev": "x", "b_rev": "y", "verdict": "yes"}],
      "question_rev": "old"}, "question_changed"),
    ({"judge": "none", "answers": [{"a": "rule#1", "b": "rule#2", "a_rev": "x", "b_rev": "y", "verdict": "yes"}],
      "question_rev": "x"}, "bad_judge"),
    ({"judge": ME, "as_of": "yesterday"}, "bad_date"),
])
def test_a_report_call_the_server_cannot_act_on_is_refused_by_name(ctx, tools, kw, code):
    dupes(ctx.storage)
    assert call(tools, "ruminate_report", **kw)["error"] == code


def test_too_many_report_answers_are_refused_whole(ctx, tools, monkeypatch):
    dupes(ctx.storage)
    monkeypatch.setattr(steps, "REPORT_ANSWERS_MAX", 1)
    row = {"a": "rule#1", "b": "rule#2", "a_rev": "x", "b_rev": "y", "verdict": "yes"}
    assert call(tools, "ruminate_report", judge=ME, answers=[row, row], question_rev=rr.question_rev())["error"] == "too_many"


def test_a_report_writes_nothing(ctx, tools):
    dupes(ctx.storage)
    before = (held(ctx.storage), [(e.kind, e.id, e.hit_count) for e in ruminate.corpus(ruminate.reads_of(ctx.storage))])
    report_loop(tools)
    assert (held(ctx.storage), [(e.kind, e.id, e.hit_count) for e in ruminate.corpus(ruminate.reads_of(ctx.storage))]) == before


def test_a_second_report_call_does_not_work_out_the_same_signatures_again(ctx, tools, monkeypatch):
    from mcm_engine import dedup
    dupes(ctx.storage)
    made, real = [], dedup.minhash_signature
    monkeypatch.setattr(dedup, "minhash_signature", lambda text, *a, **k: made.append(text) or real(text, *a, **k))
    weighed, entropy = [], dedup.shannon_entropy
    monkeypatch.setattr(dedup, "shannon_entropy", lambda text: weighed.append(text) or entropy(text))
    monkeypatch.setattr(steps, "_SIGS", {})
    first = call(tools, "ruminate_report", judge=ME, as_of=AS_OF)
    assert len(made) >= 4 and weighed
    count, weighings = len(made), len(weighed)
    again = call(tools, "ruminate_report", judge=ME, as_of=AS_OF)
    assert len(made) == count and again == first and len(weighed) == weighings
    rule(ctx.storage, "relay flush again", "The snark_buffer flush in frob_relay.py is tried a fourth time", days=41)
    call(tools, "ruminate_report", judge=ME, as_of=AS_OF)
    assert len(made) == count + 1, "only the new entry's text was worked out"
    monkeypatch.setattr(steps, "SIGNATURES_MAX", 2)
    call(tools, "ruminate_report", judge=ME, as_of=AS_OF)
    assert len(steps._SIGS) <= 2
