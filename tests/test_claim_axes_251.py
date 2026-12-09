"""Issue #251: the claim axes on knowledge (subject_keys, governance_tags,
scope, provenance) are carried in entries and come back, on both backends."""
from __future__ import annotations

import os

import pytest

from mcm_engine.adapters.sqlite.storage import SqliteStorage
from mcm_engine.backends import EntityType, KnowledgeRow
from mcm_engine.db import KnowledgeDB
from mcm_engine.entries import UNCARRIED_COLUMNS, divergence, from_entry, unreadable
from mcm_engine.migrate import migrate
from mcm_engine.schema import CORE_VERSION, migrate_core

AXES = {
    "subject_keys": ["python", "uv"],
    "governance_tags": ["internal", "pii-free"],
    "scope": "team",
    "provenance": [{"source": "sieve", "ref": "msg-1"}, {"source": "human"}],
}
BODY = {"claim": "use uv for all python", "topic": "uv", **AXES}


def _sqlite(tmp_path, name="k.db"):
    s = SqliteStorage(db_path=str(tmp_path / name))
    s.ensure_schema()
    return s


def _pg():
    dsn = os.environ.get("MCM_TEST_POSTGRES_DSN")
    if not dsn:
        pytest.skip("MCM_TEST_POSTGRES_DSN not set")
    import psycopg
    from mcm_engine.adapters.postgres.storage import PostgresStorage
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public")
    s = PostgresStorage(dsn=dsn)
    s.ensure_schema()
    return s


@pytest.fixture(params=["sqlite", "postgres"])
def storage(request, tmp_path):
    return _sqlite(tmp_path) if request.param == "sqlite" else _pg()


class _Server:
    def __init__(self, storage):
        self.ctx = type("Ctx", (), {"storage": storage})()

        class _Mcp:
            def sse_app(self):
                from starlette.applications import Starlette
                return Starlette()

            streamable_http_app = sse_app

        self.mcp = _Mcp()


def _client(storage):
    from starlette.testclient import TestClient

    from mcm_engine.transport import build_asgi_app
    return TestClient(build_asgi_app(_Server(storage), transport="sse"))


def test_nothing_is_left_uncarried():
    assert not any(UNCARRIED_COLUMNS.values())


@pytest.mark.parametrize("axis", sorted(AXES))
def test_each_axis_comes_back_from_the_row_and_from_entries(storage, axis):
    kid = storage.insert_knowledge(KnowledgeRow(id=0, topic="t", summary="s", **{axis: AXES[axis]}))
    row = storage.find_by_id(EntityType.KNOWLEDGE, kid)
    assert getattr(row, axis) == AXES[axis]
    entry = storage.find_entry("knowledge", kid)
    assert entry.facets[axis] == AXES[axis]
    assert from_entry(entry) == row
    others = [a for a in AXES if a != axis]
    assert all(getattr(row, a) is None and a not in entry.facets for a in others)
    assert divergence(storage) == [] and unreadable(storage) == []


def test_an_empty_list_is_kept_apart_from_no_value(storage):
    kid = storage.insert_knowledge(KnowledgeRow(id=0, topic="t", summary="s",
                                                subject_keys=[], provenance=[]))
    row = storage.find_by_id(EntityType.KNOWLEDGE, kid)
    assert (row.subject_keys, row.provenance, row.governance_tags) == ([], [], None)
    assert from_entry(storage.find_entry("knowledge", kid)) == row
    assert divergence(storage) == []


def test_a_posted_claim_keeps_its_axes(storage, monkeypatch):
    monkeypatch.delenv("MCM_AUTH_REQUIRED", raising=False)
    resp = _client(storage).post("/v1/claims", json={**BODY, "status": "superseded"})
    assert resp.status_code == 201, resp.text
    kid = resp.json()["id"]
    row = storage.find_by_id(EntityType.KNOWLEDGE, kid)
    assert {a: getattr(row, a) for a in AXES} == AXES
    assert (row.topic, row.summary, row.status) == ("uv", "use uv for all python", "superseded")
    entry = storage.find_entry("knowledge", kid)
    assert {a: entry.facets[a] for a in AXES} == AXES
    assert divergence(storage) == []


