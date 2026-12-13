"""#193, second step: ``entries`` is the only place a row is written, a new
store never has the four old tables, and the first start on a 4.x store checks
``entries`` against them one last time and drops them."""
from __future__ import annotations

import dataclasses
import json
import os
import shutil
import sqlite3
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path

import pytest

from mcm_engine import entries as entries_mod
from mcm_engine.backends import (
    EntityType, ErrorRow, KnowledgeRow, NegativeRow, RuleRow, StorageBackend,
)
from mcm_engine.cli import main as cli_main
from mcm_engine.entries import entry_hash
from mcm_engine.replay_queries import open_context

FIXTURES = Path(__file__).parent / "fixtures"
HASHES = json.loads((FIXTURES / "store_4_1.hashes.json").read_text())
OLD_TABLES = {"knowledge", "negative_knowledge", "errors", "rules",
              "knowledge_fts", "negative_fts", "errors_fts", "rules_fts"}
BACKENDS = ["sqlite", "postgres"]


def _dsn() -> str:
    dsn = os.environ.get("MCM_TEST_POSTGRES_DSN")
    if not dsn:
        pytest.skip("MCM_TEST_POSTGRES_DSN not set")
    return dsn


def _pg_exec(sql: str, *, fetch: bool = False):
    dsn = _dsn()  # skips before psycopg is needed
    import psycopg
    with psycopg.connect(dsn, autocommit=True) as conn:
        cur = conn.execute(sql)
        return cur.fetchall() if fetch else None


def _raw(store: str, sql: str, *, fetch: bool = False):
    if store.startswith("postgresql"):
        return _pg_exec(sql, fetch=fetch)
    with sqlite3.connect(store) as conn:
        cur = conn.execute(sql)
        return cur.fetchall() if fetch else None


def _relations(store: str, what: str) -> set[str]:
    if store.startswith("postgresql"):
        kind = {"table": "BASE TABLE", "view": "VIEW"}[what]
        rows = _raw(store, "SELECT table_name FROM information_schema.tables "
                           f"WHERE table_schema = 'public' AND table_type = '{kind}'", fetch=True)
    else:
        rows = _raw(store, f"SELECT name FROM sqlite_master WHERE type = '{what}'", fetch=True)
    return {r[0] for r in rows}


def _tables(store: str) -> set[str]:
    return _relations(store, "table")


OLD_NAMES = {"knowledge", "negative_knowledge", "errors", "rules"}


def _new_store(backend: str, tmp_path) -> str:
    if backend == "sqlite":
        return str(tmp_path / "new.sqlite")
    _pg_exec("DROP SCHEMA public CASCADE; CREATE SCHEMA public")
    return _dsn()


def _store_4_1(backend: str, tmp_path) -> str:
    """A copy of the 4.1 fixture store, not yet opened by this code."""
    if backend == "sqlite":
        path = tmp_path / "old.sqlite"
        shutil.copy(FIXTURES / "store_4_1.sqlite", path)
        return str(path)
    _pg_exec("DROP SCHEMA public CASCADE; CREATE SCHEMA public")
    _pg_exec((FIXTURES / "store_4_1.pg.sql").read_text())
    return _dsn()


@pytest.fixture(params=BACKENDS)
def ctx(request, tmp_path):
    store = _new_store(request.param, tmp_path)
    c = open_context(store)
    c.store, c.backend = store, request.param
    return c


@pytest.fixture(params=BACKENDS)
def old(request, tmp_path):
    return _store_4_1(request.param, tmp_path), request.param


def _as_4_1_held_it(e):
    # #272 gives an error or negative row the updated_at its old table never had.
    if e.kind in ("error", "negative") and e.updated_at == e.created_at:
        return dataclasses.replace(e, updated_at=None)
    return e


def _hashes(storage) -> dict[str, str]:
    return {f"{e.kind}:{e.id}": entry_hash(_as_4_1_held_it(e))
            for e in storage.iter_entries_unified()}


# ---- a new store ---------------------------------------------------------------

def test_a_new_store_has_no_old_tables(ctx):
    tables = _tables(ctx.store)
    assert "entries" in tables and not (OLD_TABLES & tables)


