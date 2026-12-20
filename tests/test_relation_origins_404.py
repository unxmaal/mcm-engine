"""#404: who made a relation and in which run, kept beside `relations`."""
from __future__ import annotations

import pytest

from mcm_engine import backends
from mcm_engine.backends import Capability, EntityType, KnowledgeRow, RelationRow
from mcm_engine.replay_queries import open_context
from mcm_engine.schema import CORE_VERSION

from .test_entries_only_193 import BACKENDS, _new_store, _raw, _tables
from .test_quarantine_275 import _store_v24

K = EntityType.KNOWLEDGE
VERSION_SQL = "SELECT version FROM _mcm_versions WHERE component = 'core'"
RELATIONS_SQL = ("SELECT id, source_type, source_id, target_type, target_id, relation, note "
                 "FROM relations ORDER BY id")


@pytest.fixture(params=BACKENDS)
def ctx(request, tmp_path):
    store = _new_store(request.param, tmp_path)
    c = open_context(store)
    c.store = store
    return c


def notes(s, n: int) -> list[int]:
    return [s.insert_knowledge(KnowledgeRow(id=0, topic=f"note {i}", summary=f"summary {i}"))
            for i in range(n)]


def link(s, a: int, b: int, relation: str = "related") -> int:
    rid = s.insert_relation(RelationRow(id=0, source_type=K, source_id=a, target_type=K,
                                        target_id=b, relation=relation))
    assert rid
    return rid


def origin(s, relation_id: int, run_id: str, **kw):
    row = backends.RelationOriginRow(relation_id=relation_id, origin="ruminator:marks",
                                     run_id=run_id, **kw)
    s.insert_relation_origin(row)
    return row


def live(s, ids: list[int]) -> set[int]:
    return {r.id for i in ids for r in s.list_outgoing_relations(K, i)}


def test_both_adapters_declare_the_capability():
    from mcm_engine.adapters.postgres.storage import PostgresStorage
    from mcm_engine.adapters.sqlite.storage import SqliteStorage
    assert Capability.RELATION_ORIGIN.value == "relation_origin"
    assert Capability.RELATION_ORIGIN in SqliteStorage.capabilities
    assert Capability.RELATION_ORIGIN in PostgresStorage.capabilities


def test_an_origin_is_stored_and_listed(ctx):
    s = ctx.storage
    assert Capability.RELATION_ORIGIN in s.capabilities
    assert s.list_relation_origins() == []
    a, b, c = notes(s, 3)
    r2, r1 = link(s, a, c), link(s, a, b)
    s.insert_relation_origin(backends.RelationOriginRow(
        relation_id=r1, origin="ruminator:local:local-large", run_id="run-1",
        source_rev="aaa", target_rev="bbb"))
    origin(s, r2, "run-1")
    rows = s.list_relation_origins()
    assert [o.relation_id for o in rows] == sorted([r1, r2])
    by_id = {o.relation_id: o for o in rows}
    got = by_id[r1]
    assert (got.origin, got.run_id, got.source_rev, got.target_rev) == (
        "ruminator:local:local-large", "run-1", "aaa", "bbb")
    assert got.created_at is not None
    assert (by_id[r2].origin, by_id[r2].source_rev, by_id[r2].target_rev) == (
        "ruminator:marks", None, None)


def test_origins_are_listed_by_run(ctx):
    s = ctx.storage
    a, b, c, d = notes(s, 4)
    r1, r2, r3 = link(s, a, b), link(s, a, c), link(s, a, d)
    origin(s, r1, "run-1")
    origin(s, r2, "run-2")
    origin(s, r3, "run-1")
    assert [o.relation_id for o in s.list_relation_origins(run_id="run-1")] == [r1, r3]
    assert [o.relation_id for o in s.list_relation_origins(run_id="run-2")] == [r2]
    assert s.list_relation_origins(run_id="run-9") == []
    assert len(s.list_relation_origins()) == 3


def test_a_second_origin_for_a_relation_leaves_the_first(ctx):
    s = ctx.storage
    a, b = notes(s, 2)
    r = link(s, a, b)
    origin(s, r, "run-1", source_rev="aaa")
    s.insert_relation_origin(backends.RelationOriginRow(
        relation_id=r, origin="ruminator:other", run_id="run-2", source_rev="zzz"))
    (got,) = s.list_relation_origins()
    assert (got.origin, got.run_id, got.source_rev) == ("ruminator:marks", "run-1", "aaa")
    # the store still takes writes after the refused one
    assert link(s, b, a)


def test_undoing_a_run_removes_only_its_relations(ctx):
    s = ctx.storage
    ids = notes(s, 5)
    a, b, c, d, e = ids
    hand = link(s, a, b)
    mine1, mine2 = link(s, a, c), link(s, b, c, "fixes")
    other = link(s, a, d)
    origin(s, mine1, "run-1")
    origin(s, mine2, "run-1")
    origin(s, other, "run-2")
    assert s.delete_relations_by_run("run-9") == 0
    assert live(s, ids) == {hand, mine1, mine2, other}
    assert s.delete_relations_by_run("run-1") == 2
    assert live(s, ids) == {hand, other}
    assert [o.relation_id for o in s.list_relation_origins()] == [other]
    assert s.delete_relations_by_run("run-1") == 0
    assert live(s, ids) == {hand, other}


