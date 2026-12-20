"""#404 step 1 and 2: a survey of what is untied, and a model-free shortlist of what may be tied."""
from __future__ import annotations

import json
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from mcm_engine import ruminate
from mcm_engine.backends import EntityType, ErrorRow, KnowledgeRow, NegativeRow, RelationRow, RuleRow
from mcm_engine.replay_queries import open_context

from .test_entries_only_193 import BACKENDS, _new_store

REPO = Path(__file__).resolve().parents[1]
P = "proj"
T0 = datetime(2026, 8, 1, tzinfo=timezone.utc)
FILLER = ("build", "test", "deploy", "server", "config", "error", "check", "update")


@pytest.fixture(params=BACKENDS)
def ctx(request, tmp_path):
    store = _new_store(request.param, tmp_path)
    c = open_context(store)
    c.store = store
    return c


def err(s, pattern, *, fix=None, days=0, project=P) -> tuple:
    return ("error", s.insert_error(ErrorRow(id=0, pattern=pattern, fix=fix, project=project,
                                             created_at=T0 + timedelta(days=days))))


def rule(s, title, content, *, days=0) -> tuple:
    return ("rule", s.insert_rule(RuleRow(id=0, title=title, keywords="k", content=content,
                                          created_at=T0 + timedelta(days=days))))


def know(s, topic, summary, *, days=0, project=P) -> tuple:
    return ("knowledge", s.insert_knowledge(KnowledgeRow(id=0, topic=topic, summary=summary, project=project,
                                                         created_at=T0 + timedelta(days=days))))


def link(s, a, b, relation) -> None:
    assert s.insert_relation(RelationRow(id=0, source_type=EntityType(a[0]), source_id=a[1],
                                         target_type=EntityType(b[0]), target_id=b[1], relation=relation))


def filler(s, n=40) -> None:
    """Unrelated entries that make the filler words common."""
    for i in range(n):
        words = " ".join(FILLER[(i + j) % len(FILLER)] for j in range(5))
        know(s, f"note {i} about the {words}", f"the {words} was fine on day {i}", days=i % 9)


def refs(ties) -> list:
    return [t.ref for t in ties]


def test_an_old_error_has_the_later_rule_that_answers_it_on_its_shortlist(ctx):
    s = ctx.storage
    filler(s)
    old = err(s, "connection reset during the parallel test run in conftest_pool.py", days=1)
    later = rule(s, "pool sockets", "Reuse sockets: conftest_pool.py opened one per worker until "
                                    "ephemeral ports ran out", days=60)
    lists = ruminate.shortlists(ruminate.corpus(ruminate.reads_of(s)))
    assert later in refs(lists[old])
    tie = next(t for t in lists[old] if t.ref == later)
    assert ("path", "conftest_pool.py") in tie.reasons
    assert old in refs(lists[later])


def test_entries_that_share_only_common_words_are_not_shortlisted(ctx):
    s = ctx.storage
    filler(s)
    a = know(s, "build server config check", "the deploy update was fine")
    b = know(s, "test config error", "the server build check was fine")
    lists = ruminate.shortlists(ruminate.corpus(ruminate.reads_of(s)))
    assert lists.get(a, []) == [] and lists.get(b, []) == []


def test_a_shortlist_is_capped_and_keeps_the_strongest(ctx):
    s = ctx.storage
    filler(s)
    anchor = err(s, "flaky zorblax_handshake in quux_gateway.go")
    weak = [know(s, f"zorblax_handshake seen {i}", f"case {i}") for i in range(8)]
    strong = rule(s, "gateway", "quux_gateway.go must retry zorblax_handshake")
    lists = ruminate.shortlists(ruminate.corpus(ruminate.reads_of(s)), per_anchor=5)
    assert len(lists[anchor]) == 5
    assert len(ruminate.shortlists(ruminate.corpus(ruminate.reads_of(s)))[anchor]) == 9
    assert lists[anchor][0].ref == strong
    assert set(refs(lists[anchor][1:])) <= set(weak)


