"""#404: who made a relation and in which run, kept beside `relations`."""
from __future__ import annotations

from datetime import datetime

import pytest

from mcm_engine.backends import Capability, EntityType, KnowledgeRow, RelationRow
from mcm_engine.replay_queries import open_context
from mcm_engine.schema import CORE_VERSION

from .test_entries_only_193 import BACKENDS, _new_store, _raw, _tables
from .test_quarantine_275 import _store_v24

K = EntityType.KNOWLEDGE
MARKS = "ruminator:marks"
VERSION_SQL = "SELECT version FROM _mcm_versions WHERE component = 'core'"
RELATIONS_SQL = ("SELECT id, source_type, source_id, target_type, target_id, relation, note "
                 "FROM relations ORDER BY id")


@pytest.fixture(params=BACKENDS)
def ctx(request, tmp_path):
    store = _new_store(request.param, tmp_path)
    c = open_context(store)
    c.store, c.backend = store, request.param
    return c


def notes(s, n: int) -> list[int]:
    return [s.insert_knowledge(KnowledgeRow(id=0, topic=f"note {i}", summary=f"summary {i}"))
            for i in range(n)]


def rel(a: int, b: int, relation: str = "related", note=None) -> RelationRow:
    return RelationRow(id=0, source_type=K, source_id=a, target_type=K, target_id=b,
                       relation=relation, note=note)


def link(s, a: int, b: int, relation: str = "related") -> int:
    rid = s.insert_relation(rel(a, b, relation))
    assert rid
    return rid


def infer(s, a: int, b: int, run_id: str, relation: str = "related", *, origin: str = MARKS,
          source_rev=None, target_rev=None) -> int:
    rid = s.insert_relation_with_origin(rel(a, b, relation), origin, run_id, source_rev, target_rev)
    assert rid
    return rid


def live(s, ids: list[int]) -> set[int]:
    return {r.id for i in ids for r in s.list_outgoing_relations(K, i)}


def pair(o) -> tuple:
    return (o.source_type, o.source_id, o.target_type, o.target_id, o.relation)


def kk(a: int, b: int, relation: str = "related") -> tuple:
    return ("knowledge", a, "knowledge", b, relation)


def test_both_adapters_declare_the_capability():
    from mcm_engine.adapters.postgres.storage import PostgresStorage
    from mcm_engine.adapters.sqlite.storage import SqliteStorage
    assert Capability.RELATION_ORIGIN.value == "relation_origin"
    assert Capability.RELATION_ORIGIN in SqliteStorage.capabilities
    assert Capability.RELATION_ORIGIN in PostgresStorage.capabilities


def test_a_relation_is_stored_with_its_origin_and_listed(ctx):
    s = ctx.storage
    assert Capability.RELATION_ORIGIN in s.capabilities
    assert s.list_relation_origins() == []
    a, b, c = notes(s, 3)
    r1 = s.insert_relation_with_origin(rel(a, b, "fixes", note="why"),
                                       "ruminator:local:local-large", "run-1", "aaa", "bbb")
    infer(s, a, c, "run-1")
    (made,) = [r for r in s.list_outgoing_relations(K, a) if r.id == r1]
    assert (made.target_id, made.relation, made.note) == (b, "fixes", "why")
    rows = s.list_relation_origins()
    assert rows == s.list_relation_origins(run_id="run-1")
    got, plain = rows
    assert isinstance(got.id, int) and got.id < plain.id
    assert not hasattr(got, "relation_id")
    assert (got.origin, got.run_id, got.source_rev, got.target_rev) == (
        "ruminator:local:local-large", "run-1", "aaa", "bbb")
    assert pair(got) == kk(a, b, "fixes") and pair(plain) == kk(a, c)
    assert isinstance(got.created_at, datetime)
    assert (got.ended_reason, got.ended_at) == (None, None)
    assert (plain.origin, plain.source_rev, plain.target_rev) == (MARKS, None, None)


