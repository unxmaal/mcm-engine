"""The entry model (issue #179): a typed row projected to Entry and back is
equal, and the entries primitives insert, read, update, page and delete.
"""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

from mcm_engine.adapters.sqlite.storage import SqliteStorage
from mcm_engine.backends import EntityType, ErrorRow, KnowledgeRow, NegativeRow, RuleRow
from mcm_engine.entries import entry_hash, from_entry, to_entry

T = datetime(2026, 7, 3, 21, 25, 7, tzinfo=timezone.utc)

ROWS = [
    (EntityType.KNOWLEDGE, KnowledgeRow(
        id=8, topic="mahjong timer", summary="one line", kind="context",
        detail="body\n\nmore", tags="a,b", project="unxmaal", rationale="why",
        alternatives=None, references=[{"type": "file", "target": "x.py:1"}],
        hit_count=3, last_hit_at=T, reinforcement_count=1, pinned=True,
        created_at=T, updated_at=T, source_classification="internal",
        status="superseded", superseded_by=9, valid_until=T)),
    (EntityType.NEGATIVE, NegativeRow(
        id=10, category="measurement", what_failed="wrote the opposite",
        why_failed="zero requests", correct_approach="re-read", severity="high",
        project="localharness", pinned=False, created_at=T)),
    (EntityType.ERROR, ErrorRow(
        id=97, pattern="run_path='ok'", context="ctx", root_cause=None, fix=None,
        tags="t", project="localharness", created_at=T)),
    (EntityType.RULE, RuleRow(
        id=92, title="Nudge deadlock fix", keywords="nudge,deadlock",
        file_path="rules/x.md", description="desc", category="mcm-engine",
        hit_count=5, last_hit_at=T, reinforcement_count=2, pinned=True,
        content_hash="abc", archived=True, archived_at=T, created_at=T,
        updated_at=T, content="# body", created_by="eric", updated_by="claude",
        correct_count=2, incorrect_count=1, valid_until=None, superseded_by=None,
        status="active", importance=2, scope="universal", kind="directive",
        source_classification=None)),
]


@pytest.mark.parametrize("etype,row", ROWS, ids=[e.value for e, _ in ROWS])
def test_projection_round_trips_losslessly(etype, row):
    entry = to_entry(etype, row)
    assert (entry.kind, entry.id) == (etype.value, row.id)
    back = from_entry(entry)
    assert back == row
    assert entry_hash(entry) == entry_hash(to_entry(etype, back))


def test_entry_hash_changes_when_a_field_changes():
    e1 = to_entry(ROWS[0][0], ROWS[0][1])
    e2 = to_entry(ROWS[0][0], ROWS[0][1])
    e2.facets = dict(e2.facets, rationale="different")
    assert entry_hash(e1) != entry_hash(e2)


@pytest.fixture
def store(tmp_path):
    s = SqliteStorage(db_path=str(tmp_path / "k.db"))
    s.ensure_schema()
    return s


def test_a_typed_insert_is_the_projection_of_its_row(store):
    store.insert_knowledge(KnowledgeRow(id=9, topic="the superseder", summary="s"))
    for et, row in ROWS:
        e = to_entry(et, row)
        e.updated_at = e.updated_at or e.created_at  # required since #272
        store.insert_entry(e, keep_id=True)
        got = store.find_entry(et.value, row.id)
        assert from_entry(got) == store.find_by_id(et, row.id)
        again = to_entry(et, store.find_by_id(et, row.id))
        again.updated_at = again.updated_at or again.created_at
        assert entry_hash(got) == entry_hash(again)
    assert store.count_entries() == 5
    # each kind's next id is past the kept one
    assert store.next_entry_id("knowledge") == 10 and store.next_entry_id("rule") == 93


def test_insert_find_update_delete_and_paging(store):
    from mcm_engine.backends import Entry
    eid = store.insert_entry(Entry(kind="knowledge", id=0, title="new", summary="s",
                                   facets={"rationale": "r"}))
    assert eid == 1
    got = store.find_entry("knowledge", eid)
    assert got.title == "new" and got.facets == {"rationale": "r"}
    assert got.created_at is not None
    store.update_entry("knowledge", eid, body="b", facets={"rationale": "r2"}, pinned=True)
    got = store.find_entry("knowledge", eid)
    assert got.body == "b" and got.facets == {"rationale": "r2"} and got.pinned is True
    assert store.insert_entry(Entry(kind="knowledge", id=eid, title="dup"), if_absent=True) is None
    assert [e.id for e in store.page_entries_unified("knowledge", after_id=0, limit=10)] == [1]
    assert [e.kind for e in store.iter_entries_unified()] == ["knowledge"]
    store.delete_entry("knowledge", eid)
    assert store.find_entry("knowledge", eid) is None and store.count_entries() == 0