def test_the_same_corpus_gives_the_same_shortlists(ctx):
    s = ctx.storage
    filler(s)
    err(s, "flaky zorblax_handshake in quux_gateway.go")
    rule(s, "gateway", "quux_gateway.go must retry zorblax_handshake")
    one = ruminate.shortlists(ruminate.corpus(ruminate.reads_of(s)))
    two = ruminate.shortlists(ruminate.corpus(ruminate.reads_of(s)))
    assert one == two and one


def test_a_replaced_entry_is_not_read(ctx):
    s = ctx.storage
    filler(s)
    anchor = err(s, "flaky zorblax_handshake in quux_gateway.go")
    v1 = s.insert_rule(RuleRow(id=0, title="gateway", keywords="k", content="quux_gateway.go zorblax_handshake v1"))
    v2 = s.insert_rule(RuleRow(id=0, title="gateway 2", keywords="k", content="quux_gateway.go zorblax_handshake v2"))
    assert s.supersede_rule(v1, v2, "t")
    entries = ruminate.corpus(ruminate.reads_of(s))
    rules = [e for e in entries if e.kind == "rule"]
    assert [e.body for e in rules] == ["quux_gateway.go zorblax_handshake v2"]
    assert len(ruminate.shortlists(entries)[anchor]) == 1


def test_a_project_survey_reads_that_project_and_the_entries_with_none(ctx):
    s = ctx.storage
    mine = err(s, "zorblax_handshake failed", project=P)
    other = know(s, "zorblax_handshake notes", "x", project="elsewhere")
    shared = rule(s, "gateway", "zorblax_handshake retries")
    got = {(e.kind, e.id) for e in ruminate.corpus(ruminate.reads_of(s), project=P)}
    assert mine in got and shared in got and other not in got


def test_the_survey_counts_what_is_untied_and_which_errors_have_no_answer(ctx):
    s = ctx.storage
    filler(s, 20)
    own = err(s, "alpha_widget crashed", fix="restart it")
    linked = err(s, "beta_widget crashed", days=1)
    open_with = err(s, "gamma_widget crashed in gamma_loader.py", days=2)
    open_without = err(s, "delta_widget crashed", days=3)
    fixer = rule(s, "beta", "beta_widget needs a lock", days=5)
    link(s, fixer, linked, "fixes")
    rule(s, "gamma", "gamma_loader.py must close gamma_widget handles", days=9)
    rule(s, "delta before", "delta_widget was renamed", days=-30)
    doc = ruminate.survey(ruminate.reads_of(s))
    assert doc["entries"] == {"knowledge": 20, "negative": 0, "error": 4, "rule": 3}
    assert tuple(doc["entries"]) == ruminate.KINDS
    assert doc["relations"] == 1
    assert doc["untied"]["error"] == 3 and doc["untied"]["rule"] == 2
    s.insert_negative(NegativeRow(id=0, category="c", what_failed="epsilon_widget by hand", why_failed="slow",
                                  correct_approach="use the script", project=P))
    doc = ruminate.survey(ruminate.reads_of(s))
    assert doc["problems"] == {"total": 5, "own_answer": 2, "fixes_link": 1, "open": 2,
                               "open_with_later_candidate": 1}
    assert doc["shortlist"]["anchors_with_candidates"] >= 4
    assert doc["shortlist"]["per_anchor"] == ruminate.PER_ANCHOR
    assert own and open_with and open_without


def test_a_survey_changes_no_counter_and_no_relation(ctx):
    s = ctx.storage
    filler(s, 10)
    err(s, "flaky zorblax_handshake in quux_gateway.go")
    rule(s, "gateway", "quux_gateway.go must retry zorblax_handshake")
    reads = ruminate.reads_of(s)

    def state():
        return ([(e.kind, e.id, e.hit_count, e.last_hit_at, e.reinforcement_count)
                 for k in ruminate.KINDS for e in reads.page(k, 0, 500)], len(list(s.iter_relations())))
    before = state()
    ruminate.survey(reads)
    ruminate.shortlists(ruminate.corpus(reads))
    assert state() == before


