"""#440: a rumination call does a slice of its slow work, says it is still working, and the same call sent again
goes on from there, so no call holds the server for the whole of it."""
from __future__ import annotations

import itertools
import json
import os
import subprocess
import sys

import pytest

from mcm_engine import dedup, ruminate, ruminate_judge as rj, ruminate_steps as steps
from mcm_engine.eval import ruminate_wait as rw
from mcm_engine.replay_queries import open_context

from .test_entries_only_193 import BACKENDS
from .test_mcp_adapter_439 import GO, _plain, _url, binary  # noqa: F401
from .test_ruminate_404 import know, rule
from .test_ruminate_client_419 import Judge, engine, hook, kept, started, store_at  # noqa: F401
from .test_ruminate_repeat_419 import AS_OF, dupes, same
from .test_ruminate_server_419 import ME, _open, call, client, ctx, fixture, held, says, tools, tools_of  # noqa: F401

STEPS = ("ruminate_questions", "ruminate_answers", "ruminate_marks", "ruminate_report")


def _forget() -> None:
    for kept_ in (steps._KEPT, steps._SIGS, steps._MARKS):
        kept_.clear()


@pytest.fixture(autouse=True)
def cold():
    _forget()
    yield
    _forget()


def many(s, n=6) -> None:
    """dupes, and n more pairs of rules that share a file name and an identifier."""
    dupes(s)
    for i in range(n):
        rule(s, f"gate {i} opens", f"zeta{i}_gate.py kappa{i}_latch opens the gate when the tide table {i} says so")
        rule(s, f"gate {i} shuts", f"zeta{i}_gate.py kappa{i}_latch shuts the gate at night whatever table {i} says")


@pytest.fixture
def one_piece(monkeypatch):
    """A clock on which every slice is spent as soon as one piece of work is done."""
    ticks = itertools.count()
    monkeypatch.setattr(steps, "SLICE_MS", 1)
    monkeypatch.setattr(steps, "_now", lambda: float(next(ticks)))


def carried(tools, name, **kw) -> tuple:  # noqa: F811
    """A call sent again for as long as the server says it is working: the last reply and the ones before it."""
    pieces = []
    for _ in range(3000):
        got = call(tools, name, **kw)
        assert "error" not in got, got
        if "working" not in got:
            return got, pieces
        pieces.append(got)
        if "run_id" in kw and not kw["run_id"]:
            kw["run_id"] = got["run_id"]
    raise AssertionError(f"{name} never finished")


def test_lists_built_in_pieces_are_the_lists_built_at_once(ctx):  # noqa: F811
    fixture(ctx.storage)
    entries = ruminate.corpus(ruminate.reads_of(ctx.storage))
    whole, work, seen = ruminate.shortlists(entries), ruminate.shortlisting(entries), []
    while True:
        try:
            seen.append(next(work))
        except StopIteration as end:
            built = end.value
            break
    assert built == whole and whole
    assert len(seen) >= len(entries), "a piece is no more than one entry's marks"
    assert all(isinstance(stage, str) and 0 <= done <= of for stage, done, of in seen)


def test_the_marks_of_a_text_are_worked_out_once(ctx, monkeypatch):  # noqa: F811
    fixture(ctx.storage)
    entries, memo = ruminate.corpus(ruminate.reads_of(ctx.storage)), {}
    first = ruminate.shortlists(entries, kept=memo)
    monkeypatch.setattr(ruminate, "signals", lambda text: pytest.fail("worked out again"))
    assert ruminate.shortlists(entries, kept=memo) == first == ruminate.shortlists(entries, kept=memo)


@pytest.mark.parametrize("judge", ["none", ME])
def test_a_cold_report_comes_in_pieces_and_ends_as_the_whole_report(ctx, tools, judge, monkeypatch):  # noqa: F811
    many(ctx.storage)
    whole = call(tools, "ruminate_report", judge=judge, as_of=AS_OF)
    assert "working" not in whole and whole["duplicates"]["candidates"] > 6, "with no slice the call does it all"
    _forget()
    ticks = itertools.count()
    monkeypatch.setattr(steps, "SLICE_MS", 1)
    monkeypatch.setattr(steps, "_now", lambda: float(next(ticks)))
    before = held(ctx.storage)
    got, pieces = carried(tools, "ruminate_report", judge=judge, as_of=AS_OF)
    assert got == whole
    assert len(pieces) > 3 and held(ctx.storage) == before
    for p in pieces:
        assert set(p["working"]) == {"stage", "done", "of"} and 0 <= p["working"]["done"] <= p["working"]["of"]
        assert p["questions"] == [] and p["more"] is True and "again" in p["text"]
        assert p["question_rev"] == whole["question_rev"]
    stages = [p["working"]["stage"] for p in pieces]
    assert "signatures" in stages and stages.index("signatures") > 0, "the lists come first, then the signatures"
    assert stages[stages.index("signatures"):] == ["signatures"] * stages.count("signatures")
    again, none = carried(tools, "ruminate_report", judge=judge, as_of=AS_OF)
    assert again == whole and none == [], "what was built is kept"


