"""#418 (part of #404): a report that proposes duplicates and dead weight, and writes nothing."""
from __future__ import annotations

import json
import subprocess
import sys
from datetime import timedelta
from pathlib import Path

import pytest

from mcm_engine import ruminate, ruminate_judge as rj, ruminate_report as rr
from mcm_engine.backends import Capability, EntityType, RuleRow
from mcm_engine.replay_queries import open_context

from .test_entries_only_193 import BACKENDS, _new_store
from .test_ruminate_404 import T0, err, filler, know, link, rule

REPO = Path(__file__).resolve().parents[1]
NOW = T0 + timedelta(days=400)


@pytest.fixture(params=BACKENDS)
def ctx(request, tmp_path):
    store = _new_store(request.param, tmp_path)
    c = open_context(store)
    c.store = store
    return c


def r(ref) -> str:
    return f"{ref[0]}#{ref[1]}"


class Judge:
    def __init__(self, reply="YES", fail=False):
        self.reply, self.fail, self.seen = reply, fail, []

    def __call__(self, q: dict) -> str:
        self.seen.append(q)
        if self.fail:
            raise rj.JudgeError("down")
        return self.reply


def report(s, judge=None, **kw):
    kw.setdefault("now", NOW)
    return rr.report(ruminate.reads_of(s), judge, "test" if judge else "none", **kw)


def twins(s) -> tuple:
    a = rule(s, "pool sockets", "Reuse sockets: conftest_pool.py opened one per worker until ports ran out", days=1)
    b = rule(s, "ephemeral ports", "Workers must share the socket that conftest_pool.py hands out", days=50)
    return a, b


def pairs(doc) -> list:
    return [(p["a"], p["b"]) for p in doc["duplicates"]["pairs"]]


def test_a_paraphrased_duplicate_is_proposed_once_and_names_the_newer(ctx):
    s = ctx.storage
    filler(s)
    a, b = twins(s)
    judge = Judge("YES")
    doc = report(s, judge)
    assert pairs(doc) == [(r(a), r(b))]
    found = doc["duplicates"]["pairs"][0]
    assert found["newer"] == r(b) and found["kind"] == "rule" and "judge" in found["reason"]
    assert len(judge.seen) == 1 and set(judge.seen[0]) == {"A", "B"} and doc["duplicates"]["asked"] == 1


def test_common_words_and_no_shared_subject_propose_nothing_whatever_the_judge_says(ctx):
    s = ctx.storage
    filler(s)
    judge = Judge("YES")
    doc = report(s, judge)
    assert pairs(doc) == [] and judge.seen == [] and doc["duplicates"]["candidates"] == 0


def test_a_judges_no_and_an_unclear_answer_propose_nothing(ctx):
    s = ctx.storage
    filler(s)
    twins(s)
    assert pairs(report(s, Judge("NO"))) == []
    doc = report(s, Judge("perhaps"))
    assert pairs(doc) == [] and doc["duplicates"]["unclear"] == 1


def test_entries_of_different_kinds_are_never_asked_about(ctx):
    s = ctx.storage
    filler(s)
    err(s, "connection reset in conftest_pool.py during the parallel run")
    rule(s, "pool sockets", "Reuse sockets: conftest_pool.py opened one per worker")
    judge = Judge("YES")
    assert pairs(report(s, judge)) == [] and judge.seen == []


def test_a_same_kind_candidate_below_stronger_ones_of_another_kind_is_still_read(ctx):
    s = ctx.storage
    filler(s)
    a = rule(s, "first", "zeta_pool.py feeds zeta_widget through zeta_loader.py", days=1)
    b = rule(s, "second", "keep zeta_pool.py small", days=2)
    for i in range(rj.PACKET_CANDIDATES + 1):
        err(s, f"crash {i} in zeta_pool.py when zeta_widget is read by zeta_loader.py")
    assert (r(a), r(b)) in pairs(report(s, Judge("YES")))


def test_with_no_judge_only_what_dedup_calls_a_near_duplicate_is_proposed(ctx):
    s = ctx.storage
    filler(s)
    twins(s)
    text = "Never run the migrate_store.py step twice: the second pass drops the rows the first pass moved over"
    a = rule(s, "migrate once", text, days=2)
    b = rule(s, "migrate once", text, days=3)
    doc = report(s)
    assert pairs(doc) == [(r(a), r(b))]
    assert doc["duplicates"]["pairs"][0]["reason"].startswith("dedup") and doc["duplicates"]["asked"] == 0


@pytest.mark.gauntlet("a-fact-about-the-harness-recorded-as-a-verdict-on-the-subject",
                      site="src/mcm_engine/ruminate_report.py:_Same.said")
