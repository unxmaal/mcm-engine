"""#404: what the judge answered for a pair, kept so a later run does not ask again."""
from __future__ import annotations

import dataclasses
from datetime import datetime

import pytest

from mcm_engine import backends
from mcm_engine.backends import Capability, EntityType, KnowledgeRow, RelationRow
from mcm_engine.replay_queries import open_context
from mcm_engine.schema import CORE_VERSION

from .test_entries_only_193 import BACKENDS, _new_store, _raw, _tables

K = EntityType.KNOWLEDGE
LOCAL = "local:local-large"
HOSTED = "hosted:some-model"
VERSION_SQL = "SELECT version FROM _mcm_versions WHERE component = 'core'"
RELATIONS_SQL = ("SELECT id, source_type, source_id, target_type, target_id, relation, note "
                 "FROM relations ORDER BY id")
ORIGINS_SQL = ("SELECT id, source_type, source_id, target_type, target_id, relation, origin, "
               "run_id, source_rev, target_rev FROM relation_origins ORDER BY id")
COUNT_SQL = "SELECT count(*) FROM ruminate_verdicts"


@pytest.fixture(params=BACKENDS)
def ctx(request, tmp_path):
    store = _new_store(request.param, tmp_path)
    c = open_context(store)
    c.store, c.backend = store, request.param
    return c


def verdict(note: int, problem: int, answer: str = "no", *, judge: str = LOCAL,
            source_rev: str = "aaa", target_rev: str = "bbb", run_id="run-1", **more):
    return backends.VerdictRow(
        source_type="knowledge", source_id=note, target_type="error", target_id=problem,
        judge=judge, verdict=answer, source_rev=source_rev, target_rev=target_rev,
        run_id=run_id, **more)


def key(v) -> tuple:
    return (v.source_type, v.source_id, v.target_type, v.target_id, v.judge)


def said(v) -> tuple:
    return (*key(v), v.verdict, v.source_rev, v.target_rev, v.run_id)


def count(store: str) -> int:
    return _raw(store, COUNT_SQL, fetch=True)[0][0]


def test_the_row_has_the_agreed_fields():
    assert [(f.name, f.default) for f in dataclasses.fields(backends.VerdictRow)] == [
        ("source_type", dataclasses.MISSING), ("source_id", dataclasses.MISSING),
        ("target_type", dataclasses.MISSING), ("target_id", dataclasses.MISSING),
        ("judge", dataclasses.MISSING), ("verdict", dataclasses.MISSING),
        ("source_rev", dataclasses.MISSING), ("target_rev", dataclasses.MISSING),
        ("run_id", None), ("id", 0), ("created_at", None), ("answered_by", None)]


def test_both_adapters_declare_the_capability():
    from mcm_engine.adapters.postgres.storage import PostgresStorage
    from mcm_engine.adapters.sqlite.storage import SqliteStorage
    assert Capability.RUMINATE_VERDICTS.value == "ruminate_verdicts"
    assert Capability.RUMINATE_VERDICTS in SqliteStorage.capabilities
    assert Capability.RUMINATE_VERDICTS in PostgresStorage.capabilities
    for name in ("record_verdicts", "list_verdicts"):
        assert callable(getattr(SqliteStorage, name)) and callable(getattr(PostgresStorage, name))
        assert hasattr(backends.StorageBackend, name)


def test_verdicts_are_recorded_and_listed_in_the_order_given(ctx):
    s = ctx.storage
    assert Capability.RUMINATE_VERDICTS in s.capabilities
    assert s.list_verdicts() == []
    assert s.record_verdicts([verdict(7, 3, "yes", source_rev="s1", target_rev="t1"),
                              verdict(8, 3, "no", run_id=None),
                              verdict(7, 4, "unclear")]) == 3
    rows = s.list_verdicts()
    assert [said(v) for v in rows] == [
        ("knowledge", 7, "error", 3, LOCAL, "yes", "s1", "t1", "run-1"),
        ("knowledge", 8, "error", 3, LOCAL, "no", "aaa", "bbb", None),
        ("knowledge", 7, "error", 4, LOCAL, "unclear", "aaa", "bbb", "run-1")]
    ids = [v.id for v in rows]
    assert all(isinstance(i, int) and i > 0 for i in ids) and ids == sorted(set(ids))
    assert all(isinstance(v.created_at, datetime) for v in rows)
    assert all(isinstance(v, backends.VerdictRow) for v in rows)