def test_a_4_x_build_cannot_start_on_this_store(ctx):
    """4.x rebuilds entries from its own tables at start, so on a store without
    them it would empty entries. A view under each old name makes the first
    statement 4.x runs against that name fail."""
    assert _relations(ctx.store, "view") >= OLD_NAMES
    r = ctx.storage.insert_rule(RuleRow(id=0, title="kept", keywords="k"))
    if ctx.backend == "sqlite":
        # 4.x: CREATE TABLE IF NOT EXISTS (skipped), then the FTS triggers
        statements = ["CREATE TABLE IF NOT EXISTS rules (id INTEGER PRIMARY KEY)",
                      "CREATE TRIGGER rules_ai AFTER INSERT ON rules BEGIN SELECT 1; END"]
    else:
        statements = ["CREATE TABLE IF NOT EXISTS rules (id BIGINT PRIMARY KEY)",
                      "CREATE INDEX IF NOT EXISTS idx_rules_archived ON rules (archived)"]
    _raw(ctx.store, statements[0])
    with pytest.raises(Exception, match="view|not a table|does not exist"):
        _raw(ctx.store, statements[1])
    assert ctx.storage.find_entry("rule", r).title == "kept"


def test_what_a_refused_4_x_start_leaves_behind_is_cleared(ctx):
    if ctx.backend != "sqlite":
        pytest.skip("Postgres runs its schema statements in one transaction; nothing is left")
    r = ctx.storage.insert_rule(RuleRow(id=0, title="kept", keywords="k"))
    _raw(ctx.store, "CREATE VIRTUAL TABLE knowledge_fts USING fts5(topic, content='knowledge')")
    c = open_context(ctx.store)
    assert "knowledge_fts" not in _tables(ctx.store)
    assert c.storage.find_entry("rule", r).title == "kept"
    assert _relations(ctx.store, "view") >= OLD_NAMES


def test_every_typed_write_works_without_the_old_tables(ctx):
    s = ctx.storage
    k1 = s.insert_knowledge(KnowledgeRow(
        id=0, topic="timer", summary="clock", detail="body", tags="t", project="p1",
        rationale="because", references=[{"type": "file", "target": "x.py:1"}],
        subject_keys=["a"], scope="team"))
    k2 = s.insert_knowledge(KnowledgeRow(id=0, topic="scoring", summary="old", kind="decision"))
    n1 = s.insert_negative(NegativeRow(id=0, category="measure", what_failed="sets",
                                       why_failed="order", severity="high"))
    e1 = s.insert_error(ErrorRow(id=0, pattern="locked", context="wal", fix="retry"))
    r1 = s.insert_rule(RuleRow(id=0, title="Rule one", keywords="k1", content="# body",
                               description="d", category="cat", file_path="rules/one.md",
                               content_hash="h1", created_by="alice"))
    r2 = s.insert_rule(RuleRow(id=0, title="Rule two", keywords="k2", content="b"))
    assert (k1, k2, n1, e1, r1, r2) == (1, 2, 1, 1, 1, 2)
    assert s.insert_rule(RuleRow(id=9, title="Kept id", keywords="k")) == 9
    assert s.insert_rule(RuleRow(id=0, title="After kept id", keywords="k")) == 10

    s.update_knowledge(k1, summary="new clock", refs_json=None,
                       valid_until=datetime(2031, 1, 2, tzinfo=timezone.utc))
    s.update_negative(n1, why_failed="new why", severity="normal")
    s.update_error(e1, root_cause="contention")
    s.update_rule(r1, content="# new body", content_hash="h2", updated_by="bob")
    with pytest.raises(ValueError):
        s.update_rule(r1, status="recalled")
    with pytest.raises(ValueError):
        s.update_knowledge(k1, nonsense=1)

    k = s.find_by_id(EntityType.KNOWLEDGE, k1)
    assert (k.summary, k.references, k.subject_keys, k.scope, k.rationale) == (
        "new clock", None, ["a"], "team", "because")
    assert k.valid_until.year == 2031 and k.created_at is not None and k.updated_at is not None
    n = s.find_by_id(EntityType.NEGATIVE, n1)
    assert (n.why_failed, n.severity, n.what_failed) == ("new why", "normal", "sets")
    e = s.find_by_id(EntityType.ERROR, e1)
    assert (e.root_cause, e.fix, e.context) == ("contention", "retry", "wal")
    r = s.find_by_id(EntityType.RULE, r1)
    assert (r.content, r.content_hash, r.updated_by, r.created_by, r.category, r.file_path) == (
        "# new body", "h2", "bob", "alice", "cat", "rules/one.md")

    assert s.supersede_knowledge(k2, k1) is True and s.supersede_knowledge(k2, k1) is False
    assert s.find_by_id(EntityType.KNOWLEDGE, k2).superseded_by == k1
    assert s.unsupersede_knowledge(k2) is True and s.unsupersede_knowledge(k2) is False
    assert s.find_by_id(EntityType.KNOWLEDGE, k2).status == "active"

    assert s.supersede_rule(r2, r1, "carol") is True and s.supersede_rule(r2, r1, "carol") is False
    r = s.find_by_id(EntityType.RULE, r2)
    assert (r.status, r.superseded_by) == ("superseded", r1) and r.valid_until is not None
    assert s.unsupersede_rule(r2, "carol") is True and s.unsupersede_rule(r2, "carol") is False
    r = s.find_by_id(EntityType.RULE, r2)
    assert (r.status, r.superseded_by, r.valid_until) == ("active", None, None)
    assert [ev.event_type for ev in s.list_rule_events(r2)].count("superseded") == 1

    s.soft_delete_rule(r2)
    r = s.find_by_id(EntityType.RULE, r2)
    assert r.archived is True and r.archived_at is not None
    assert [x.id for x in s.list_archived_rules()] == [r2]
    s.restore_rule(r2)
    r = s.find_by_id(EntityType.RULE, r2)
    assert r.archived is False and r.archived_at is None

    got = s.set_rule_metadata(r1, importance=2, scope="universal", kind="directive",
                              category="new cat", actor="dave")
    assert (got.importance, got.scope, got.kind, got.category, got.updated_by) == (
        2, "universal", "directive", "new cat", "dave")
    assert s.set_rule_metadata(999, importance=1) is None
    with pytest.raises(ValueError):
        s.set_rule_metadata(r1, importance=7)

    s.record_outcome(r1, "judge", True)
    s.record_outcome(r1, "judge", False)
    s.record_outcome(r1, "alice", True, count=False)
    r = s.find_by_id(EntityType.RULE, r1)
    assert (r.correct_count, r.incorrect_count) == (1, 1)
    assert s.list_rule_outcomes(r1) == [("judge", True), ("judge", False), ("alice", True)]

    for et, i in ((EntityType.KNOWLEDGE, k1), (EntityType.NEGATIVE, n1),
                  (EntityType.ERROR, e1), (EntityType.RULE, r1)):
        s.set_pinned(et, i, True)
        assert [x.id for x in s.list_pinned(et)] == [i]
        assert s.count_by_type(et, pinned=True) == 1
        s.set_pinned(et, i, False)
        assert s.list_pinned(et) == [] and s.entry_exists(et, i) and not s.entry_exists(et, 999)
    assert s.count_by_type(EntityType.KNOWLEDGE) == 2
    assert s.count_by_type(EntityType.KNOWLEDGE, project="p1") == 1
    assert [x.id for x in s.iter_entries(EntityType.RULE)] == [1, 2, 9, 10]
    assert [x.id for x in s.page_entries(EntityType.RULE, after_id=1, limit=2)] == [2, 9]
    assert not (OLD_TABLES & _tables(ctx.store))


