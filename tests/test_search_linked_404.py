"""#404 step 5: search follows links from a hit, for every kind, and says which were inferred."""
from __future__ import annotations

import pytest

from mcm_engine.backends import EntityType, RelationRow
from mcm_engine.replay_queries import open_context
from mcm_engine.tools import search as search_mod

from .test_entries_only_193 import BACKENDS, _new_store
from .test_ruminate_404 import err, know, link, rule


@pytest.fixture(params=BACKENDS)
def ctx(request, tmp_path):
    store = _new_store(request.param, tmp_path)
    c = open_context(store)
    c.store = store
    return c


def find(ctx, query, **kw) -> str:
    return search_mod._search_all_scopes(ctx.search, ctx.storage, ctx.counters, query, kw.pop("limit", 10), [],
                                         min_rank=0.0, project="", **kw)


def infer(s, a, b, relation, run="run-a") -> None:
    row = RelationRow(id=0, source_type=EntityType(a[0]), source_id=a[1], target_type=EntityType(b[0]),
                      target_id=b[1], relation=relation)
    assert s.insert_relation_with_origin(row, "ruminator:test", run, "r1", "r2")


def line(out: str, needle: str) -> str:
    return next((x for x in out.split("\n\n") if needle in x), "")


def test_an_old_error_brings_the_note_that_was_inferred_to_answer_it(ctx):
    s = ctx.storage
    old = err(s, "quaxolotl handshake reset during the nightly run")
    fix = rule(s, "zubblefish pool", "reuse sockets in the zubblefish pool")
    assert "zubblefish" not in find(ctx, "quaxolotl")
    infer(s, fix, old, "fixes")
    out = find(ctx, "quaxolotl")
    assert f"[RULE #{fix[1]}][may answer ERROR #{old[1]}]" in line(out, "zubblefish pool")


def test_a_link_made_by_hand_is_stated_plainly(ctx):
    s = ctx.storage
    old = err(s, "quaxolotl handshake reset")
    fix = know(s, "zubblefish pool sizing", "use eight sockets")
    link(s, fix, old, "fixes")
    out = find(ctx, "quaxolotl")
    assert f"[answers ERROR #{old[1]}]" in line(out, "zubblefish pool sizing")
    assert "may answer" not in out


def test_related_links_cross_kinds_and_inferred_ones_say_so(ctx):
    s = ctx.storage
    a = know(s, "quaxolotl calibration", "how to calibrate")
    hand = err(s, "zubblefish overheated")
    guess = rule(s, "frobnitz cooling", "keep the frobnitz cool")
    link(s, a, hand, "related")
    infer(s, guess, a, "related")
    out = find(ctx, "quaxolotl")
    assert "][related]" in line(out, "zubblefish overheated")
    assert "][may be related]" in line(out, "frobnitz cooling")


def test_what_a_hit_was_inferred_to_fix_is_not_shown(ctx):
    s = ctx.storage
    old = err(s, "zubblefish overheated")
    fix = rule(s, "quaxolotl cooling", "keep the quaxolotl cool")
    infer(s, fix, old, "fixes")
    assert "zubblefish" not in find(ctx, "quaxolotl")


@pytest.mark.gauntlet("each-half-verified-against-its-own-spec-the-seam-against-nothing",
                      site="env:MCM_SEARCH_LINKED_CAP")
def test_inferred_links_are_capped_and_answers_come_first(ctx, monkeypatch):
    s = ctx.storage
    old = err(s, "quaxolotl handshake reset")
    for i in range(5):
        infer(s, know(s, f"zubblefish note {i}", "x"), old, "related")
    fix = rule(s, "frobnitz pool", "reuse frobnitz sockets")
    infer(s, fix, old, "fixes")
    out = find(ctx, "quaxolotl")
    assert out.count("[may be related]") == 2 and out.count("[may answer") == 1
    assert out.index("[may answer") < out.index("[may be related]")
    monkeypatch.setenv("MCM_SEARCH_LINKED_CAP", "0")
    assert "may" not in find(ctx, "quaxolotl")
    monkeypatch.setenv("MCM_SEARCH_LINKED_CAP", "9")
    assert find(ctx, "quaxolotl").count("[may be related]") == 5


def test_an_entry_already_among_the_hits_is_not_repeated(ctx):
    s = ctx.storage
    old = err(s, "quaxolotl handshake reset")
    fix = rule(s, "quaxolotl pool", "reuse quaxolotl sockets")
    other = know(s, "quaxolotl notes", "more on it")
    infer(s, fix, old, "fixes")
    infer(s, other, old, "related")
    infer(s, fix, other, "related")
    out = find(ctx, "quaxolotl")
    assert out.count(f"[RULE #{fix[1]}]") == 1 and out.count(f"[ERROR #{old[1]}]") == 1
    assert out.count("quaxolotl notes: more on it") == 1 and "may" not in out


