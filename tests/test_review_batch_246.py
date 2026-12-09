"""Issue #246: the smaller defects of the October review."""
from __future__ import annotations

import os
from datetime import datetime

import pytest

from mcm_engine.adapters.sqlite.counters import SqliteCounters
from mcm_engine.adapters.sqlite.storage import SqliteStorage
from mcm_engine.backends import EntityType, ErrorRow, KnowledgeRow, NegativeRow, RuleRow
from mcm_engine.entries import divergence
from mcm_engine.migrate import MigrationError, migrate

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
TABLE = {EntityType.KNOWLEDGE: "knowledge", EntityType.NEGATIVE: "negative_knowledge",
         EntityType.ERROR: "errors", EntityType.RULE: "rules"}
STAMP = "2026-03-04 05:06:07"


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
    """A SQLite store whose rows hold a non-default value in every column the
    insert does not write: flags on, counters up, a status, old timestamps."""
    from mcm_engine.entries import insert_legacy
    src = _sqlite(tmp_path, "src.db")
    filled = {}
    for et, row in ROWS.items():
        insert_legacy(src, et, row)
        before = dict(src._db.execute(f"SELECT * FROM {TABLE[et]} WHERE id = ?", (row.id,)).fetchone())
        state = {}
        for col, v in before.items():
            if col in ("pinned", "archived"):
                state[col] = 1
            elif col.endswith("_count") or col == "importance":
                state[col] = 2 if col == "importance" else 13
            elif col.endswith("_at") or col == "valid_until":
                state[col] = STAMP
            elif col == "status":
                state[col] = "superseded"
            elif col == "superseded_by":
                state[col] = row.id
            elif col == "scope":
                state[col] = "universal"
            elif col in ("subject_keys", "governance_tags"):
                state[col] = '["a", "b"]'
            elif col == "provenance":
                state[col] = '[{"source": "sieve"}]'
            elif col in ("content_hash", "created_by", "updated_by"):
                state[col] = "x" + col
            elif col == "kind" and et is EntityType.RULE:
                state[col] = "constraint"
        src.set_legacy_columns(et, row.id, state)
        after = dict(src._db.execute(f"SELECT * FROM {TABLE[et]} WHERE id = ?", (row.id,)).fetchone())
        empty = sorted(c for c, v in after.items() if v in (None, "", 0))
        assert not empty, (et.value, empty)
        filled[et] = after
    assert divergence(src) == []
    return src, filled


@pytest.mark.parametrize("dest_kind", ["sqlite", "postgres"])
def test_migrate_keeps_every_column(tmp_path, dest_kind):
    from mcm_engine.migrate import _reading
    src, filled = _full_source(tmp_path)
    dst = _sqlite(tmp_path, "dst.db") if dest_kind == "sqlite" else _pg()
    report = migrate(src, dst)
    assert (report.knowledge, report.negative, report.errors, report.rules) == (1, 1, 1, 1)
    for et, want in filled.items():
        got = next(r for r in dst.iter_legacy_raw(et) if r["id"] == want["id"])
        if dest_kind == "sqlite":
            assert got == want, et.value
        for col, v in _reading(et.value, want).items():
            assert _reading(et.value, got)[col] == v, (et.value, col)
    assert divergence(dst) == []


def test_migrate_fails_when_the_destination_drops_a_column(tmp_path, monkeypatch):
    src, _ = _full_source(tmp_path)
    dst = _sqlite(tmp_path, "dst.db")
    real = SqliteStorage.set_legacy_columns

    def lossy(self, entity_type, entry_id, values):
        return real(self, entity_type, entry_id, {k: v for k, v in values.items() if k != "pinned"})

    monkeypatch.setattr(SqliteStorage, "set_legacy_columns", lossy)
    with pytest.raises(MigrationError, match="knowledge #7: the destination does not keep pinned"):
        migrate(src, dst)


@pytest.mark.parametrize("counter", ["hit_count", "last_hit_at", "reinforcement_count",
                                     "correct_count"])
def test_sqlite_counter_bump_is_all_or_nothing(tmp_path, counter):
    s = _sqlite(tmp_path, "k.db")
    rid = s.insert_rule(RuleRow(id=0, title="r", keywords="k", content="b"))
    counters = SqliteCounters(db=s._db)
    before = dict(s._db.execute("SELECT * FROM rules WHERE id = ?", (rid,)).fetchone())
    real = s._db.execute_write

    def fail_on_entries(sql, params=()):
        if sql.lstrip().startswith("UPDATE entries"):
            raise RuntimeError("entries write failed")
        return real(sql, params)

    s._db.execute_write = fail_on_entries
    with pytest.raises(RuntimeError):
        counters.increment(EntityType.RULE, rid, counter)
    s._db.execute_write = real
    assert dict(s._db.execute("SELECT * FROM rules WHERE id = ?", (rid,)).fetchone()) == before
    assert divergence(s) == []
    counters.increment(EntityType.RULE, rid, counter)
    assert divergence(s) == []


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
            else search.search(loose))
    assert hits, "the OR fallback returned nothing"
    assert "dual-write" in hits[0].snippet and ",dual," not in hits[0].snippet
    assert search.search(loose, fallback=False) == []


def test_postgres_stamps_its_version_only_after_the_entries_copy(monkeypatch):
    s = _pg()  # skips without a Postgres; nothing Postgres is imported before it
    import psycopg
    from mcm_engine.adapters.postgres import storage as pg_storage
    from mcm_engine.entries import EntriesBackfillError

    dsn = os.environ["MCM_TEST_POSTGRES_DSN"]
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute("DELETE FROM _mcm_versions")

    def refuse(self):
        raise EntriesBackfillError("the copy did not verify")

    monkeypatch.setattr(pg_storage, "_needs_backfill", lambda storage: True)
    monkeypatch.setattr(pg_storage.PostgresStorage, "backfill_entries", refuse)
    with pytest.raises(EntriesBackfillError):
        s.ensure_schema()
    with psycopg.connect(dsn) as conn:
        assert conn.execute("SELECT count(*) FROM _mcm_versions").fetchone()[0] == 0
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