def test_a_pair_is_not_its_reverse(ctx):
    s = ctx.storage
    a = backends.VerdictRow("knowledge", 5, "knowledge", 6, LOCAL, "no", "x", "y")
    b = backends.VerdictRow("knowledge", 6, "knowledge", 5, LOCAL, "yes", "y", "x")
    assert s.record_verdicts([a, b]) == 2
    assert [(v.source_id, v.target_id, v.verdict) for v in s.list_verdicts()] == [
        (5, 6, "no"), (6, 5, "yes")]


def test_verdicts_are_listed_by_judge(ctx):
    s = ctx.storage
    s.record_verdicts([verdict(1, 2), verdict(1, 3, judge=HOSTED), verdict(2, 3)])
    assert [key(v)[1:4:2] for v in s.list_verdicts(judge=LOCAL)] == [(1, 2), (2, 3)]
    assert [key(v)[1:4:2] for v in s.list_verdicts(judge=HOSTED)] == [(1, 3)]
    assert s.list_verdicts(judge="nobody") == []
    assert len(s.list_verdicts()) == len(s.list_verdicts(judge=None)) == 3


def test_the_same_pair_and_judge_again_replaces_the_verdict_and_adds_no_row(ctx):
    s = ctx.storage
    s.record_verdicts([verdict(1, 2, "no", source_rev="s1", target_rev="t1", run_id="run-1"),
                       verdict(1, 3, "no")])
    first, other = s.list_verdicts()
    _raw(ctx.store, "UPDATE ruminate_verdicts SET created_at = '2001-01-01 00:00:00' "
                    f"WHERE id = {first.id}")
    assert s.list_verdicts()[0].created_at.year == 2001
    assert s.record_verdicts(
        [verdict(1, 2, "yes", source_rev="s2", target_rev="t2", run_id="run-2")]) == 1
    assert count(ctx.store) == 2
    again, untouched = sorted(s.list_verdicts(), key=lambda v: v.source_id * 10 + v.target_id)
    assert said(again) == ("knowledge", 1, "error", 2, LOCAL, "yes", "s2", "t2", "run-2")
    assert again.created_at.year > 2001
    assert untouched == other


def test_the_same_key_twice_in_one_batch_keeps_the_last(ctx):
    s = ctx.storage
    assert s.record_verdicts([verdict(1, 2, "no"), verdict(1, 2, "yes", run_id="run-2")]) == 2
    (only,) = s.list_verdicts()
    assert (only.verdict, only.run_id) == ("yes", "run-2")


def test_the_same_pair_under_another_judge_is_a_second_row(ctx):
    s = ctx.storage
    s.record_verdicts([verdict(1, 2, "no")])
    s.record_verdicts([verdict(1, 2, "yes", judge=HOSTED)])
    assert [(v.judge, v.verdict) for v in s.list_verdicts()] == [(LOCAL, "no"), (HOSTED, "yes")]
    # the other kind of entry with the same id is another pair too
    s.record_verdicts([dataclasses.replace(verdict(1, 2, "unclear"), target_type="negative")])
    assert count(ctx.store) == 3


def test_an_empty_batch_writes_nothing(ctx):
    s = ctx.storage
    assert s.record_verdicts([]) == 0
    assert s.record_verdicts(()) == 0
    assert s.list_verdicts() == [] and count(ctx.store) == 0


def test_a_batch_of_500_lands_in_one_call(ctx):
    s = ctx.storage
    batch = [verdict(n, 9000 + n % 7, "yes" if n % 50 == 0 else "no") for n in range(1, 501)]
    assert s.record_verdicts(batch) == 500
    rows = s.list_verdicts()
    assert len(rows) == 500 == count(ctx.store)
    assert [said(v) for v in rows] == [said(v) for v in batch]
    assert s.record_verdicts(batch) == 500
    assert count(ctx.store) == 500