def test_a_judge_that_cannot_be_reached_is_counted_as_failed_and_stops_the_run(ctx):
    s = ctx.storage
    filler(s)
    for i in range(rj.MAX_FAILURES + 3):
        rule(s, f"a{i}", f"w{i}_loader.py must close w{i}_widget handles", days=1)
        rule(s, f"b{i}", f"close every w{i}_widget handle in w{i}_loader.py", days=2)
    judge = Judge(fail=True)
    dup = report(s, judge)["duplicates"]
    assert dup["pairs"] == [] and dup["failed"] == rj.MAX_FAILURES == len(judge.seen)
    assert dup["stopped"] == "judge_failed" and dup["unread"] == dup["candidates"]


def test_limit_bounds_the_questions_and_says_what_was_left_unread(ctx):
    s = ctx.storage
    filler(s)
    for i in range(5):
        rule(s, f"a{i}", f"w{i}_loader.py must close w{i}_widget handles", days=1)
        rule(s, f"b{i}", f"close every w{i}_widget handle in w{i}_loader.py", days=2)
    judge = Judge("YES")
    dup = report(s, judge, limit=2)["duplicates"]
    assert len(judge.seen) == 2 == len(dup["pairs"]) and dup["candidates"] == 5 and dup["unread"] == 3


def test_the_question_has_its_own_revision_that_follows_its_wording(monkeypatch):
    before = rr.question_rev()
    assert before != rj.question_rev()
    monkeypatch.setattr(rr, "SAME", rr.SAME + " Be strict.")
    assert rr.question_rev() != before


def old_rule(s, title, **kw) -> tuple:
    return ("rule", s.insert_rule(RuleRow(id=0, title=title, keywords="k", content=f"{title} body", created_at=T0, **kw)))


def test_dead_weight_is_old_never_used_and_tied_to_nothing(ctx):
    s = ctx.storage
    dead = old_rule(s, "forgotten")
    long_ago = old_rule(s, "hit long ago", hit_count=2, last_hit_at=T0 + timedelta(days=5))
    recent = ("rule", s.insert_rule(RuleRow(id=0, title="new", keywords="k", content="c", created_at=NOW - timedelta(days=3))))
    hit = old_rule(s, "hit lately", hit_count=1, last_hit_at=NOW - timedelta(days=2))
    kept = old_rule(s, "reinforced", reinforcement_count=1)
    pinned = old_rule(s, "pinned", pinned=True)
    src, dst = old_rule(s, "points"), old_rule(s, "pointed at")
    link(s, src, dst, "related")
    fetched = old_rule(s, "opened in a session")
    doc = report(s, fetched={fetched})
    got = {e["ref"] for e in doc["dead"]["entries"]}
    assert got == {r(dead), r(long_ago)}
    assert not got & {r(x) for x in (recent, hit, kept, pinned, src, dst, fetched)}
    assert doc["dead"]["proposed"] == 2 and doc["dead"]["fetched"] == 1
    one = next(e for e in doc["dead"]["entries"] if e["ref"] == r(long_ago))
    assert one["age_days"] == 400 and one["hit_count"] == 2 and one["last_hit_days"] == 395
    assert report(s)["dead"]["fetched"] is None and report(s)["dead"]["proposed"] == 3
    assert doc["dead"]["older"] == 8
    both = report(s, fetched={fetched, src, hit})["dead"]
    assert both["fetched"] == 1 and both["fetched_of_kept"] == 2 and report(s)["dead"]["fetched_of_kept"] is None
    assert doc["dead"]["kept"] == {"relation": 2, "pinned": 1, "reinforced": 1, "hit": 1, "fetched": 1}


def test_days_moves_the_line_for_dead_weight(ctx):
    s = ctx.storage
    old_rule(s, "forgotten")
    assert report(s, days=500)["dead"]["proposed"] == 0 and report(s, days=30)["dead"]["proposed"] == 1


def _state(c) -> tuple:
    s = c.storage
    verdicts = len(s.list_verdicts()) if Capability.RUMINATE_VERDICTS in s.capabilities else 0
    origins = len(s.list_relation_origins()) if Capability.RELATION_ORIGIN in s.capabilities else 0
    entries = [(e.kind, e.id, e.hit_count, e.status, e.superseded_by) for e in ruminate.corpus(ruminate.reads_of(s))]
    return len(list(s.iter_relations())), verdicts, origins, sorted(entries)


def test_a_report_writes_nothing(ctx):
    s = ctx.storage
    filler(s)
    twins(s)
    old_rule(s, "forgotten")
    before = _state(ctx)
    doc = report(s, Judge("YES"))
    assert doc["duplicates"]["pairs"] and doc["dead"]["proposed"]
    assert _state(ctx) == before