def test_a_link_the_ruminator_ended_or_one_to_a_superseded_entry_brings_nothing(ctx):
    s = ctx.storage
    old = err(s, "quaxolotl handshake reset")
    gone, ended = rule(s, "zubblefish pool", "reuse"), rule(s, "frobnitz pool", "reuse")
    infer(s, gone, old, "fixes")
    infer(s, ended, old, "fixes")
    s.update_entry("rule", gone[1], status="superseded")
    s.end_relation_origins([o.id for o in s.list_relation_origins() if o.source_id == ended[1]], "stale")
    out = find(ctx, "quaxolotl")
    assert "zubblefish" not in out and "frobnitz" not in out


def test_following_links_moves_no_counter(ctx):
    s = ctx.storage
    old = err(s, "quaxolotl handshake reset")
    fix = rule(s, "zubblefish pool", "reuse sockets")
    infer(s, fix, old, "fixes")
    before = s.find_entry("rule", fix[1]).hit_count
    assert "zubblefish" in find(ctx, "quaxolotl")
    assert s.find_entry("rule", fix[1]).hit_count == before


def test_origins_can_be_read_for_one_entry(ctx):
    s = ctx.storage
    a, b, c = err(s, "aaa broke"), rule(s, "bbb", "x"), rule(s, "ccc", "y")
    infer(s, b, a, "fixes")
    infer(s, c, b, "related")
    assert [(o.source_id, o.target_id) for o in s.list_relation_origins(touching=a)] == [(b[1], a[1])]
    assert len(s.list_relation_origins(touching=b)) == 2 and s.list_relation_origins(touching=("rule", 999)) == []
    assert len(s.list_relation_origins(touching=b, run_id="other")) == 0


def test_recall_counts_what_following_links_adds_and_moves_no_counter(ctx):
    from mcm_engine import ruminate_links as rl
    from .test_ruminate_404 import filler

    s = ctx.storage
    filler(s, 20)
    seen = err(s, "quaxolotl handshake reset during nightly")
    fix_seen = rule(s, "zubblefish pool", "reuse sockets in the zubblefish pool")
    both = err(s, "frobnitz overheated during nightly")
    fix_both = rule(s, "frobnitz cooling", "keep the frobnitz cool when overheated")
    lone = err(s, "wibblewomp stalled")
    infer(s, fix_seen, seen, "fixes")
    infer(s, fix_both, both, "fixes")
    infer(s, rule(s, "unrelated", "x y z"), lone, "related")
    doc = rl.recall(ctx)
    assert doc == {"pairs": 2, "problem_found": 2, "shown_without_links": 1, "shown_with_links": 2,
                   "share_without_links": 0.5, "share_with_links": 1.0}
    assert all(s.find_entry(k, i).hit_count == 0 for k, i in (seen, fix_seen, both, fix_both))
    named = rl.recall(ctx, [{"source": f"rule#{fix_seen[1]}", "target": f"error#{seen[1]}", "label": "fixes"},
                            {"source": f"rule#{fix_both[1]}", "target": f"error#{lone[1]}", "label": "related"}])
    assert named["pairs"] == 1 and named["shown_with_links"] == 1
    assert "1 of 2" in rl.format_recall(doc) and "2 of 2" in rl.format_recall(doc)
    assert rl.recall(ctx, [])["share_with_links"] is None


def test_when_the_store_cannot_say_who_made_a_link_it_is_not_stated_as_made_by_hand(ctx, monkeypatch):
    s = ctx.storage
    old = err(s, "quaxolotl handshake reset")
    fix = rule(s, "zubblefish pool", "reuse sockets")
    link(s, fix, old, "fixes")

    def down(**kw):
        raise ConnectionError("gone")
    monkeypatch.setattr(s, "list_relation_origins", down)
    out = find(ctx, "quaxolotl")
    assert "[may answer ERROR" in out and "[answers" not in out


def test_a_superseded_neighbour_does_not_use_up_the_cap(ctx):
    s = ctx.storage
    old = err(s, "quaxolotl handshake reset")
    for i in range(3):
        dead = know(s, f"zubblefish note {i}", "x")
        infer(s, dead, old, "related")
        s.update_entry("knowledge", dead[1], status="superseded")
    live = know(s, "frobnitz note", "y")
    infer(s, live, old, "related")
    assert "frobnitz note" in find(ctx, "quaxolotl")


def test_recall_shows_no_gain_for_a_pair_that_has_no_link(ctx):
    from mcm_engine import ruminate_links as rl

    s = ctx.storage
    old = err(s, "quaxolotl handshake reset")
    fix = rule(s, "zubblefish pool", "reuse sockets")
    doc = rl.recall(ctx, [{"source": f"rule#{fix[1]}", "target": f"error#{old[1]}", "label": "fixes"}])
    assert (doc["pairs"], doc["problem_found"], doc["shown_without_links"], doc["shown_with_links"]) == (1, 1, 0, 0)