def test_an_update_keeps_what_only_the_entry_holds(ctx):
    s = ctx.storage
    n = s.insert_negative(NegativeRow(id=0, category="c", what_failed="w", why_failed="y"))
    e = s.insert_error(ErrorRow(id=0, pattern="p", tags="t"))
    n2 = s.insert_negative(NegativeRow(id=0, category="c2", what_failed="w2"))
    s.update_entry("negative", n, status="superseded", superseded_by=n2, tags="kept", hit_count=4)
    s.update_entry("error", e, status="superseded", body="kept body")
    s.update_negative(n, why_failed="new", project="p2")
    s.update_error(e, fix="f")
    got = s.find_entry("negative", n)
    assert (got.status, got.superseded_by, got.tags, got.hit_count, got.project) == (
        "superseded", n2, "kept", 4, "p2")
    assert got.facets["why_failed"] == "new"
    got = s.find_entry("error", e)
    assert (got.status, got.body, got.tags, got.facets["fix"]) == ("superseded", "kept body", "t", "f")


def test_bookkeeping_does_not_touch_updated_at(ctx):
    s = ctx.storage
    r = s.insert_rule(RuleRow(id=0, title="t", keywords="k"))
    s.update_entry("rule", r, updated_at=datetime(2020, 1, 1, tzinfo=timezone.utc))
    before = s.find_entry("rule", r).updated_at
    s.set_pinned(EntityType.RULE, r, True)
    s.record_outcome(r, "judge", True)
    ctx.counters.increment(EntityType.RULE, r, "hit_count")
    ctx.counters.increment(EntityType.RULE, r, "last_hit_at")
    ctx.counters.flush()
    after = s.find_entry("rule", r)
    assert after.updated_at == before and after.pinned and after.hit_count == 1
    s.update_rule(r, description="changed")
    assert s.find_entry("rule", r).updated_at != before


