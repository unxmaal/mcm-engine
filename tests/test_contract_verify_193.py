"""The last check before the old tables are dropped (#193, from #240): it reads
the raw old row, so a projection that drops or changes a column cannot pass it,
and a store that fails it is left exactly as it was."""
from __future__ import annotations

import dataclasses
import json
import os
import shutil
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from mcm_engine import entries
from mcm_engine.backends import EntityType, ErrorRow, KnowledgeRow, NegativeRow, RuleRow
from mcm_engine.entries import EntriesBackfillError, from_entry, to_entry
from mcm_engine.legacy import unreadable
from mcm_engine.replay_queries import open_context

FIXTURES = Path(__file__).parent / "fixtures"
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


# Row fields added after 4.1: the old table has no such column (#330).
AFTER_4_1 = {"rule": {"project"}}


def _columns(kind: str) -> list[str]:
    return [f.name for f in dataclasses.fields(FULL[kind])
            if f.name != "id" and f.name not in AFTER_4_1.get(kind, ())]


def _raw(row) -> dict:
    d = dataclasses.asdict(row)
    for kind, names in AFTER_4_1.items():
        if FULL[kind] is row:
            d = {k: v for k, v in d.items() if k not in names}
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


def _dsn() -> str:
    dsn = os.environ.get("MCM_TEST_POSTGRES_DSN")
    if not dsn:
        pytest.skip("MCM_TEST_POSTGRES_DSN not set")
    return dsn


class Old:
    """An empty 4.1 store (the fixture with its rows removed) to seed by raw SQL."""

    def __init__(self, backend: str, tmp_path):
        self.backend = backend
        if backend == "sqlite":
            self.store = str(tmp_path / "old.sqlite")
            shutil.copy(FIXTURES / "store_4_1.sqlite", self.store)
        else:
            self.store = _dsn()
            self.run("DROP SCHEMA public CASCADE; CREATE SCHEMA public")
            self.run((FIXTURES / "store_4_1.pg.sql").read_text())
            self.run("SET search_path TO public")
        for t in (*TABLE.values(), "entries", "entry_ids"):
            self.run(f"DELETE FROM {t}")

    def run(self, sql: str, params: tuple = (), *, fetch: bool = False):
        if self.backend == "sqlite":
            with sqlite3.connect(self.store) as conn:
                cur = conn.execute(sql, params)
                return cur.fetchall() if fetch else None
        import psycopg
        with psycopg.connect(self.store, autocommit=True) as conn:
            cur = conn.execute(sql, params or None)
            return cur.fetchall() if fetch else None

    def put(self, kind: str, values: dict) -> None:
        if self.backend == "sqlite":
            values, mark = _sqlite_text(values), "?"
        else:
            values = _pg_binds({k: (v.replace(tzinfo=timezone.utc) if isinstance(v, datetime) else v)
                                for k, v in values.items()})
            mark = "%s"
        cols = ", ".join(values)
        self.run(f"INSERT INTO {TABLE[kind]} ({cols}) VALUES ({', '.join([mark] * len(values))})",
                 tuple(values.values()))

    def put_full(self) -> None:
        for kind, row in FULL.items():
            self.put(kind, _raw(row))

    def count(self, table: str) -> int:
        return self.run(f"SELECT COUNT(*) FROM {table}", fetch=True)[0][0]

    def has_old_tables(self) -> bool:
        if self.backend == "sqlite":
            rows = self.run("SELECT name FROM sqlite_master WHERE type = 'table'", fetch=True)
        else:
            rows = self.run("SELECT table_name FROM information_schema.tables "
                            "WHERE table_schema = 'public' AND table_type = 'BASE TABLE'", fetch=True)
        return set(TABLE.values()) <= {r[0] for r in rows}


@pytest.fixture(params=["sqlite", "postgres"])
def old(request, tmp_path):
    return Old(request.param, tmp_path)


@pytest.fixture
def old_sqlite(tmp_path):
    return Old("sqlite", tmp_path)


def _naive(row):
    return dataclasses.replace(row, **{
        f.name: getattr(row, f.name).astimezone(timezone.utc).replace(tzinfo=None)
        for f in dataclasses.fields(row)
        if isinstance(getattr(row, f.name), datetime) and getattr(row, f.name).tzinfo is not None})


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
        if f.default is not dataclasses.MISSING and f.name not in AFTER_4_1.get(kind, ()):
            assert getattr(row, f.name) != f.default, f.name
    assert from_entry(to_entry(EntityType(kind), row)) == row
    for name in AFTER_4_1.get(kind, ()):
        newer = dataclasses.replace(row, **{name: "set"})
        assert from_entry(to_entry(EntityType(kind), newer)) == newer