def test_labelled_pairs_score_the_duplicate_call(ctx):
    s = ctx.storage
    filler(s)
    a, b = twins(s)
    c = rule(s, "widget handles", "w1_loader.py must close w1_widget handles", days=1)
    d = rule(s, "widget leak", "w1_loader.py is where w1_widget handles are opened", days=2)
    labels = [{"source": r(a), "target": r(b), "label": "duplicate"},
              {"source": r(c), "target": r(d), "label": "distinct"}]
    doc = rr.evaluate(ruminate.reads_of(s), Judge("YES"), "test", labels)
    assert (doc["pairs"], doc["labelled_duplicates"], doc["proposed"]) == (2, 1, 2)
    assert doc["precision"] == 0.5 and doc["recall"] == 1.0 and doc["asked"] == 2
    none = rr.evaluate(ruminate.reads_of(s), None, "none", labels)
    assert none["proposed"] == 0 and none["precision"] is None and none["recall"] == 0.0
    with pytest.raises(rj.JudgeError):
        rr.evaluate(ruminate.reads_of(s), None, "none", [{"source": r(a), "target": r(b), "label": "fixes"}])
    with pytest.raises(rj.JudgeError):
        rr.evaluate(ruminate.reads_of(s), None, "none", [{"source": r(a), "target": "rule#99999", "label": "distinct"}])


def test_a_sample_of_duplicate_candidates_is_same_kind_pairs_and_the_same_for_a_seed(ctx):
    s = ctx.storage
    filler(s, 20)
    for i in range(8):
        rule(s, f"a{i}", f"w{i}_loader.py must close w{i}_widget handles", days=1)
        rule(s, f"b{i}", f"close every w{i}_widget handle in w{i}_loader.py", days=2)
        err(s, f"w{i}_widget crashed in w{i}_loader.py")
    one = rr.sample(ruminate.reads_of(s), n=6, seed=3)
    assert one == rr.sample(ruminate.reads_of(s), n=6, seed=3) != rr.sample(ruminate.reads_of(s), n=6, seed=4)
    assert len(one) == 6 and all(p["label"] == "" for p in one)
    assert all(p["source"].split("#")[0] == p["target"].split("#")[0] for p in one)
    assert len({frozenset((p["source"], p["target"])) for p in one}) == 6


def test_fetched_refs_are_read_from_a_click_labels_file(tmp_path):
    f = tmp_path / "clicks.jsonl"
    f.write_text(json.dumps({"query": "q", "scope": "all", "clicked": [["rule", 3], ["error", 9]], "session": "s",
                             "ts": ""}) + "\n" + json.dumps({"query": "r", "scope": "all", "clicked": [["rule", 3]],
                                                              "session": "s", "ts": ""}) + "\n", encoding="utf-8")
    assert rr.fetched_refs(f) == {("rule", 3), ("error", 9)}


def _cli(*args) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, "-m", "mcm_engine.cli", "ruminate", *args], cwd=REPO, capture_output=True,
                          text=True, encoding="utf-8")


def test_the_command_prints_counts_first_and_json_on_request(tmp_path):
    store = str(tmp_path / "new.sqlite")
    s = open_context(store).storage
    filler(s)
    a, b = twins(s)
    old_rule(s, "forgotten")
    out = _cli("report", "--store", store, "--as-of", "2027-09-05")
    assert out.returncode == 0, out.stderr
    assert out.stdout.splitlines()[0].startswith("Rumination report") and "dead weight" in out.stdout
    doc = json.loads(_cli("report", "--store", store, "--as-of", "2027-09-05", "--json").stdout)
    assert doc["judge"] == "none" and doc["dead"]["proposed"] >= 1 and doc["duplicates"]["candidates"] >= 1
    labels = tmp_path / "labels.jsonl"
    labels.write_text(json.dumps({"source": r(a), "target": r(b), "label": "duplicate"}) + "\n", encoding="utf-8")
    scored = json.loads(_cli("report", "--store", store, "--labels", str(labels), "--json").stdout)
    assert scored["pairs"] == 1 and scored["labelled_duplicates"] == 1
    sample = tmp_path / "sample.jsonl"
    assert _cli("sample", "--store", store, "--of", "duplicates", "--n", "1", "--out", str(sample)).returncode == 0
    assert json.loads(sample.read_text(encoding="utf-8").splitlines()[0])["label"] == ""
    assert _cli("report", "--store", store, "--as-of", "soon").returncode == 2
    for extra in (("--limit", "3"), ("--days", "9"), ("--as-of", "2027-01-01"), ("--fetched", str(labels))):
        refused = _cli("report", "--store", store, "--labels", str(labels), *extra)
        assert refused.returncode == 2 and extra[0] in refused.stderr