def test_undoing_a_run_counts_only_the_relations_still_there(ctx):
    s = ctx.storage
    a, b, c = notes(s, 3)
    r1, r2 = link(s, a, b), link(s, a, c)
    origin(s, r1, "run-1")
    origin(s, r2, "run-1")
    assert s.delete_relation(K, a, K, b, "related") == 1
    assert s.delete_relations_by_run("run-1") == 1
    assert s.list_relation_origins() == []


def test_an_origin_outlives_its_relation(ctx):
    s = ctx.storage
    a, b, c = notes(s, 3)
    r1, r2 = link(s, a, b), link(s, c, b)
    origin(s, r1, "run-1", source_rev="aaa")
    origin(s, r2, "run-1")
    assert s.delete_relation(K, a, K, b, "related") == 1
    # deleting an entry takes its relations with it, and not their origins
    s.delete_entry("knowledge", c)
    assert live(s, [a, b]) == set()
    rows = s.list_relation_origins(run_id="run-1")
    assert len(rows) == 2
    assert sorted((o.origin, o.run_id, o.source_rev) for o in rows) == [
        ("ruminator:marks", "run-1", None), ("ruminator:marks", "run-1", "aaa")]


def test_a_relation_made_by_hand_is_never_taken_for_a_removed_inferred_one(ctx):
    # SQLite gives the next relation the id of the last one deleted.
    s = ctx.storage
    ids = notes(s, 3)
    a, b, c = ids
    inferred = link(s, a, b)
    origin(s, inferred, "run-1")
    assert s.delete_relation(K, a, K, b, "related") == 1
    hand = link(s, a, c)
    assert len(s.list_relation_origins(run_id="run-1")) == 1
    assert hand not in {o.relation_id for o in s.list_relation_origins()}
    assert s.delete_relations_by_run("run-1") == 0
    assert live(s, ids) == {hand}
    # a relation inferred later under that id gets its own origin
    assert s.delete_relation(K, a, K, c, "related") == 1
    again = link(s, b, c)
    origin(s, again, "run-2")
    assert [o.relation_id for o in s.list_relation_origins(run_id="run-2")] == [again]
    assert s.delete_relations_by_run("run-2") == 1
    assert live(s, ids) == set()


@pytest.mark.parametrize("backend", BACKENDS)
def test_a_schema_26_store_migrates_and_keeps_its_relations(backend, tmp_path):
    store = _new_store(backend, tmp_path)
    s = open_context(store).storage
    a, b, c = notes(s, 3)
    link(s, a, b)
    link(s, b, c, "fixes")
    del s
    # what a store written by schema 26 lacks
    _raw(store, "DROP TRIGGER IF EXISTS relation_origins_id_reused"
         + (" ON relations" if backend == "postgres" else ""))
    _raw(store, "DROP TABLE IF EXISTS relation_origins")
    _raw(store, "UPDATE _mcm_versions SET version = 26 WHERE component = 'core'")
    before = _raw(store, RELATIONS_SQL, fetch=True)
    assert len(before) == 2 and "relation_origins" not in _tables(store)

    s = open_context(store).storage
    assert _raw(store, VERSION_SQL, fetch=True)[0][0] == CORE_VERSION == 27
    assert "relation_origins" in _tables(store)
    assert _raw(store, RELATIONS_SQL, fetch=True) == before
    assert s.list_relation_origins() == []
    origin(s, before[0][0], "run-1")
    assert s.delete_relations_by_run("run-1") == 1
    assert _raw(store, RELATIONS_SQL, fetch=True) == before[1:]


@pytest.mark.parametrize("backend", BACKENDS)
def test_an_older_fixture_store_migrates_and_keeps_its_relations(backend, tmp_path):
    store = _store_v24(backend, tmp_path)
    before = _raw(store, RELATIONS_SQL, fetch=True)
    s = open_context(store).storage
    assert _raw(store, VERSION_SQL, fetch=True)[0][0] == CORE_VERSION
    assert _raw(store, RELATIONS_SQL, fetch=True) == before
    assert s.list_relation_origins() == []


def test_a_build_of_schema_26_still_starts_on_the_migrated_store(tmp_path, monkeypatch):
    from mcm_engine import schema
    store = str(tmp_path / "new.sqlite")
    s = open_context(store).storage
    a, b = notes(s, 2)
    origin(s, link(s, a, b), "run-1")
    del s
    monkeypatch.setattr(schema, "CORE_VERSION", 26)
    old = open_context(store).storage
    assert _raw(store, VERSION_SQL, fetch=True)[0][0] == 27
    assert len(old.list_outgoing_relations(K, a)) == 1
    assert old.delete_relation(K, a, K, b, "related") == 1
    assert link(old, b, a)