def test_counters_live_on_entries(ctx):
    s, c = ctx.storage, ctx.counters
    k = s.insert_knowledge(KnowledgeRow(id=0, topic="t", summary="s"))
    r = s.insert_rule(RuleRow(id=0, title="t", keywords="k"))
    n = s.insert_negative(NegativeRow(id=0, category="c", what_failed="w"))
    c.increment(EntityType.KNOWLEDGE, k, "hit_count")
    c.increment(EntityType.KNOWLEDGE, k, "hit_count", 2)
    c.increment(EntityType.KNOWLEDGE, k, "reinforcement_count")
    c.increment(EntityType.KNOWLEDGE, k, "last_hit_at")
    c.increment(EntityType.RULE, r, "correct_count", 3)
    c.increment(EntityType.RULE, r, "incorrect_count")
    c.flush()
    e = s.find_entry("knowledge", k)
    assert (e.hit_count, e.reinforcement_count) == (3, 1) and e.last_hit_at is not None
    assert c.get(EntityType.KNOWLEDGE, k)["hit_count"] == 3
    f = s.find_entry("rule", r).facets
    assert (f["correct_count"], f["incorrect_count"]) == (3, 1)
    assert c.get(EntityType.RULE, r)["correct_count"] == 3
    assert c.get(EntityType.NEGATIVE, n) == {"pinned": False}
    assert c.get(EntityType.RULE, 999) == {}
    with pytest.raises(ValueError):
        c.increment(EntityType.NEGATIVE, n, "hit_count")
    assert c.top_by(EntityType.KNOWLEDGE, "hit_count", 1) == [(k, 3.0)]