def test_a_batch_is_one_transaction(ctx):
    s = ctx.storage
    s.record_verdicts([verdict(1, 2, "no")])
    bad = [verdict(1, 2, "yes"), verdict(1, 3, "yes"), verdict(1, 4, None)]  # verdict is NOT NULL
    with pytest.raises(Exception):
        s.record_verdicts(bad)
    assert [(v.target_id, v.verdict) for v in s.list_verdicts()] == [(2, "no")]
    # the store still takes writes after the refusal
    assert s.record_verdicts(bad[:2]) == 2
    assert [(v.target_id, v.verdict) for v in s.list_verdicts()] == [(2, "yes"), (3, "yes")]


def test_sqlite_commits_a_batch_once(tmp_path):
    from mcm_engine.adapters.sqlite.storage import SqliteStorage
    s = SqliteStorage(db_path=str(tmp_path / "x.db"))
    s.ensure_schema()
    seen: list[str] = []
    s._db.conn.set_trace_callback(seen.append)
    s.record_verdicts([verdict(n, 1) for n in range(50)])
    s._db.conn.set_trace_callback(None)
    assert sum(1 for q in seen if q.strip().upper().startswith("COMMIT")) == 1
    assert len(s.list_verdicts()) == 50


def test_a_verdict_names_no_entry_and_outlives_one(ctx):
    s = ctx.storage
    note = s.insert_knowledge(KnowledgeRow(id=0, topic="note", summary="summary"))
    assert s.record_verdicts([
        backends.VerdictRow("knowledge", note, "knowledge", note + 500, LOCAL, "no", "x", "y"),
        backends.VerdictRow("knowledge", note + 500, "knowledge", note, LOCAL, "no", "y", "x")]) == 2
    s.delete_entry("knowledge", note)
    assert len(s.list_verdicts()) == 2


def test_the_table_has_no_key_on_entries_and_one_unique_key(ctx):
    assert "ruminate_verdicts" in _tables(ctx.store)
    good = {"source_type": "'knowledge'", "source_id": "1", "target_type": "'error'",
            "target_id": "2", "judge": "'j'", "verdict": "'no'", "source_rev": "'a'",
            "target_rev": "'b'"}

    def put(values: dict) -> None:
        _raw(ctx.store, f"INSERT INTO ruminate_verdicts ({', '.join(values)}) "
                        f"VALUES ({', '.join(values.values())})")

    put(good)
    with pytest.raises(Exception):
        put(good)
    for col in good:
        with pytest.raises(Exception):
            put({**good, "target_id": "3", col: "NULL"})
    (only,) = ctx.storage.list_verdicts()
    assert (only.run_id, only.judge) == (None, "j") and isinstance(only.created_at, datetime)


@pytest.mark.parametrize("backend", BACKENDS)
def test_a_schema_27_store_migrates_and_keeps_relations_and_origins(backend, tmp_path):
    store = _new_store(backend, tmp_path)
    s = open_context(store).storage
    a, b, c = (s.insert_knowledge(KnowledgeRow(id=0, topic=f"note {i}", summary=f"summary {i}"))
               for i in range(3))
    assert s.insert_relation(RelationRow(id=0, source_type=K, source_id=a, target_type=K,
                                         target_id=b, relation="related", note="by hand"))
    assert s.insert_relation_with_origin(
        RelationRow(id=0, source_type=K, source_id=b, target_type=K, target_id=c,
                    relation="fixes"), "ruminator:local:local-large", "run-1", "aaa", "bbb")
    del s
    # what a store written by schema 27 lacks
    _raw(store, "DROP TABLE IF EXISTS ruminate_verdicts")
    _raw(store, "UPDATE _mcm_versions SET version = 27 WHERE component = 'core'")
    relations, origins = (_raw(store, q, fetch=True) for q in (RELATIONS_SQL, ORIGINS_SQL))
    assert (len(relations), len(origins)) == (2, 1)
    assert "ruminate_verdicts" not in _tables(store)

    s = open_context(store).storage
    assert _raw(store, VERSION_SQL, fetch=True)[0][0] == CORE_VERSION
    assert "ruminate_verdicts" in _tables(store)
    assert _raw(store, RELATIONS_SQL, fetch=True) == relations
    assert _raw(store, ORIGINS_SQL, fetch=True) == origins
    assert [o.run_id for o in s.list_relation_origins()] == ["run-1"]
    assert s.list_verdicts() == []
    assert s.record_verdicts([verdict(a, b)]) == 1
    assert len(s.list_verdicts()) == 1
    # a second start changes nothing
    s = open_context(store).storage
    assert _raw(store, VERSION_SQL, fetch=True)[0][0] == CORE_VERSION
    assert len(s.list_verdicts()) == 1 and _raw(store, RELATIONS_SQL, fetch=True) == relations


