"""#240: the entries verify reads the raw legacy row, so a projection that
drops or changes a column cannot pass it."""
from __future__ import annotations

import dataclasses
import json
import os
from datetime import datetime, timedelta, timezone

import pytest

from mcm_engine import entries
from mcm_engine.adapters.sqlite.storage import SqliteStorage
from mcm_engine.backends import EntityType, ErrorRow, KnowledgeRow, NegativeRow, RuleRow
from mcm_engine.entries import (
    EntriesBackfillError,
    divergence,
    from_entry,
    lossy_columns,
    to_entry,
    unreadable,
)

PG_DSN = os.environ.get("MCM_TEST_POSTGRES_DSN", "postgresql://mcm:mcm@127.0.0.1:55432/mcm_test")
TABLE = {"knowledge": "knowledge", "negative": "negative_knowledge", "error": "errors", "rule": "rules"}
T = datetime(2026, 10, 1, 12, 0, 0)

FULL = {
    "knowledge": KnowledgeRow(
        id=7, topic="topic", summary="summary", kind="decision", detail="detail", tags="a,b",
        project="proj", rationale="because", alternatives="other ways",
        references=[{"type": "file", "target": "x.py:1"}], hit_count=3,
        last_hit_at=T + timedelta(days=1), reinforcement_count=2, pinned=True, created_at=T,
        updated_at=T + timedelta(days=2), source_classification="internal", status="superseded",
        superseded_by=9, valid_until=T + timedelta(days=90),
        subject_keys=["python", "uv"], governance_tags=["internal"], scope="team",
        provenance=[{"source": "sieve", "ref": "msg-1"}]),
    "negative": NegativeRow(
        id=7, category="build", what_failed="what", why_failed="why", correct_approach="fix",
        severity="high", project="proj", pinned=True, created_at=T, source_classification="internal"),
    "error": ErrorRow(
        id=7, pattern="boom", context="ctx", root_cause="cause", fix="fix", tags="a,b",
        project="proj", pinned=True, created_at=T, source_classification="internal"),
    "rule": RuleRow(
        id=7, title="title", keywords="k1,k2", file_path="rules/x.md", description="desc",
        category="testing", hit_count=5, last_hit_at=T + timedelta(days=1), reinforcement_count=2,
        pinned=True, content_hash="abc", archived=True, archived_at=T + timedelta(days=3),
        created_at=T, updated_at=T + timedelta(days=2), content="# body", created_by="eric",
        updated_by="claude", correct_count=4, incorrect_count=1, valid_until=T + timedelta(days=90),
        superseded_by=9, status="superseded", importance=2, scope="universal", kind="directive",
        source_classification="internal"),
}


def _columns(kind: str) -> list[str]:
    return [f.name for f in dataclasses.fields(FULL[kind]) if f.name != "id"]


def _raw(row) -> dict:
    d = dataclasses.asdict(row)
    if "references" in d:
        d["refs_json"] = json.dumps(d.pop("references"))
    return d


def _put(execute, mark: str, table: str, values: dict) -> None:
    cols = ", ".join(values)
    execute(f"INSERT INTO {table} ({cols}) VALUES ({', '.join([mark] * len(values))})",
            tuple(values.values()))


def _sqlite_text(values: dict) -> dict:
    return {k: (v.isoformat(sep=" ") if isinstance(v, datetime) else int(v) if isinstance(v, bool)
                else json.dumps(v) if isinstance(v, (list, dict)) else v)
            for k, v in values.items()}


def _pg_binds(values: dict) -> dict:
    """provenance is jsonb: bind it as JSON text. The key lists are arrays."""
    return {k: (json.dumps(v) if k == "provenance" and v is not None else v)
            for k, v in values.items()}


@pytest.fixture
def store(tmp_path):
    s = SqliteStorage(db_path=str(tmp_path / "k.db"))
    s.ensure_schema()
    return s


def _seed(store, kind: str, values: dict) -> None:
    _put(store._db.execute_write, "?", TABLE[kind], _sqlite_text(values))
    store._db.commit()


def _empty_entries(store) -> None:
    store._db.execute_write("DELETE FROM entries")
    store._db.execute_write("DELETE FROM entry_ids")
    store._db.commit()


