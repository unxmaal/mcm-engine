"""#426: the no-model rule reads an entry's whole shortlist, and never settles a pair the model has yet to see."""
from __future__ import annotations

import pytest

from mcm_engine import ruminate, ruminate_judge as rj
from mcm_engine.replay_queries import open_context

from .test_entries_only_193 import BACKENDS, _new_store
from .test_ruminate_404 import err, know, rule


@pytest.fixture(params=BACKENDS)
def s(request, tmp_path):
    return open_context(_new_store(request.param, tmp_path)).storage


def crowd(tag: str, n: int = 9) -> list:
    """What n neighbours each share with one entry: a file name and three words, more than two identifiers weigh."""
    return [f"{tag}{i}file.py {tag}{i}worda {tag}{i}wordb {tag}{i}wordc" for i in range(n)]


def ties(doc) -> set:
    return {(frozenset((f["source"], f["target"])), f["relation"]) for f in doc["findings"]}


def name(ref) -> str:
    return rj._name(ref)


def run(s, ask=None, identity="none", **kw) -> dict:
    return rj.run(ruminate.reads_of(s), ask, identity, **kw)


def far_pair(s, make_a, make_t):
    """Two entries that share two identifiers and each have nine heavier neighbours, so each is the other's tenth."""
    mine, theirs = crowd("qa"), crowd("qt")
    a = make_a("zeta_one zeta_two lone_mark " + " ".join(mine))
    t = make_t("zeta_one zeta_two " + " ".join(theirs))
    for i, text in enumerate(mine):
        know(s, f"near a {i}", text)
    for i, text in enumerate(theirs):
        know(s, f"near t {i}", text)
    c = know(s, "one mark only", "lone_mark")
    return a, t, c


def test_the_fixture_puts_the_pair_past_both_packets(s):
    a, t, c = far_pair(s, lambda x: know(s, "anchor", x), lambda x: know(s, "tenth", x))
    lists = ruminate.shortlists(ruminate.corpus(ruminate.reads_of(s)))
    assert [x.ref for x in lists[a]].index(t) == 9 and [x.ref for x in lists[a]].index(c) == 10
    assert [x.ref for x in lists[t]].index(a) == 9
    assert rj.PACKET_CANDIDATES == 8


def test_a_strong_pair_past_the_eighth_candidate_is_linked(s):
    a, t, c = far_pair(s, lambda x: know(s, "anchor", x), lambda x: know(s, "tenth", x))
    doc = run(s)
    assert ties(doc) == {(frozenset((name(a), name(t))), "related")}
    assert doc["asked"] == 0


def test_one_shared_mark_past_the_eighth_is_still_not_a_link(s):
    a, t, c = far_pair(s, lambda x: know(s, "anchor", x), lambda x: know(s, "tenth", x))
    assert not [f for f in run(s)["findings"] if name(c) in (f["source"], f["target"])]


def test_an_entry_still_gets_no_more_related_links_than_the_cap(s):
    marks = [f"cap{i}_one cap{i}_two" for i in range(12)]
    a = know(s, "hub", " ".join(marks))
    for i, m in enumerate(marks):
        know(s, f"spoke {i}", m)
    doc = run(s)
    assert len([f for f in doc["findings"] if name(a) in (f["source"], f["target"])]) == rj.RELATED_MAX == 5


def test_a_pair_the_model_was_not_yet_asked_about_is_not_linked_from_the_notes_side(s):
    p, t, _ = far_pair(s, lambda x: err(s, "the thing broke " + x), lambda x: rule(s, "tenth", x))
    doc = run(s, lambda q: "NO", "fake:test")
    assert doc["asked"] == rj.PACKET_CANDIDATES
    assert (frozenset((name(p), name(t))), "related") not in ties(doc)


def test_once_the_model_said_no_the_pair_may_be_linked_by_what_it_shares(s):
    p, t, _ = far_pair(s, lambda x: err(s, "the thing broke " + x), lambda x: rule(s, "tenth", x))
    by_ref = {(e.kind, e.id): e for e in ruminate.corpus(ruminate.reads_of(s))}
    key, revs = rj._pair(by_ref[p], by_ref[t])
    doc = run(s, lambda q: "NO", "fake:test", remembered={key: ("no", *revs)})
    assert (frozenset((name(p), name(t))), "related") in ties(doc)


def test_a_full_packet_of_questions_does_not_hide_a_pair_the_model_is_never_asked_about(s):
    p, t, _ = far_pair(s, lambda x: err(s, "the thing broke " + x), lambda x: err(s, "second failure happened " + x))
    doc = run(s, lambda q: "NO", "fake:test")
    assert doc["asked"] == 2 * rj.PACKET_CANDIDATES
    assert (frozenset((name(p), name(t))), "related") in ties(doc)
