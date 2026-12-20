"""#404: score a judge against labelled pairs, and keep the store's own words from tying."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from mcm_engine import ruminate, ruminate_judge as rj
from mcm_engine.backends import NegativeRow
from mcm_engine.replay_queries import open_context

from .test_entries_only_193 import BACKENDS, _new_store
from .test_ruminate_404 import P, err, filler, know, rule

REPO = Path(__file__).resolve().parents[1]


@pytest.fixture(params=BACKENDS)
def ctx(request, tmp_path):
    store = _new_store(request.param, tmp_path)
    c = open_context(store)
    c.store = store
    return c


def r(ref) -> str:
    return f"{ref[0]}#{ref[1]}"


def test_the_stores_own_field_and_tool_names_tie_nothing(ctx):
    s = ctx.storage
    filler(s)
    a = ("negative", s.insert_negative(NegativeRow(
        id=0, category="c", what_failed="what_failed and why_failed were left blank, see correct_approach",
        why_failed="called link_knowledge before sift_candidates", project=P)))
    b = know(s, "form notes", "fill what_failed, why_failed and correct_approach; link_knowledge after sift_candidates")
    lists = ruminate.shortlists(ruminate.corpus(ruminate.reads_of(s)))
    assert a not in lists and b not in lists
    assert {"what_failed", "why_failed", "correct_approach", "link_knowledge", "sift_candidates",
            "hit_count", "superseded_by"} <= ruminate.OWN_WORDS


def test_a_sample_is_pairs_from_open_problems_and_the_same_for_a_seed(ctx):
    s = ctx.storage
    filler(s, 20)
    problems = []
    for i in range(6):
        problems.append(err(s, f"w{i}_widget crashed in w{i}_loader.py", days=i))
        rule(s, f"r{i}", f"w{i}_loader.py must close w{i}_widget handles", days=30)
        know(s, f"w{i}_widget seen again", "x", days=31)
    answered = err(s, "w0_widget crashed twice", fix="restart", days=3)
    one = rj.sample(ruminate.reads_of(s), n=8, seed=7)
    assert one == rj.sample(ruminate.reads_of(s), n=8, seed=7) != rj.sample(ruminate.reads_of(s), n=8, seed=8)
    assert len(one) == 8 and all(p["label"] == "" for p in one)
    assert {p["target"] for p in one} <= {r(p) for p in problems} and r(answered) not in {p["target"] for p in one}
    assert len({(p["source"], p["target"]) for p in one}) == 8


def labelled(s):
    filler(s, 20)
    pairs = []
    for i in range(4):
        e = err(s, f"w{i}_widget crashed in w{i}_loader.py", days=i)
        fix = rule(s, f"r{i}", f"w{i}_loader.py must close w{i}_widget handles", days=30)
        other = know(s, f"w{i}_widget colour", "it is blue", days=31)
        pairs += [{"source": r(fix), "target": r(e), "label": "fixes"}, {"source": r(other), "target": r(e), "label": "none"}]
    return pairs


def test_a_judge_is_scored_on_the_pairs_it_tied_and_the_ties_it_missed(ctx):
    s = ctx.storage
    labels = labelled(s)
    perfect = rj.evaluate(ruminate.reads_of(s), lambda q: "YES" if "must close" in q["NOTE"] else "NO",
                          "fake:perfect", labels)
    assert perfect["pairs"] == 8 and perfect["labelled_ties"] == 4 and perfect["judged_ties"] == 4
    assert perfect["tie_precision"] == 1.0 and perfect["tie_recall"] == 1.0 and perfect["same_relation"] == 1.0
    assert perfect["fixes_said"] == 4 and perfect["fixes_precision"] == 1.0 and perfect["asked"] == 8
    greedy = rj.evaluate(ruminate.reads_of(s), lambda q: "YES", "fake:greedy", labels)
    assert greedy["judged_ties"] == 8 and greedy["tie_precision"] == 0.5 and greedy["tie_recall"] == 1.0
    assert greedy["fixes_precision"] == 0.5
    silent = rj.evaluate(ruminate.reads_of(s), lambda q: "NO", "fake:silent", labels)
    assert silent["judged_ties"] == 4 and silent["same_relation"] == 0.0 and silent["fixes_said"] == 0
    assert silent["fixes_precision"] is None and silent["judge"] == "fake:silent"


def test_a_failure_is_not_scored_as_a_no(ctx):
    s = ctx.storage
    labels = labelled(s)

    def failing(q):
        raise rj.JudgeError("down")
    doc = rj.evaluate(ruminate.reads_of(s), failing, "fake:down", labels)
    assert doc["failed"] == rj.MAX_FAILURES and doc["stopped"] == "judge_failed"
    assert doc["pairs"] == 0 and doc["tie_recall"] is None and doc["tie_precision"] is None


def test_an_unlabelled_or_unknown_pair_is_refused_by_name(ctx):
    s = ctx.storage
    labels = labelled(s)
    for bad, word in (({**labels[0], "label": ""}, "label"), ({**labels[0], "label": "supersedes"}, "label"),
                      ({**labels[0], "source": "rule#9999"}, "rule#9999")):
        with pytest.raises(rj.JudgeError, match=word):
            rj.evaluate(ruminate.reads_of(s), lambda q: "NO", "fake:t", [bad])


def test_with_no_model_a_labelled_pair_is_scored_on_its_marks(ctx):
    s = ctx.storage
    filler(s, 20)
    a = err(s, "quux_gateway.go zorblax_handshake frob_table.sql mismatch")
    b = rule(s, "gateway", "quux_gateway.go zorblax_handshake frob_table.sql must agree")
    ask, identity = rj.make_judge("none", {})
    doc = rj.evaluate(ruminate.reads_of(s), ask, identity, [{"source": r(b), "target": r(a), "label": "related"}])
    assert doc["judged_ties"] == 1 and doc["tie_precision"] == 1.0 and doc["same_relation"] == 1.0
    assert doc["asked"] == 0


def test_the_commands_write_a_sample_and_score_it(ctx, tmp_path):
    s = ctx.storage
    labels = labelled(s)
    out = tmp_path / "pairs.jsonl"
    base = [sys.executable, "-m", "mcm_engine.cli", "ruminate"]
    made = subprocess.run(base + ["sample", "--store", ctx.store, "--n", "4", "--seed", "3", "--out", str(out)],
                          capture_output=True, text=True, cwd=REPO)
    assert made.returncode == 0, made.stderr
    rows = [json.loads(line) for line in out.read_text(encoding="utf-8").splitlines()]
    assert len(rows) == 4 and set(rows[0]) == {"source", "target", "label"}
    unlabelled = subprocess.run(base + ["eval", "--store", ctx.store, "--labels", str(out), "--judge", "none"],
                                capture_output=True, text=True, cwd=REPO)
    assert unlabelled.returncode == 2 and "label" in unlabelled.stderr
    out.write_text("".join(json.dumps(p) + "\n" for p in labels), encoding="utf-8")
    scored = subprocess.run(base + ["eval", "--store", ctx.store, "--labels", str(out), "--judge", "none", "--json"],
                            capture_output=True, text=True, cwd=REPO)
    assert scored.returncode == 0, scored.stderr
    doc = json.loads(scored.stdout)
    assert doc["judge"] == "none" and doc["pairs"] == 8 and doc["labelled_ties"] == 4
    text = subprocess.run(base + ["eval", "--store", ctx.store, "--labels", str(out), "--judge", "none"],
                          capture_output=True, text=True, cwd=REPO)
    assert "8 pairs" in text.stdout and "widget" not in text.stdout