def _legacy_only(store) -> None:
    for kind, row in FULL.items():
        _seed(store, kind, _raw(row))
    _empty_entries(store)


def _changed(v):
    if isinstance(v, bool):
        return not v
    if isinstance(v, int):
        return v + 1
    if isinstance(v, datetime):
        return v + timedelta(days=1)
    if isinstance(v, list):
        return v + [{"type": "file", "target": "y.py:2"}]
    return v + "x"


def _projection_that_changes(monkeypatch, kind: str, column: str) -> None:
    real = entries._TO_ENTRY[kind]
    monkeypatch.setitem(
        entries._TO_ENTRY, kind,
        lambda r: real(dataclasses.replace(r, **{column: _changed(getattr(r, column))})))


@pytest.mark.parametrize("kind", list(FULL))
def test_every_field_of_a_row_is_set_and_survives_the_projection(kind):
    row = FULL[kind]
    for f in dataclasses.fields(row):
        if f.default is not dataclasses.MISSING:
            assert getattr(row, f.name) != f.default, f.name
    assert from_entry(to_entry(EntityType(kind), row)) == row


@pytest.mark.parametrize("kind,column", [(k, c) for k in FULL for c in _columns(k)])
def test_a_projection_that_changes_one_column_fails_the_backfill(store, monkeypatch, kind, column):
    _legacy_only(store)
    _projection_that_changes(monkeypatch, kind, column)
    name = "refs_json" if column == "references" else column
    with pytest.raises(EntriesBackfillError, match=rf"{kind} #7: .*\b{name}\b"):
        store.backfill_entries()


def test_a_full_row_of_every_kind_backfills_and_comes_back(store):
    _legacy_only(store)
    store.ensure_schema()
    assert divergence(store) == []
    for kind, row in FULL.items():
        assert from_entry(store.find_entry(kind, 7)) == row


def test_a_failed_backfill_leaves_nothing_behind(store, monkeypatch):
    _legacy_only(store)
    _projection_that_changes(monkeypatch, "rule", "content")
    with pytest.raises(EntriesBackfillError):
        store.backfill_entries()
    assert store.count_entries() == 0
    assert store._db.execute("SELECT COUNT(*) FROM entry_ids").fetchone()[0] == 0


def test_ensure_schema_runs_the_verified_backfill(tmp_path, monkeypatch):
    path = str(tmp_path / "k.db")
    s = SqliteStorage(db_path=path)
    s.ensure_schema()
    _legacy_only(s)
    s._db.close()
    _projection_that_changes(monkeypatch, "error", "fix")
    with pytest.raises(EntriesBackfillError):
        SqliteStorage(db_path=path).ensure_schema()


def test_a_row_the_copy_skipped_fails_the_count_check(store, monkeypatch):
    _legacy_only(store)
    _seed(store, "error", {"id": 8, "pattern": "second"})
    real = store.insert_entry
    monkeypatch.setattr(
        store, "insert_entry",
        lambda e, **kw: None if (e.kind, e.id) == ("error", 8) else real(e, **kw))
    with pytest.raises(EntriesBackfillError, match="error: legacy rows 2 != entries rows 1"):
        store.backfill_entries()


def test_the_backfill_seeds_each_id_sequence_past_the_legacy_rows(store):
    _legacy_only(store)
    _seed(store, "negative", {"id": 41, "category": "c", "what_failed": "w"})
    store.backfill_entries()
    assert store.next_entry_id("negative") == 42
    assert store.next_entry_id("knowledge") == 8


@pytest.mark.parametrize("rid", [0, -3])
def test_a_legacy_row_with_a_zero_or_negative_id_backfills(store, rid):
    _seed(store, "knowledge", {"id": rid, "topic": "odd id", "summary": "s"})
    _empty_entries(store)
    store.ensure_schema()
    assert store.find_entry("knowledge", rid).title == "odd id"
    assert divergence(store) == []