def test_a_claim_with_no_axes_stores_empty_lists(storage, monkeypatch):
    monkeypatch.delenv("MCM_AUTH_REQUIRED", raising=False)
    kid = _client(storage).post("/v1/claims", json={"claim": "bare"}).json()["id"]
    row = storage.find_by_id(EntityType.KNOWLEDGE, kid)
    assert (row.subject_keys, row.governance_tags, row.scope, row.provenance) == ([], [], None, [])
    assert divergence(storage) == []


def test_the_axes_do_not_change_what_search_indexes(storage):
    kid = storage.insert_knowledge(KnowledgeRow(id=0, topic="t", summary="s", **AXES))
    plain = storage.insert_knowledge(KnowledgeRow(id=0, topic="t2", summary="s2"))
    text = storage.entries_facets_text("knowledge")
    assert text[kid] == text[plain]


def test_a_rebuilt_entries_copy_holds_the_axes(storage):
    """The backfill, from the legacy row alone, reproduces the axes."""
    from mcm_engine.entries import backfill
    kid = storage.insert_knowledge(KnowledgeRow(id=0, topic="t", summary="s", **AXES))
    storage.delete_entry("knowledge", kid)
    assert divergence(storage) != []
    backfill(storage)
    assert storage.find_entry("knowledge", kid).facets == AXES
    assert divergence(storage) == []


@pytest.mark.parametrize("dest_kind", ["sqlite", "postgres"])
def test_migrate_carries_the_axes(tmp_path, dest_kind):
    src = _sqlite(tmp_path, "src.db")
    kid = src.insert_knowledge(KnowledgeRow(id=0, topic="t", summary="s", **AXES))
    dst = _sqlite(tmp_path, "dst.db") if dest_kind == "sqlite" else _pg()
    migrate(src, dst)
    row = dst.find_by_id(EntityType.KNOWLEDGE, kid)
    assert {a: getattr(row, a) for a in AXES} == AXES
    assert divergence(dst) == []


def test_postgres_to_sqlite_migrate_carries_the_axes(tmp_path):
    src = _pg()
    kid = src.insert_knowledge(KnowledgeRow(id=0, topic="t", summary="s", **AXES))
    dst = _sqlite(tmp_path, "dst.db")
    migrate(src, dst)
    row = dst.find_by_id(EntityType.KNOWLEDGE, kid)
    assert {a: getattr(row, a) for a in AXES} == AXES
    assert divergence(dst) == []


def test_v20_to_v21_adds_the_columns_to_an_old_sqlite_store(tmp_path):
    path = str(tmp_path / "old.db")
    s = SqliteStorage(db_path=path)
    s.ensure_schema()
    kid = s.insert_knowledge(KnowledgeRow(id=0, topic="old", summary="row"))
    for col in AXES:
        s._db.execute_write(f"ALTER TABLE knowledge DROP COLUMN {col}")
    s._db.execute_write("UPDATE _mcm_versions SET version = 20 WHERE component = 'core'")
    s._db.commit()
    s._db.close()

    db = KnowledgeDB(path)
    assert not set(AXES) & {r["name"] for r in db.execute("PRAGMA table_info(knowledge)").fetchall()}
    migrate_core(db)
    assert set(AXES) <= {r["name"] for r in db.execute("PRAGMA table_info(knowledge)").fetchall()}
    assert db.execute("SELECT version FROM _mcm_versions WHERE component='core'").fetchone()[0] == CORE_VERSION
    db.close()

    again = SqliteStorage(db_path=path)
    again.ensure_schema()
    row = again.find_by_id(EntityType.KNOWLEDGE, kid)
    assert (row.topic, row.subject_keys, row.scope) == ("old", None, None)
    assert divergence(again) == []