@pytest.fixture(params=BACKENDS)
def backend(request):
    return request.param


def test_a_cold_run_in_pieces_leaves_what_a_whole_run_leaves(backend, tmp_path, monkeypatch):
    one = _open(backend, tmp_path, "whole")
    fixture(one.storage)
    client(tools_of(one), answer=says)
    want = held(one.storage)
    assert want["links"]
    two = _open(backend, tmp_path, "pieces")
    fixture(two.storage)
    _forget()
    ticks = itertools.count()
    monkeypatch.setattr(steps, "SLICE_MS", 1)
    monkeypatch.setattr(steps, "_now", lambda: float(next(ticks)))
    t, empty = tools_of(two), held(two.storage)
    got, pieces = carried(t, "ruminate_questions", judge=ME, run_id="")
    assert pieces and got["questions"] and held(two.storage) == empty
    assert {p["run_id"] for p in pieces} == {got["run_id"]}, "the run is named once and the pieces keep its name"
    assert all(p["questions"] == [] and p["more"] is True for p in pieces)
    run_id = got["run_id"]
    while got["questions"]:
        answers = [{**{k: q[k] for k in ("source", "target", "source_rev", "target_rev")},
                    "verdict": {True: "yes", False: "no", None: "unclear"}[rj.verdict(says(q["user"]))]}
                   for q in got["questions"]]
        steps._KEPT.clear()
        out, pieces = carried(t, "ruminate_answers", judge=ME, answers=answers, question_rev=got["question_rev"],
                              run_id=run_id)
        assert pieces and all(p["written"] == 0 and p["recorded"] == 0 for p in pieces)
        got, _ = carried(t, "ruminate_questions", judge=ME, run_id=run_id)
    steps._KEPT.clear()
    out, pieces = carried(t, "ruminate_marks", judge=ME, run_id=run_id)
    assert pieces and all(p["written"] == 0 for p in pieces) and out["run_id"] == run_id
    assert held(two.storage) == want


def test_answers_are_not_written_while_the_call_is_still_working(ctx, tools, one_piece):  # noqa: F811
    fixture(ctx.storage)
    got, _ = carried(tools, "ruminate_questions", judge=ME, run_id="")
    answers = [{**{k: q[k] for k in ("source", "target", "source_rev", "target_rev")}, "verdict": "yes"}
               for q in got["questions"]]
    know(ctx.storage, "a late note about nothing much", "it came in between")
    before = held(ctx.storage)
    post = dict(judge=ME, answers=answers, question_rev=got["question_rev"], run_id=got["run_id"])
    first = call(tools, "ruminate_answers", **post)
    assert first["working"] and first["written"] == 0 and held(ctx.storage) == before
    out, _ = carried(tools, "ruminate_answers", **post)
    assert out["written"] == len(answers) and len(held(ctx.storage)["links"]) == len(answers)


def test_a_store_that_changes_before_every_call_does_not_starve_the_lists(ctx, tools, one_piece):  # noqa: F811
    fixture(ctx.storage)
    carried(tools, "ruminate_questions", judge=ME, run_id="")
    for n in range(steps.RESTARTS + 3):
        know(ctx.storage, f"churn note {n} zim", f"written while the lists were being built {n}")
        got = call(tools, "ruminate_questions", judge=ME)
        if "working" not in got:
            break
    else:
        raise AssertionError("the lists were started over for ever")
    assert got["questions"] and n >= steps.RESTARTS - 1, "it was started over a few times before it was built at once"