def test_origins_are_listed_by_run_in_the_order_made(ctx):
    s = ctx.storage
    a, b, c, d = notes(s, 4)
    infer(s, a, d, "run-1")
    infer(s, a, c, "run-2")
    infer(s, a, b, "run-1")
    assert [pair(o) for o in s.list_relation_origins(run_id="run-1")] == [kk(a, d), kk(a, b)]
    assert [pair(o) for o in s.list_relation_origins(run_id="run-2")] == [kk(a, c)]
    assert s.list_relation_origins(run_id="run-9") == []
    ids = [o.id for o in s.list_relation_origins()]
    assert len(ids) == 3 and ids == sorted(ids)


def test_a_relation_that_exists_is_refused_and_nothing_is_written(ctx):
    s = ctx.storage
    ids = notes(s, 3)
    a, b, c = ids
    hand = link(s, a, b)
    mine = infer(s, a, c, "run-1", source_rev="aaa")
    assert s.insert_relation_with_origin(rel(a, b), MARKS, "run-2", None, None) is None
    assert s.insert_relation_with_origin(rel(a, c), "ruminator:other", "run-2", "zzz", None) is None
    (got,) = s.list_relation_origins()
    assert (pair(got), got.origin, got.run_id, got.source_rev) == (kk(a, c), MARKS, "run-1", "aaa")
    assert live(s, ids) == {hand, mine}
    # the store still takes writes after a refusal
    assert infer(s, b, c, "run-2")


def test_an_end_that_names_no_entry_is_refused_and_nothing_is_written(ctx):
    s = ctx.storage
    (a,) = notes(s, 1)
    assert s.insert_relation_with_origin(rel(a, a + 500), MARKS, "run-1", None, None) is None
    assert s.insert_relation_with_origin(rel(a + 500, a), MARKS, "run-1", None, None) is None
    assert s.list_relation_origins() == [] and live(s, [a]) == set()


def test_a_refusal_inside_a_transaction_keeps_the_writes_around_it(ctx):
    s = ctx.storage
    a, b, c = notes(s, 3)
    with s.transaction():
        first = infer(s, a, b, "run-1")
        assert s.insert_relation_with_origin(rel(a, b), MARKS, "run-1", None, None) is None
        assert s.insert_relation_with_origin(rel(a, a + 500), MARKS, "run-1", None, None) is None
        second = infer(s, a, c, "run-1")
    assert live(s, [a]) == {first, second}
    assert [pair(o) for o in s.list_relation_origins()] == [kk(a, b), kk(a, c)]


def test_a_failure_between_the_two_writes_leaves_neither_row(ctx):
    s = ctx.storage
    ids = notes(s, 2)
    a, b = ids
    # origin is NOT NULL: the relation goes in, then its origin row is refused
    with pytest.raises(Exception):
        s.insert_relation_with_origin(rel(a, b), None, "run-1", None, None)
    assert live(s, ids) == set()
    assert _raw(ctx.store, "SELECT count(*) FROM relations", fetch=True)[0][0] == 0
    assert s.list_relation_origins() == []
    assert infer(s, a, b, "run-1")
    assert len(s.list_relation_origins()) == 1


def test_undoing_a_run_removes_only_its_relations(ctx):
    s = ctx.storage
    ids = notes(s, 5)
    a, b, c, d, e = ids
    hand = link(s, a, b)
    mine1, mine2 = infer(s, a, c, "run-1"), infer(s, b, c, "run-1", "fixes")
    other = infer(s, a, d, "run-2")
    assert s.delete_relations_by_run("run-9") == 0
    assert live(s, ids) == {hand, mine1, mine2, other}
    assert s.delete_relations_by_run("run-1") == 2
    assert live(s, ids) == {hand, other}
    assert [pair(o) for o in s.list_relation_origins()] == [kk(a, d)]
    assert s.delete_relations_by_run("run-1") == 0
    assert live(s, ids) == {hand, other}