def test_the_command_prints_the_survey(ctx):
    s = ctx.storage
    err(s, "flaky zorblax_handshake in quux_gateway.go")
    rule(s, "gateway", "quux_gateway.go must retry zorblax_handshake")
    run = subprocess.run([sys.executable, "-m", "mcm_engine.cli", "ruminate", "survey", "--store", ctx.store,
                          "--json"], capture_output=True, text=True, cwd=REPO)
    assert run.returncode == 0, run.stderr
    doc = json.loads(run.stdout)
    assert doc["entries"]["error"] == 1 and doc["problems"]["open_with_later_candidate"] == 1
    text = subprocess.run([sys.executable, "-m", "mcm_engine.cli", "ruminate", "survey", "--store", ctx.store],
                          capture_output=True, text=True, cwd=REPO)
    assert text.returncode == 0 and "problems with no answer: 1 of 1" in text.stdout
    assert "zorblax" not in text.stdout and "zorblax" not in run.stdout


def test_the_command_lists_a_shortlist_for_one_entry(ctx):
    s = ctx.storage
    old = err(s, "flaky zorblax_handshake in quux_gateway.go")
    later = rule(s, "gateway", "quux_gateway.go must retry zorblax_handshake")
    run = subprocess.run([sys.executable, "-m", "mcm_engine.cli", "ruminate", "shortlist", f"error#{old[1]}",
                          "--store", ctx.store, "--json"], capture_output=True, text=True, cwd=REPO)
    assert run.returncode == 0, run.stderr
    doc = json.loads(run.stdout)
    assert [t["ref"] for t in doc["candidates"]] == [f"rule#{later[1]}"]
    assert ["path", "quux_gateway.go"] in doc["candidates"][0]["reasons"]
    missing = subprocess.run([sys.executable, "-m", "mcm_engine.cli", "ruminate", "shortlist", "error#99999",
                              "--store", ctx.store], capture_output=True, text=True, cwd=REPO)
    assert missing.returncode == 2 and "error#99999" in missing.stderr


def test_negatives_are_read_too(ctx):
    s = ctx.storage
    n = ("negative", s.insert_negative(NegativeRow(id=0, category="c", what_failed="zorblax_handshake over quux_gateway.go",
                                                    why_failed="timeouts", project=P)))
    later = rule(s, "gateway", "quux_gateway.go must retry zorblax_handshake")
    assert refs(ruminate.shortlists(ruminate.corpus(ruminate.reads_of(s)))[n]) == [later]


def test_a_mark_that_is_everywhere_ties_nothing(ctx):
    s = ctx.storage
    filler(s)
    refs_ = [know(s, f"zorblax_handshake seen {i}", f"case {i}") for i in range(ruminate.RARE_STRONG + 1)]
    lists = ruminate.shortlists(ruminate.corpus(ruminate.reads_of(s)))
    assert not any(r in lists for r in refs_)


def test_a_span_is_one_mark_not_three():
    marks = ruminate.signals("see hook/quux_gateway.go and zorblax_handshake for #304, the gateway")
    assert marks == {("path", "quux_gateway.go"), ("ident", "zorblax_handshake"), ("issue", "#304"),
                     ("word", "see"), ("word", "and"), ("word", "for"), ("word", "the"), ("word", "gateway")}


def test_a_shared_issue_number_alone_ties_nothing(ctx):
    s = ctx.storage
    filler(s)
    a = know(s, "notes for #9041", "the build was fine")
    b = know(s, "more on #9041", "the deploy was fine")
    c = know(s, "plan for #9042 and frobnicator", "x")
    d = know(s, "frobnicator done under #9042", "y")
    lists = ruminate.shortlists(ruminate.corpus(ruminate.reads_of(s)))
    assert a not in lists and b not in lists
    assert refs(lists[c]) == [d]