def test_a_full_row_of_every_kind_comes_back_after_the_drop(old):
    old.put_full()
    c = open_context(old.store)
    assert not old.has_old_tables()
    for kind, row in FULL.items():
        if hasattr(row, "superseded_by"):  # #9 does not exist, so #272 clears the pointer
            row = dataclasses.replace(row, superseded_by=None)
        assert _naive(from_entry(c.storage.find_entry(kind, 7))) == row, kind
    assert sum("superseded_by 9" in r for r in c.storage.integrity_report.repairs) == 2
    # the old-shape views read the same rows
    assert old.run("SELECT title, keywords, archived, importance, correct_count FROM rules",
                   fetch=True) == [("title", "k1,k2", True if old.backend == "postgres" else 1, 2, 4)]
    assert old.run("SELECT topic, kind, rationale FROM knowledge", fetch=True) == [
        ("topic", "decision", "because")]
    assert old.run("SELECT category, severity FROM negative_knowledge", fetch=True) == [("build", "high")]
    assert old.run("SELECT pattern, fix FROM errors", fetch=True) == [("boom", "fix")]


@pytest.mark.parametrize("kind,column", [(k, c) for k in FULL for c in _columns(k)])
def test_a_projection_that_changes_one_column_fails_the_last_check(old, monkeypatch, kind, column):
    old.put_full()
    _projection_that_changes(monkeypatch, kind, column)
    name = "refs_json" if column == "references" else column
    with pytest.raises(EntriesBackfillError, match=rf"{kind} #7: .*\b{name}\b"):
        open_context(old.store)
    assert old.has_old_tables() and old.count("entries") == 0
    assert [old.count(t) for t in TABLE.values()] == [1, 1, 1, 1]


def test_a_row_the_copy_skipped_fails_the_count_check(old, monkeypatch):
    old.put_full()
    from mcm_engine import legacy
    real = legacy.to_entry
    seen = []

    def skip_errors(et, row):
        seen.append(et)
        return real(et, row)

    monkeypatch.setattr(legacy, "to_entry", skip_errors)
    if old.backend == "sqlite":
        from mcm_engine.adapters.sqlite.storage import SqliteStorage as S
    else:
        from mcm_engine.adapters.postgres.storage import PostgresStorage as S
    real_insert = S.insert_entry
    monkeypatch.setattr(S, "insert_entry", lambda self, e, **k: (
        None if e.kind == "error" else real_insert(self, e, **k)))
    with pytest.raises(EntriesBackfillError, match="error: legacy rows 1 != entries rows 0"):
        open_context(old.store)
    assert old.has_old_tables() and old.count("entries") == 0 and seen


@pytest.mark.parametrize("rid", [0, -3])
def test_an_old_row_with_a_zero_or_negative_id_is_kept(old_sqlite, rid):
    old_sqlite.put("knowledge", {"id": rid, "topic": "odd id", "summary": "s"})
    c = open_context(old_sqlite.store)
    assert c.storage.find_entry("knowledge", rid).title == "odd id"
    assert c.storage.insert_knowledge(KnowledgeRow(id=0, topic="next", summary="s")) == max(rid, 0) + 1


def test_each_id_sequence_continues_past_the_old_rows(old):
    old.put_full()
    s = open_context(old.store).storage
    assert s.insert_knowledge(KnowledgeRow(id=0, topic="t", summary="s")) == 8
    assert s.insert_negative(NegativeRow(id=0, category="c", what_failed="w")) == 8
    assert s.insert_error(ErrorRow(id=0, pattern="p")) == 8
    assert s.insert_rule(RuleRow(id=0, title="t", keywords="k")) == 8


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


def test_awkward_old_values_come_back_or_are_listed(old_sqlite):
    for kind, rows in AWKWARD.items():
        for values in rows:
            old_sqlite.put(kind, values)
    before = open_context(old_sqlite.store, ensure=False)
    with before.storage.transaction():
        assert unreadable(before.storage.old_tables()) == [
            "knowledge #4: created_at", "knowledge #5: refs_json",
            "knowledge #6: refs_json, created_at", "rule #6: archived_at",
        ]
    before.storage._db.close()
    s = open_context(old_sqlite.store).storage
    assert not old_sqlite.has_old_tables()
    back = from_entry(s.find_entry("knowledge", 2))
    assert (back.rationale, back.alternatives, back.detail, back.references) == ("", "", "", [])
    assert from_entry(s.find_entry("rule", 2)).file_path == ""
    assert s.count_entries("knowledge") == 6 and s.count_entries("rule") == 5


def test_entries_timestamps_keep_the_old_text_shape(old_sqlite):
    old_sqlite.put_full()
    cols = "created_at, updated_at, last_hit_at, valid_until"
    legacy = old_sqlite.run(f"SELECT {cols} FROM knowledge WHERE id = 7", fetch=True)
    open_context(old_sqlite.store)
    assert old_sqlite.run(
        f"SELECT {cols} FROM entries WHERE kind = 'knowledge' AND id = 7", fetch=True) == legacy


def test_entries_timestamps_written_in_the_t_shape_are_rewritten_at_start(old_sqlite):
    old_sqlite.put_full()
    open_context(old_sqlite.store)
    old_sqlite.run("UPDATE entries SET created_at = replace(created_at, ' ', 'T')")
    open_context(old_sqlite.store)
    assert old_sqlite.run("SELECT COUNT(*) FROM entries WHERE created_at LIKE '%T%'",
                          fetch=True)[0][0] == 0