def test_undoing_a_run_counts_only_the_relations_still_there(ctx):
    s = ctx.storage
    a, b, c = notes(s, 3)
    infer(s, a, b, "run-1")
    infer(s, a, c, "run-1")
    assert s.delete_relation(K, a, K, b, "related") == 1
    assert s.delete_relations_by_run("run-1") == 1
    assert s.list_relation_origins() == []


def test_an_origin_outlives_its_relation_and_still_says_what_the_link_was(ctx):
    s = ctx.storage
    a, b, c = notes(s, 3)
    infer(s, a, b, "run-1", source_rev="aaa")
    infer(s, c, b, "run-1", "fixes")
    assert s.delete_relation(K, a, K, b, "related") == 1
    # deleting an entry takes its relations with it, and not their origins
    s.delete_entry("knowledge", c)
    assert live(s, [a, b]) == set()
    rows = s.list_relation_origins(run_id="run-1")
    assert [(pair(o), o.source_rev, o.ended_reason) for o in rows] == [
        (kk(a, b), "aaa", "removed"), (kk(c, b, "fixes"), None, None)]


@pytest.mark.parametrize("undo", ["end", "run"])
def test_a_hand_made_relation_that_took_a_removed_ones_id_is_left_alone(ctx, undo):
    s = ctx.storage
    ids = notes(s, 3)
    a, b, c = ids
    inferred = infer(s, a, b, "run-1")
    assert s.delete_relation(K, a, K, b, "related") == 1
    hand = link(s, b, c)
    if ctx.backend == "sqlite":
        assert hand == inferred  # SQLite hands the id of the newest relation deleted to the next
    (o,) = s.list_relation_origins()
    if undo == "end":
        assert s.end_relation_origins([o.id], "entry changed") == 0
        (after,) = s.list_relation_origins()
        assert (pair(after), after.ended_reason) == (kk(a, b), "removed")
    else:
        assert s.delete_relations_by_run("run-1") == 0
        assert s.list_relation_origins() == []
    assert live(s, ids) == {hand}
    (left,) = s.list_outgoing_relations(K, b)
    assert (left.source_id, left.target_id, left.relation) == (b, c, "related")


def test_ending_stamps_the_reason_and_removes_the_relation(ctx):
    s = ctx.storage
    ids = notes(s, 4)
    a, b, c, d = ids
    hand = link(s, a, b)
    infer(s, a, c, "run-1")
    infer(s, a, d, "run-1")
    keep = infer(s, b, c, "run-1")
    o1, o2, o3 = s.list_relation_origins()
    assert s.end_relation_origins([], "entry changed") == 0
    assert s.end_relation_origins([o1.id, o2.id, o3.id + 500], "entry changed") == 2
    assert live(s, ids) == {hand, keep}
    e1, e2, e3 = s.list_relation_origins(run_id="run-1")
    assert (e1.id, e2.id, e3.id) == (o1.id, o2.id, o3.id)
    assert e1.ended_reason == e2.ended_reason == "entry changed"
    assert isinstance(e1.ended_at, datetime)
    assert pair(e1) == kk(a, c) and pair(e2) == kk(a, d)
    assert (e3.ended_reason, e3.ended_at) == (None, None)


def test_a_second_ending_does_not_restamp(ctx):
    s = ctx.storage
    a, b = notes(s, 2)
    infer(s, a, b, "run-1")
    (o,) = s.list_relation_origins()
    assert s.end_relation_origins([o.id], "source superseded") == 1
    (first,) = s.list_relation_origins()
    assert s.end_relation_origins([o.id], "target recalled") == 0
    assert s.list_relation_origins() == [first]
    assert first.ended_reason == "source superseded"


