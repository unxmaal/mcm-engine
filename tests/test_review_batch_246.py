"""Issue #246: the smaller defects of the October review."""
from __future__ import annotations

import os
from datetime import datetime

import pytest

from mcm_engine.adapters.sqlite.storage import SqliteStorage
from mcm_engine.backends import EntityType, ErrorRow, KnowledgeRow, NegativeRow, RuleRow
from mcm_engine.entries import ENTRY_COLUMNS, to_entry
from mcm_engine.migrate import MigrationError, _comparable, migrate

T = datetime(2026, 3, 4, 5, 6, 7)
ROWS = {
    EntityType.KNOWLEDGE: KnowledgeRow(
        id=7, topic="t", summary="s", kind="decision", detail="d", tags="a,b", project="p",
        rationale="r", alternatives="alt", references=[{"type": "file", "target": "x.py:1"}],
        source_classification="internal", valid_until=T),
    EntityType.NEGATIVE: NegativeRow(
        id=8, category="c", what_failed="w", why_failed="y", correct_approach="f",
        severity="high", project="p", source_classification="internal"),
    EntityType.ERROR: ErrorRow(
        id=9, pattern="boom", context="c", root_cause="rc", fix="f", tags="t", project="p",
        source_classification="internal"),
    EntityType.RULE: RuleRow(
        id=10, title="rule", keywords="k", file_path="a/b.md", description="d", category="cat",
        content="body", source_classification="internal"),
}
def _sqlite(tmp_path, name):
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


def _full_source(tmp_path):
    """A SQLite store whose entries hold a non-default value in every column."""
    src = _sqlite(tmp_path, "src.db")
    filled = {}
    for et, row in ROWS.items():
        e = to_entry(et, row)
        e.subkind, e.summary, e.body = e.subkind or "sub", e.summary or "sum", e.body or "body"
        e.tags, e.project = e.tags or "tag", e.project or "proj"
        e.pinned, e.status, e.superseded_by = True, "superseded", row.id
        e.hit_count = e.reinforcement_count = 13
        e.created_at = e.updated_at = e.last_hit_at = e.valid_until = T
        e.facets = dict(e.facets, only_in_entries="kept", correct_count=13)
        src.insert_entry(e, keep_id=True)
        got = src.find_entry(et.value, row.id)
        empty = sorted(c for c in ENTRY_COLUMNS if getattr(got, c) in (None, "", 0, False, {}))
        assert not empty, (et.value, empty)
        filled[et] = got
    return src, filled


@pytest.mark.parametrize("dest_kind", ["sqlite", "postgres"])
def test_migrate_keeps_every_column(tmp_path, dest_kind):
    src, filled = _full_source(tmp_path)
    dst = _sqlite(tmp_path, "dst.db") if dest_kind == "sqlite" else _pg()
    report = migrate(src, dst)
    assert (report.knowledge, report.negative, report.errors, report.rules) == (1, 1, 1, 1)
    for et, want in filled.items():
        assert _comparable(dst.find_entry(et.value, want.id)) == _comparable(want), et.value
    # the next id of each kind is past the copied one
    assert dst.insert_rule(RuleRow(id=0, title="n", keywords="k")) == 11


def test_migrate_fails_when_the_destination_drops_a_column(tmp_path, monkeypatch):
    import dataclasses
    src, _ = _full_source(tmp_path)
    dst = _sqlite(tmp_path, "dst.db")
    real = SqliteStorage.insert_entry
    monkeypatch.setattr(SqliteStorage, "insert_entry", lambda self, e, **k: real(
        self, dataclasses.replace(e, pinned=False), **k))
    with pytest.raises(MigrationError, match="knowledge #7: the destination does not keep pinned"):
        migrate(src, dst)


@pytest.mark.parametrize("unified", [False, True])
def test_or_fallback_snippet_has_clean_markers_on_postgres(unified):
    """The natural-mode OR fallback builds its own highlight (#197 covered
    only the strict query)."""
    s = _pg()
    from mcm_engine.adapters.postgres.search import PostgresSearch
    search = PostgresSearch(os.environ["MCM_TEST_POSTGRES_DSN"], query_mode="natural")
    s.insert_knowledge(KnowledgeRow(id=0, topic="A", summary="the dual-write mirror kept up"))
    loose = "dual zzqqnothing"
    hits = (search.search_entries(loose, kinds={"knowledge"}, limit=5) if unified
            else search.search_entries(loose))
    assert hits, "the OR fallback returned nothing"
    assert "dual-write" in hits[0].snippet and ",dual," not in hits[0].snippet
    assert search.search_entries(loose, fallback=False) == []


def test_postgres_stamps_its_version_only_after_the_last_check(monkeypatch):
    dsn = os.environ.get("MCM_TEST_POSTGRES_DSN")
    if not dsn:
        pytest.skip("MCM_TEST_POSTGRES_DSN not set")
    import psycopg
    from pathlib import Path
    from mcm_engine.adapters.postgres import storage as pg_storage
    from mcm_engine.entries import EntriesBackfillError

    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public")
        conn.execute((Path(__file__).parent / "fixtures" / "store_4_1.pg.sql").read_text())
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute("DELETE FROM _mcm_versions")

    def refuse(storage, old):
        raise EntriesBackfillError("entries did not verify")

    monkeypatch.setattr(pg_storage, "_contract", refuse)
    s = pg_storage.PostgresStorage(dsn=dsn)
    with pytest.raises(EntriesBackfillError):
        s.ensure_schema()
    with psycopg.connect(dsn) as conn:
        assert conn.execute("SELECT count(*) FROM _mcm_versions").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM rules").fetchone()[0] == 4
    monkeypatch.undo()
    s.ensure_schema()
    with psycopg.connect(dsn) as conn:
        assert conn.execute(
            "SELECT version FROM _mcm_versions WHERE component = 'core'").fetchone()[0] > 0


def test_the_image_job_waits_for_the_postgres_matrix():
    import yaml
    from pathlib import Path
    ci = yaml.safe_load((Path(__file__).parent.parent / ".github/workflows/ci.yml").read_text())
    job = ci["jobs"]["build-image"]
    assert set(job["needs"]) == {"embedded", "cross-adapter"}
    cond = " ".join(job["if"].split())
    assert "needs.embedded.result == 'success'" in cond
    # a skipped matrix is accepted on a pull request and nowhere else
    assert ("needs.cross-adapter.result == 'success' || (github.event_name == 'pull_request' "
            "&& needs.cross-adapter.result == 'skipped')") in cond