AWKWARD = {
    "knowledge": [
        {"id": 2, "topic": "empties", "kind": "", "summary": "", "detail": "", "tags": "", "project": "",
         "rationale": "", "alternatives": "", "refs_json": "[]", "source_classification": "", "status": ""},
        {"id": 3, "topic": "nulls é中\U0001F600", "summary": "s", "hit_count": None,
         "reinforcement_count": None, "pinned": None, "created_at": None, "updated_at": None},
        {"id": 4, "topic": "timestamps", "summary": "s", "last_hit_at": "2026-10-01T12:00:00Z",
         "created_at": "garbage", "updated_at": "2026-10-01 12:00:00.123456", "valid_until": "2026-12-31"},
        {"id": 5, "topic": "bad refs", "summary": "s", "refs_json": "{bad json", "pinned": 2,
         "valid_until": "2027-01-01 00:00:00+02:00"},
        {"id": 6, "topic": "refs dict", "summary": "s", "refs_json": '{"a":1}', "created_at": "1759320000"},
        {"id": 9000000000, "topic": "big id", "summary": "s"},
    ],
    "negative": [
        {"id": 2, "category": "cat", "what_failed": "what", "why_failed": "", "correct_approach": "",
         "severity": "", "project": "", "source_classification": ""},
        {"id": 3, "category": "", "what_failed": "", "severity": None, "pinned": None},
        {"id": 5, "category": "cat", "what_failed": "what", "severity": "NORMAL"},
    ],
    "error": [
        {"id": 2, "pattern": "", "context": "", "root_cause": "", "fix": "", "tags": "", "project": "",
         "source_classification": ""},
        {"id": 3, "pattern": "pat", "pinned": None},
    ],
    "rule": [
        {"id": 2, "title": "empties", "keywords": "", "file_path": "", "description": "", "category": "",
         "content_hash": "", "content": "", "created_by": "", "updated_by": "", "status": "", "scope": "",
         "kind": "", "source_classification": ""},
        {"id": 3, "title": "nulls", "keywords": "k", "hit_count": None, "reinforcement_count": None,
         "pinned": None, "archived": None, "created_at": None, "updated_at": None, "correct_count": None,
         "incorrect_count": None, "status": None, "importance": None, "scope": None, "kind": None},
        {"id": 4, "title": "archived no date", "keywords": "k", "archived": 1},
        {"id": 5, "title": "date no archived", "keywords": "k", "archived_at": "2026-11-01 00:00:00",
         "importance": -1, "correct_count": -3},
        {"id": 6, "title": "archived bad date", "keywords": "k", "archived": 1, "archived_at": "not a date"},
    ],
}


def test_awkward_legacy_values_come_back_or_are_listed(tmp_path):
    s = SqliteStorage(db_path=str(tmp_path / "k.db"))
    s.ensure_schema()
    for kind, rows in AWKWARD.items():
        for values in rows:
            _put(s._db.execute_write, "?", TABLE[kind], values)
    s._db.commit()
    _empty_entries(s)
    s.ensure_schema()
    assert divergence(s) == []
    for et in EntityType:
        for raw in s.iter_legacy_raw(et):
            assert lossy_columns(et, raw, s.find_entry(et.value, raw["id"])) == [], (et.value, raw["id"])
    back = from_entry(s.find_entry("knowledge", 2))
    assert (back.rationale, back.alternatives, back.detail, back.references) == ("", "", "", [])
    assert from_entry(s.find_entry("rule", 2)).file_path == ""
    assert unreadable(s) == [
        "knowledge #4: created_at", "knowledge #5: refs_json",
        "knowledge #6: refs_json, created_at", "rule #6: archived_at",
    ]


def test_divergence_reports_a_stale_facets_text(store):
    rid = store.insert_rule(RuleRow(id=0, title="R", keywords="k", category="testing"))
    store._db.execute_write(
        "UPDATE entries SET facets_text = 'something else' WHERE kind = 'rule' AND id = ?", (rid,))
    store._db.commit()
    assert divergence(store) == [f"rule #{rid}: facets_text is stale"]


def test_divergence_reports_a_column_the_projection_does_not_keep(store, monkeypatch):
    _projection_that_changes(monkeypatch, "negative", "why_failed")
    nid = store.insert_negative(NegativeRow(id=0, category="c", what_failed="w", why_failed="y"))
    assert divergence(store) == [f"negative #{nid}: entries does not keep why_failed"]


def test_entries_timestamps_keep_the_legacy_text_shape(store):
    _legacy_only(store)
    store.ensure_schema()
    cols = ("created_at", "updated_at", "last_hit_at", "valid_until")
    legacy = store._db.execute(f"SELECT {', '.join(cols)} FROM knowledge WHERE id = 7").fetchone()
    unified = store._db.execute(
        f"SELECT {', '.join(cols)} FROM entries WHERE kind = 'knowledge' AND id = 7").fetchone()
    assert tuple(unified) == tuple(legacy)