def test_a_link_ended_as_stale_can_be_made_again(ctx):
    s = ctx.storage
    ids = notes(s, 2)
    a, b = ids
    infer(s, a, b, "run-1")
    (o,) = s.list_relation_origins()
    assert s.end_relation_origins([o.id], "entry changed") == 1
    again = infer(s, a, b, "run-2")
    old, new = s.list_relation_origins()
    assert pair(old) == pair(new) and (old.ended_reason, new.ended_reason) == ("entry changed", None)
    # the ended row of run-1 no longer speaks for the link run-2 made
    assert s.end_relation_origins([old.id], "again") == 0
    assert s.delete_relations_by_run("run-1") == 0
    assert live(s, ids) == {again}
    assert [x.run_id for x in s.list_relation_origins()] == ["run-2"]
    assert s.delete_relations_by_run("run-2") == 1
    assert live(s, ids) == set()


def test_ending_a_link_a_person_removed_deletes_nothing(ctx):
    s = ctx.storage
    ids = notes(s, 3)
    a, b, c = ids
    infer(s, a, b, "run-1")
    hand = link(s, a, c)
    assert s.delete_relation(K, a, K, b, "related") == 1
    (o,) = s.list_relation_origins()
    assert o.ended_reason == "removed" and o.ended_at is not None
    assert s.end_relation_origins([o.id], "entry changed") == 0
    assert live(s, ids) == {hand}


@pytest.mark.parametrize("backend", BACKENDS)
def test_a_schema_26_store_migrates_and_keeps_its_relations(backend, tmp_path):
    store = _new_store(backend, tmp_path)
    s = open_context(store).storage
    a, b, c = notes(s, 3)
    link(s, a, b)
    link(s, b, c, "fixes")
    del s
    # what a store written by schema 26 lacks
    _raw(store, "DROP TABLE IF EXISTS relation_origins")
    _raw(store, "UPDATE _mcm_versions SET version = 26 WHERE component = 'core'")
    before = _raw(store, RELATIONS_SQL, fetch=True)
    assert len(before) == 2 and "relation_origins" not in _tables(store)

    s = open_context(store).storage
    assert _raw(store, VERSION_SQL, fetch=True)[0][0] == CORE_VERSION
    assert "relation_origins" in _tables(store)
    assert _raw(store, RELATIONS_SQL, fetch=True) == before
    assert s.list_relation_origins() == []
    new = infer(s, a, c, "run-1")
    assert new not in {r[0] for r in before}
    assert s.delete_relations_by_run("run-1") == 1
    assert _raw(store, RELATIONS_SQL, fetch=True) == before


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
    infer(s, a, b, "run-1")
    del s
    monkeypatch.setattr(schema, "CORE_VERSION", 26)
    old = open_context(store).storage
    assert _raw(store, VERSION_SQL, fetch=True)[0][0] == CORE_VERSION
    assert len(old.list_outgoing_relations(K, a)) == 1
    assert old.delete_relation(K, a, K, b, "related") == 1
    assert link(old, b, a)


def test_a_store_copy_carries_origins(tmp_path):
    from mcm_engine.adapters.sqlite.storage import SqliteStorage
    from mcm_engine.migrate import migrate
    src, dst = SqliteStorage(db_path=str(tmp_path / "src.db")), SqliteStorage(
        db_path=str(tmp_path / "dst.db"))
    src.ensure_schema()
    dst.ensure_schema()
    ids = notes(src, 4)
    a, b, c, d = ids
    hand = link(src, a, b)
    infer(src, a, c, "run-1", source_rev="aaa")
    infer(src, b, c, "run-1")
    infer(src, a, d, "run-1")
    assert src.end_relation_origins([src.list_relation_origins()[2].id], "entry changed") == 1
    assert src.delete_relation(K, b, K, c, "related") == 1
    migrate(src, dst)
    assert dst.list_relation_origins() == src.list_relation_origins()
    assert len(dst.list_relation_origins()) == 3
    # an origin made after the copy does not take a copied row's id
    new = infer(dst, b, d, "run-2")
    assert len({o.id for o in dst.list_relation_origins()}) == 4
    assert dst.delete_relations_by_run("run-1") == 1
    assert live(dst, ids) == {hand, new}
