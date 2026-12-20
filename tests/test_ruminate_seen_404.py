"""#404 step 6: a run remembers what the judge said no to, does new work first, and stops piling up related links."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from mcm_engine import ruminate, ruminate_judge as rj, ruminate_links as rl
from mcm_engine.replay_queries import open_context

from .test_entries_only_193 import BACKENDS, _new_store
from .test_ruminate_404 import err, filler, know, rule

REPO = Path(__file__).resolve().parents[1]
ME = "fake:test"


@pytest.fixture(params=BACKENDS)
def ctx(request, tmp_path):
    store = _new_store(request.param, tmp_path)
    c = open_context(store)
    c.store = store
    return c


def pair(s, n=0):
    old = err(s, f"w{n}_widget crashed", days=n + 1)
    later = rule(s, f"w{n}", f"w{n}_widget needs care", days=60)
    return old, later


def go(s, ask, *, identity=ME, run_id="run-a", **kw):
    """One writing run, as the command does it."""
    calls = []
    doc = rj.run(ruminate.reads_of(s), lambda q: calls.append(q) or ask(q), identity, skip=rl.settled(s),
                 remembered=rl.remembered(s, identity), **kw)
    return doc, rl.write(s, doc, run_id), len(calls)


def test_a_pair_the_judge_said_no_to_is_not_asked_again(ctx):
    s = ctx.storage
    pair(s, 1), pair(s, 2)
    doc, out, calls = go(s, lambda q: "NO")
    assert calls == 2 and out["recorded"] == 2 and doc["remembered"] == 0
    doc, out, calls = go(s, lambda q: "YES", run_id="run-b")
    assert calls == 0 and doc["remembered"] == 2 and doc["findings"] == [] and out["recorded"] == 0


def test_a_changed_entry_is_asked_about_again(ctx):
    s = ctx.storage
    old, later = pair(s)
    go(s, lambda q: "NO")
    s.update_entry("rule", later[1], body="w0_widget needs care, and a flush first")
    doc, out, calls = go(s, lambda q: "YES", run_id="run-b")
    assert calls == 1 and out["written"] == 1
    assert [v.verdict for v in s.list_verdicts(judge=rl.memory_of(ME))] == ["yes"]


def test_another_judge_asks_for_itself(ctx):
    s = ctx.storage
    pair(s)
    go(s, lambda q: "NO")
    _, _, calls = go(s, lambda q: "NO", identity="fake:other", run_id="run-b")
    assert calls == 1 and len(s.list_verdicts()) == 2


def test_a_changed_question_asks_again(ctx, monkeypatch):
    s = ctx.storage
    pair(s)
    go(s, lambda q: "NO")
    assert go(s, lambda q: "NO", run_id="run-b")[2] == 0
    monkeypatch.setattr(rj, "SYSTEM", rj.SYSTEM + " Count a workaround as a fix.")
    assert go(s, lambda q: "NO", run_id="run-c")[2] == 1
    assert len({v.judge for v in s.list_verdicts()}) == 2


def test_an_unclear_answer_or_a_failure_is_not_remembered(ctx):
    s = ctx.storage
    pair(s)
    _, out, _ = go(s, lambda q: "perhaps")
    assert out["recorded"] == 1 and [v.verdict for v in s.list_verdicts()] == ["unclear"]

    def down(q):
        raise rj.JudgeError("timed out")
    _, out, _ = go(s, down, run_id="run-b")
    assert out["recorded"] == 0
    assert go(s, lambda q: "NO", run_id="run-c")[2] == 1


def test_a_remembered_yes_is_asked_again_once_its_run_is_undone(ctx):
    s = ctx.storage
    pair(s)
    _, out, _ = go(s, lambda q: "YES")
    assert out["written"] == 1 and rl.undo(s, "run-a") == 1
    doc, out, calls = go(s, lambda q: "NO", run_id="run-b")
    assert calls == 1 and out["written"] == 0


def test_a_dry_run_remembers_nothing(ctx):
    s = ctx.storage
    pair(s)
    doc = rj.run(ruminate.reads_of(s), lambda q: "NO", ME)
    assert len(doc["verdicts"]) == 1 and s.list_verdicts() == []


def test_the_limit_counts_entries_with_new_work_so_a_rerun_moves_on(ctx):
    s = ctx.storage
    for n in range(3):
        pair(s, n)
    asked = []

    def ask(q):
        asked.append(q["PROBLEM"].split()[0])
        return "NO"
    doc, _, _ = go(s, ask, limit=1)
    assert doc["entries"] == 1
    go(s, ask, limit=1, run_id="run-b")
    go(s, ask, limit=1, run_id="run-c")
    assert sorted(asked) == ["w0_widget", "w1_widget", "w2_widget"]
    doc, _, calls = go(s, ask, limit=1, run_id="run-d")
    assert calls == 0 and doc["entries"] == 0


def test_an_entry_gets_only_so_many_related_links(ctx, monkeypatch):
    s = ctx.storage
    filler(s, 30)
    for i in range(6):
        know(s, f"quux_gateway.go zorblax_handshake notes {i}", f"part {i}")
    monkeypatch.setattr(rj, "RELATED_MAX", 2)

    def per_entry():
        n: dict = {}
        for x in s.iter_relations():
            for ref in ((x.source_type.value, x.source_id), (x.target_type.value, x.target_id)):
                n[ref] = n.get(ref, 0) + 1
        return n
    for run in ("run-a", "run-b", "run-c"):
        doc = rj.run(ruminate.reads_of(s), None, "none", skip=rl.settled(s))
        rl.write(s, doc, run)
    assert per_entry() and max(per_entry().values()) <= 2
    doc = rj.run(ruminate.reads_of(s), None, "none", skip=rl.settled(s))
    assert doc["findings"] == []


def test_a_store_that_cannot_remember_still_writes_links(ctx, monkeypatch):
    from mcm_engine.backends import Capability

    s = ctx.storage
    pair(s)
    monkeypatch.setattr(s, "capabilities", set(s.capabilities) - {Capability.RUMINATE_VERDICTS})
    assert rl.remembered(s, ME) == {}
    doc = rj.run(ruminate.reads_of(s), lambda q: "YES", ME)
    assert rl.write(s, doc, "run-a") == {"run_id": "run-a", "written": 1, "refused": 0, "recorded": 0}


def test_the_command_remembers_and_prints_counts_not_verdicts(ctx):
    s = ctx.storage
    filler(s, 20)
    know(s, "quux_gateway.go zorblax_handshake notes", "first")
    know(s, "quux_gateway.go zorblax_handshake more", "second")
    out = subprocess.run([sys.executable, "-m", "mcm_engine.cli", "ruminate", "run", "--judge", "none", "--write",
                          "--json", "--store", ctx.store], capture_output=True, text=True, cwd=REPO)
    assert out.returncode == 0, out.stderr
    doc = json.loads(out.stdout)
    assert "verdicts" not in doc and doc["recorded"] == 0 and doc["remembered"] == 0 and doc["written"] == 1


def test_a_problem_with_more_candidates_than_one_packet_is_read_to_the_end(ctx):
    s = ctx.storage
    err(s, "w0_widget crashed", days=1)
    for i in range(11):
        rule(s, f"note {i}", f"w0_widget needs care, part {i}", days=60 + i)
    assert rj.PACKET_CANDIDATES == 8
    asked = [go(s, lambda q: "NO", run_id=f"run-{n}")[2] for n in range(3)]
    assert asked == [8, 3, 0]
    assert len(s.list_verdicts(judge=rl.memory_of(ME))) == 11 and list(s.iter_relations()) == []