def test_entries_timestamps_written_in_the_old_shape_are_rewritten_at_boot(store):
    _legacy_only(store)
    store.ensure_schema()
    store._db.execute_write("UPDATE entries SET created_at = replace(created_at, ' ', 'T')")
    store._db.commit()
    store.ensure_schema()
    assert store._db.execute(
        "SELECT COUNT(*) FROM entries WHERE created_at LIKE '%T%'").fetchone()[0] == 0
    assert divergence(store) == []


def _pg():
    try:
        import psycopg
        psycopg.connect(PG_DSN, connect_timeout=2).close()
    except Exception:
        pytest.skip(f"no postgres at {PG_DSN}")
    from mcm_engine.adapters.postgres.storage import PostgresStorage
    storage = PostgresStorage(dsn=PG_DSN)
    storage.ensure_schema()
    storage.truncate_all()
    return storage


def _pg_legacy_only(storage) -> None:
    import psycopg
    with psycopg.connect(PG_DSN, autocommit=True) as conn:
        for kind, row in FULL.items():
            values = {k: (v.replace(tzinfo=timezone.utc) if isinstance(v, datetime) else v)
                      for k, v in _raw(row).items()}
            _put(conn.execute, "%s", TABLE[kind], _pg_binds(values))
        conn.execute("DELETE FROM entries")
        conn.execute("DELETE FROM entry_ids")


def test_postgres_a_full_row_of_every_kind_backfills_and_comes_back():
    storage = _pg()
    try:
        _pg_legacy_only(storage)
        storage.ensure_schema()
        assert divergence(storage) == []
        assert unreadable(storage) == []
        for et in EntityType:
            raws = list(storage.iter_legacy_raw(et))
            assert [r["id"] for r in raws] == [7]
            assert lossy_columns(et, raws[0], storage.find_entry(et.value, 7)) == []
    finally:
        storage.close()


@pytest.mark.parametrize("kind,column", [
    ("knowledge", "alternatives"), ("negative", "source_classification"),
    ("rule", "valid_until"), ("rule", "superseded_by"), ("error", "fix")])
def test_postgres_a_projection_that_changes_one_column_fails_the_backfill(monkeypatch, kind, column):
    storage = _pg()
    try:
        _pg_legacy_only(storage)
        _projection_that_changes(monkeypatch, kind, column)
        with pytest.raises(EntriesBackfillError, match=rf"{kind} #7: .*\b{column}\b"):
            storage.backfill_entries()
        assert storage.count_entries() == 0
    finally:
        storage.close()


def test_postgres_divergence_reports_a_claim_axis_entries_does_not_hold():
    """#251: the axes are carried, so a value entries lacks is a difference."""
    storage = _pg()
    import psycopg
    try:
        kid = storage.insert_knowledge(KnowledgeRow(id=0, topic="claim", summary="s"))
        assert divergence(storage) == []
        with psycopg.connect(PG_DSN, autocommit=True) as conn:
            conn.execute("UPDATE knowledge SET subject_keys = %s WHERE id = %s", (["python"], kid))
        assert divergence(storage) == [f"knowledge #{kid}: entries row differs"]
    finally:
        storage.close()


def test_postgres_no_writer_can_change_a_legacy_table_during_the_backfill(monkeypatch):
    storage = _pg()
    import psycopg
    from mcm_engine.adapters.postgres import storage as pg_storage
    seen = []

    def backfill_while_another_session_writes(s):
        with psycopg.connect(PG_DSN, autocommit=True) as other:
            other.execute("SET lock_timeout = '300ms'")
            for table in TABLE.values():
                try:
                    other.execute(f"UPDATE {table} SET project = project")
                    seen.append(f"{table}: written")
                except psycopg.errors.LockNotAvailable:
                    seen.append(f"{table}: locked")
        return {}

    try:
        monkeypatch.setattr(pg_storage, "_backfill_entries", backfill_while_another_session_writes)
        storage.backfill_entries()
        assert seen == [f"{t}: locked" for t in TABLE.values()]
    finally:
        storage.close()