def test_a_slice_does_as_many_pieces_as_its_time_allows_and_no_more(ctx, tools, monkeypatch):  # noqa: F811
    many(ctx.storage)
    clock, made = [0.0], []
    real = dedup.minhash_signature

    def slow(text, *a, **k):
        clock[0] += 0.020
        made.append(text)
        return real(text, *a, **k)
    monkeypatch.setattr(dedup, "minhash_signature", slow)
    monkeypatch.setattr(steps, "SLICE_MS", 50)
    monkeypatch.setattr(steps, "_now", lambda: clock[0])
    per_call = []
    for _ in range(200):
        n = len(made)
        got = call(tools, "ruminate_report", as_of=AS_OF)
        per_call.append(len(made) - n)
        if "working" not in got:
            break
    assert len(made) > 6, "the fixture has enough texts to need more than one slice"
    assert max(per_call) == 3 and per_call[:-1] == [3] * (len(per_call) - 1), per_call
    assert got["duplicates"]["candidates"] > 6


def test_with_no_slice_set_every_call_is_whole(ctx, tools, monkeypatch):  # noqa: F811
    fixture(ctx.storage)
    monkeypatch.setattr(steps, "SLICE_MS", 0)
    monkeypatch.setattr(steps, "_now", lambda: pytest.fail("no clock is read"))
    assert "working" not in call(tools, "ruminate_questions", judge=ME)
    assert "working" not in call(tools, "ruminate_report")


def test_each_tool_says_what_working_means(tools):  # noqa: F811
    for name in STEPS:
        doc = getattr(tools[name], "__wrapped__", tools[name]).__doc__
        assert '"working"' in doc and "again" in doc, name


def test_the_default_slice_is_on():
    ran = subprocess.run([sys.executable, "-c", "from mcm_engine import ruminate_steps as s; print(s.SLICE_MS)"],
                         capture_output=True, text=True,
                         env={k: v for k, v in os.environ.items() if k != "MCM_RUMINATE_SLICE_MS"})
    assert ran.returncode == 0 and int(ran.stdout) == 100


def test_the_measuring_command_carries_a_sliced_server_to_the_end(tmp_path):
    (tmp_path / "srv").mkdir()
    store = tmp_path / "srv" / "t.db"
    s = open_context(str(store)).storage
    fixture(s)
    dupes(s)
    before = kept(store)
    with _plain(tmp_path / "srv", env={"MCM_RUMINATE_SLICE_MS": "1"}) as up:
        doc = rw.measure(_url(up), batches=(2,), repeat=1, query="widget")
    assert doc["cold"]["pieces"] > 1 and doc["cold"]["held_ms"]["max"] < doc["cold"]["total_ms"]
    assert [r["size"] for r in doc["rows"] if r["call"] == "ruminate_questions"] == [2]
    assert kept(store) == before


@pytest.mark.skipif(GO is None, reason="no Go toolchain; the client is not exercised")
def test_the_client_carries_a_sliced_server_to_the_end(binary, tmp_path, started):  # noqa: F811
    judge = started(Judge())
    direct = store_at(tmp_path / "direct" / "t.db")
    assert engine("ruminate", "run", "--judge", "local", "--write", "--store", direct, env=judge.env).returncode == 0
    store_at(tmp_path / "srv" / "t.db")
    up = started(_plain(tmp_path / "srv", env={"MCM_RUMINATE_SLICE_MS": "1"}))
    up.wait()
    ran = hook(binary, tmp_path / "home", _url(up), "run", "--json", "--batch", "2", judge=judge)
    assert ran.returncode == 0, ran.stderr
    assert kept(tmp_path / "srv" / "t.db") == kept(direct)
    assert len({json.loads(ran.stdout)["run_id"]} | {x.strip(",") for x in ran.stderr.split() if x.startswith("rum-")}) == 1

    twins = store_at(tmp_path / "direct2" / "t.db", dupes)
    store_at(tmp_path / "srv2" / "t.db", dupes)
    up2 = started(_plain(tmp_path / "srv2", env={"MCM_RUMINATE_SLICE_MS": "1"}))
    up2.wait()
    for flags in (("--judge", "none"), ("--judge", "local")):
        asks = started(Judge(answer=same))
        cli = engine("ruminate", "report", "--store", twins, *flags, "--as-of", AS_OF, env=asks.env)
        got = hook(binary, tmp_path / "home", _url(up2), "report", *flags, "--as-of", AS_OF, judge=asks)
        assert got.returncode == 0, got.stderr
        assert got.stdout == cli.stdout and "Rumination report" in got.stdout
    plain = hook(binary, tmp_path / "home", _url(up2), "report", "--as-of", AS_OF, "--json")
    assert "working" not in json.loads(plain.stdout)
