"""#330 gap 5: a revision writes a `supersedes` edge, so the producers can date the replacement."""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from mcm_engine.backends import EntityType, ErrorRow
from mcm_engine.replay_queries import open_context

from .test_cognition_301 import P, facts, k, link, neg, r, rejected, scan
from .test_entries_only_193 import BACKENDS, _new_store
from .test_quarantine_275 import _tools


@pytest.fixture(params=BACKENDS)
def env(request, tmp_path):
    ctx = open_context(_new_store(request.param, tmp_path))
    return ctx, _tools(ctx)


def _supersedes(s) -> set:
    return {((str(x.source_type), x.source_id), (str(x.target_type), x.target_id))
            for x in s.iter_relations() if x.relation == "supersedes"}


def _successor(ctx, old) -> dict:
    doc = scan(ctx, watched=[r(old)], producers=["changed_basis"])
    assert [c["fact_type"] for c in doc["candidates"]] == ["successor"], doc["producers"]["changed_basis"]
    return doc["candidates"][0]


def _recent(stamp) -> bool:
    return stamp is not None and abs(
        datetime.now(timezone.utc) - datetime.fromisoformat(stamp)) < timedelta(minutes=10)


def _revised_knowledge(tools, s, topic: str, *summaries: str) -> list:
    for text in summaries:
        tools["add_knowledge"](topic=topic, summary=text)
    return sorted(("knowledge", e.id) for e in s.iter_entries_unified("knowledge") if e.title == topic)


def _error(s, pattern: str) -> tuple:
    return ("error", s.insert_error(ErrorRow(id=0, pattern=pattern, project=P)))


# ---- the edge and the date ----------------------------------------------------------

def test_a_revised_finding_is_dated(env):
    ctx, tools = env
    s = ctx.storage
    old, new = _revised_knowledge(tools, s, "tile count", "there are 136", "there are 144")
    c = _successor(ctx, old)
    assert c["params"] == {"entry": r(old), "successor": r(new)} and _recent(c["evidence_at"])
    assert _supersedes(s) == {(new, old)}


@pytest.mark.parametrize("kind", ["negative", "error"])
def test_a_revised_negative_or_error_is_dated(env, kind):
    ctx, _ = env
    s = ctx.storage
    old = neg(s, "tried the cache") if kind == "negative" else _error(s, "boom in the cache")
    row = s.find_by_id(EntityType(kind), old[1])
    changed = replace(row, why_failed="it was cold") if kind == "negative" else replace(row, fix="warm it")
    new = (kind, s.revise(EntityType(kind), old[1], changed))
    c = _successor(ctx, old)
    assert c["params"]["successor"] == r(new) and _recent(c["evidence_at"])
    assert _supersedes(s) == {(new, old)}


def test_a_second_revision_does_not_carry_the_first_edge_forward(env):
    ctx, tools = env
    s = ctx.storage
    first = k(s, "the earliest wording")
    a, b = _revised_knowledge(tools, s, "tile count", "there are 136", "there are 144")
    other = k(s, "about tiles")
    link(s, other, b, "related")
    assert "Superseded" in tools["supersede_knowledge"](old_id=first[1], new_id=b[1])
    assert _supersedes(s) == {(b, a), (b, first)}
    _, _, c3 = _revised_knowledge(tools, s, "tile count", "there are 152")
    assert _supersedes(s) == {(b, a), (b, first), (c3, b)}
    related = {(x.source_id, x.target_id) for x in s.iter_relations() if x.relation == "related"}
    assert (other[1], c3[1]) in related, "every other relation still follows the new entry"
    for old in (a, first, b):
        doc = scan(ctx, watched=[r(old)], producers=["changed_basis"])
        assert facts(doc) == [("successor", tuple(sorted([r(old), r(c3)])))]
        assert rejected(doc, "changed_basis") == {} and _recent(doc["candidates"][0]["evidence_at"])


def test_a_revised_rule_gets_no_edge_and_keeps_its_event_date(env):
    ctx, tools = env
    s = ctx.storage
    tools["add_rule"](title="retry budget", keywords="kw", content="three tries")
    tools["add_rule"](title="retry budget", keywords="kw", content="five tries")
    old, new = sorted(("rule", e.id) for e in s.iter_entries_unified("rule"))
    assert _supersedes(s) == set()
    assert _recent(_successor(ctx, old)["evidence_at"])


def test_a_replacement_made_before_the_edge_was_written_stays_undated(env):
    ctx, _ = env
    s = ctx.storage
    old, new = k(s, "old row"), k(s, "new row")
    assert s.supersede_knowledge(old[1], new[1])
    assert _successor(ctx, old)["evidence_at"] is None


# ---- undoing a replacement ----------------------------------------------------------

def test_an_undone_revision_leaves_no_edge_and_a_later_replacement_is_not_ambiguous(env):
    ctx, tools = env
    s = ctx.storage
    old, new = _revised_knowledge(tools, s, "tile count", "there are 136", "there are 144")
    assert "Unsuperseded" in tools["unsupersede_knowledge"](knowledge_id=old[1])
    assert _supersedes(s) == set()
    assert scan(ctx, watched=[r(old), r(new)])["candidates"] == []
    other = k(s, "another count")
    assert "Superseded" in tools["supersede_knowledge"](old_id=old[1], new_id=other[1])
    doc = scan(ctx, watched=[r(old)], producers=["changed_basis"])
    assert facts(doc) == [("successor", tuple(sorted([r(old), r(other)])))]
    assert rejected(doc, "changed_basis") == {} and _recent(doc["candidates"][0]["evidence_at"])


def test_the_storage_undo_removes_the_edge_without_the_tool(env):
    ctx, tools = env
    s = ctx.storage
    old, new = _revised_knowledge(tools, s, "tile count", "there are 136", "there are 144")
    kept = k(s, "kept")
    link(s, kept, old, "supersedes")
    assert s.unsupersede_knowledge(old[1])
    assert _supersedes(s) == {(kept, old)}, "only the edge of the undone replacement goes"


def test_a_recalled_successor_takes_the_date_with_it_and_a_restore_brings_it_back(env):
    ctx, tools = env
    s = ctx.storage
    old, new = _revised_knowledge(tools, s, "tile count", "there are 136", "there are 144")
    assert "quarantine" in tools["recall_entry"](
        entity_type="knowledge", entry_id=new[1], reason="secret", principal="sweeper").lower()
    assert _supersedes(s) == set()
    doc = scan(ctx, watched=[r(old)], producers=["changed_basis"])
    assert doc["candidates"] == [] and rejected(doc, "changed_basis") == {"successor_missing": 1}
    tools["restore_entry"](entity_type="knowledge", entry_id=new[1])
    assert _supersedes(s) == {(new, old)}
    assert _recent(_successor(ctx, old)["evidence_at"])