@pytest.mark.parametrize("backend", BACKENDS)
def test_a_build_of_schema_27_still_starts_on_the_migrated_store(backend, tmp_path, monkeypatch):
    from mcm_engine import schema
    store = _new_store(backend, tmp_path)
    s = open_context(store).storage
    a, b = (s.insert_knowledge(KnowledgeRow(id=0, topic=f"note {i}", summary=f"summary {i}"))
            for i in range(2))
    s.record_verdicts([verdict(a, b)])
    del s
    monkeypatch.setattr(schema, "CORE_VERSION", 27)
    if backend == "postgres":
        from mcm_engine.adapters.postgres import storage as pg
        monkeypatch.setattr(pg, "CORE_VERSION", 27)
    old = open_context(store).storage
    assert _raw(store, VERSION_SQL, fetch=True)[0][0] == CORE_VERSION
    assert old.insert_relation(RelationRow(id=0, source_type=K, source_id=a, target_type=K,
                                           target_id=b, relation="related"))
    assert len(old.list_outgoing_relations(K, a)) == 1
    assert old.insert_knowledge(KnowledgeRow(id=0, topic="later", summary="written by 27"))
    assert count(store) == 1


def test_a_store_copy_carries_verdicts(tmp_path):
    from mcm_engine.adapters.sqlite.storage import SqliteStorage
    from mcm_engine.migrate import migrate
    src, dst = SqliteStorage(db_path=str(tmp_path / "src.db")), SqliteStorage(
        db_path=str(tmp_path / "dst.db"))
    src.ensure_schema()
    dst.ensure_schema()
    src.record_verdicts([verdict(1, 2, "yes"), verdict(1, 3, "no", judge=HOSTED, run_id=None),
                         verdict(2, 3, "unclear", run_id="run-2")])
    _raw(str(tmp_path / "src.db"),
         "UPDATE ruminate_verdicts SET created_at = '2001-01-01 00:00:00' WHERE source_id = 2")
    migrate(src, dst)
    was, now = src.list_verdicts(), dst.list_verdicts()
    assert [said(v) for v in now] == [said(v) for v in was] and len(now) == 3
    assert [v.created_at for v in now] == [v.created_at for v in was]
    assert now[2].created_at.year == 2001
    # a verdict recorded after the copy is a new row, and a known key still replaces
    dst.record_verdicts([verdict(9, 9), verdict(1, 2, "no")])
    after = dst.list_verdicts()
    assert len(after) == 4 and len({v.id for v in after}) == 4
    assert [v.verdict for v in after if key(v) == key(verdict(1, 2))] == ["no"]


def test_a_store_copy_skips_verdicts_when_one_side_cannot_hold_them(tmp_path):
    from mcm_engine.adapters.sqlite.storage import SqliteStorage
    from mcm_engine.migrate import migrate
    src, dst = SqliteStorage(db_path=str(tmp_path / "src.db")), SqliteStorage(
        db_path=str(tmp_path / "dst.db"))
    src.ensure_schema()
    dst.ensure_schema()
    src.record_verdicts([verdict(1, 2)])
    dst.capabilities = set(dst.capabilities) - {Capability.RUMINATE_VERDICTS}
    migrate(src, dst)
    assert dst.list_verdicts() == []