def test_concurrent_outcomes_are_all_counted(ctx):
    s = ctx.storage
    r = s.insert_rule(RuleRow(id=0, title="t", keywords="k"))
    errors: list = []

    def work(i):
        try:
            for _ in range(5):
                s.record_outcome(r, f"judge{i}", True)
        except BaseException as e:  # noqa: BLE001
            errors.append(e)

    threads = [threading.Thread(target=work, args=(i,)) for i in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
    assert errors == []
    assert s.find_by_id(EntityType.RULE, r).correct_count == 30
    assert len(s.list_rule_outcomes(r)) == 30


def test_the_typed_search_answers_from_entries(ctx):
    s = ctx.storage
    r = s.insert_rule(RuleRow(id=0, title="numbat rule", keywords="k", content="body"))
    s.insert_knowledge(KnowledgeRow(id=0, topic="numbat note", summary="s"))
    hits = ctx.search.search("numbat", entity_types={EntityType.RULE})
    assert [(h.entity_type, h.entity_id) for h in hits] == [(EntityType.RULE, r)]
    assert len(ctx.search.search("numbat")) == 2
    ctx.search.reindex()


# ---- the first start on a 4.x store -------------------------------------------------

def test_first_start_on_a_4_1_store_drops_the_old_tables_and_keeps_every_entry(old):
    store, backend = old
    assert _tables(store) >= OLD_NAMES
    c = open_context(store)
    assert not (OLD_TABLES & _tables(store)) and _relations(store, "view") >= OLD_NAMES
    assert _hashes(c.storage) == HASHES[backend]
    s = c.storage
    r = s.find_by_id(EntityType.RULE, 1)
    assert (r.title, r.importance, r.scope, r.kind, r.correct_count, r.incorrect_count,
            r.pinned, r.hit_count, r.category, r.file_path, r.updated_by) == (
        "Nudge deadlock fix", 2, "universal", "directive", 2, 1, True, 5, "okapi",
        "rules/x.md", "carol")
    assert s.find_by_id(EntityType.RULE, 2).archived is True
    assert s.find_by_id(EntityType.RULE, 3).superseded_by == 1
    k = s.find_by_id(EntityType.KNOWLEDGE, 1)
    assert (k.hit_count, k.pinned, k.references) == (3, True, [{"type": "file", "target": "x.py:1"}])
    assert s.find_by_id(EntityType.KNOWLEDGE, 2).status == "superseded"
    assert s.find_by_id(EntityType.KNOWLEDGE, 3).subject_keys == ["tiles", "count"]
    assert s.find_by_id(EntityType.NEGATIVE, 1).severity == "high"
    assert s.find_by_id(EntityType.ERROR, 1).root_cause == "giraffe contention"
    # what hangs off an entry by id is still there
    assert len(s.list_rule_outcomes(1)) == 3 and s.list_rule_events(1)
    assert [rel.target_id for rel in s.list_outgoing_relations(EntityType.RULE, 1)] == [4]
    assert [h.entity_id for h in c.search.search_entries("giraffe", kinds={"error"})] == [1]
    # new rows continue each kind's ids
    assert s.insert_rule(RuleRow(id=0, title="new", keywords="k")) == 5
    assert s.insert_knowledge(KnowledgeRow(id=0, topic="new", summary="s")) == 4
    assert s.insert_negative(NegativeRow(id=0, category="c", what_failed="w")) == 3
    assert s.insert_error(ErrorRow(id=0, pattern="p")) == 3
    # a second start changes nothing
    before = _hashes(s)
    c2 = open_context(store)
    assert _hashes(c2.storage) == before and not (OLD_TABLES & _tables(store))


def test_the_last_check_repairs_entries_from_the_old_tables(old):
    """Under 4.x the old tables are the truth, so a drifted entries row is
    rebuilt from them before they go."""
    store, backend = old
    _raw(store, "UPDATE entries SET title = 'drifted' WHERE kind = 'rule' AND id = 1")
    _raw(store, "DELETE FROM entries WHERE kind = 'error' AND id = 2")
    c = open_context(store)
    assert _hashes(c.storage) == HASHES[backend]
    assert not (OLD_TABLES & _tables(store))


def test_a_store_never_copied_into_entries_is_copied_then_dropped(old):
    store, backend = old
    _raw(store, "DELETE FROM entries")
    _raw(store, "DELETE FROM entry_ids")
    c = open_context(store)
    assert _hashes(c.storage) == HASHES[backend]
    assert not (OLD_TABLES & _tables(store))
    assert c.storage.insert_rule(RuleRow(id=0, title="new", keywords="k")) == 5


def test_a_store_that_fails_the_last_check_is_left_as_it_was(old):
    store, backend = old
    _raw(store, "ALTER TABLE errors ADD COLUMN extra TEXT")
    _raw(store, "UPDATE errors SET extra = 'only here' WHERE id = 1")
    _raw(store, "UPDATE entries SET title = 'drifted' WHERE kind = 'rule' AND id = 1")
    with pytest.raises(entries_mod.EntriesBackfillError, match=r"error #1.*extra"):
        open_context(store)
    assert _tables(store) >= OLD_NAMES and not (_relations(store, "view") & OLD_NAMES)
    # the repair was rolled back with the rest
    assert _raw(store, "SELECT title FROM entries WHERE kind = 'rule' AND id = 1",
                fetch=True)[0][0] == "drifted"
    assert _raw(store, "SELECT COUNT(*) FROM rules", fetch=True)[0][0] == 4
    # and it fails the same way again rather than half-starting
    with pytest.raises(entries_mod.EntriesBackfillError):
        open_context(store)


def test_verify_entries_cli_before_and_after_the_drop(old, capsys, monkeypatch):
    store, backend = old
    monkeypatch.setattr(sys, "argv", ["mcm-engine", "corpus-verify-entries", "--store", store])
    cli_main()
    data = json.loads(capsys.readouterr().out)
    assert data["old_tables"] is True and data["divergence"] == []
    assert data["counts"]["rule"] == {"legacy": 4, "entries": 4}
    open_context(store)
    cli_main()
    data = json.loads(capsys.readouterr().out)
    assert data["old_tables"] is False and data["divergence"] == []
    assert data["counts"] == {"knowledge": {"entries": 3}, "negative": {"entries": 2},
                              "error": {"entries": 2}, "rule": {"entries": 4}}


# ---- what is gone -----------------------------------------------------------------

def test_removed_names():
    for name in ("mirrored", "mirror_entry", "reconcile", "backfill", "needs_backfill",
                 "insert_legacy", "arg_ids", "returned_id"):
        assert not hasattr(entries_mod, name), name
    for name in ("backfill_entries", "set_legacy_columns", "iter_legacy_raw"):
        assert not hasattr(StorageBackend, name), name


def test_no_adapter_statement_names_an_old_table():
    import re
    root = Path(__file__).resolve().parent.parent / "src" / "mcm_engine"
    pat = re.compile(r"\b(FROM|INTO|UPDATE|JOIN|TABLE)\s+(knowledge|negative_knowledge|errors|rules)\b")
    hits = []
    for path in sorted(root.rglob("*.py")):
        rel = path.relative_to(root).as_posix()
        if rel in ("legacy.py", "schema.py") or rel.endswith("/legacy.py"):
            continue
        for n, line in enumerate(path.read_text().splitlines(), 1):
            if pat.search(line):
                hits.append(f"{rel}:{n}")
    assert hits == []
