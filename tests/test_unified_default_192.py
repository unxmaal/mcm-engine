"""Issue #192: unified is the default read path; by-id reads, scroll, pinned
lists and counts follow the model on both backends; SQLite ranks a kind from
that kind's own index, so the full-text results match the legacy path."""
from __future__ import annotations

import os
import re
from pathlib import Path

import pytest

from mcm_engine import reads
from mcm_engine.adapters.sqlite.counters import SqliteCounters
from mcm_engine.adapters.sqlite.search import SqliteSearch
from mcm_engine.adapters.sqlite.storage import SqliteStorage
from mcm_engine.backends import (
    EntityType, ErrorRow, KnowledgeRow, NegativeRow, RuleRow, StorageBackend,
)
from mcm_engine.db import KnowledgeDB
from mcm_engine.entries import KINDS, divergence
from mcm_engine.policies import DEFAULT_ENTRY_MODEL, entry_model
from mcm_engine.schema import CORE_VERSION, entries_fts_table, migrate_core
from mcm_engine.tools.corpus import register_corpus_tools
from mcm_engine.tools.session import register_session_tools
from mcm_engine.tracker import NudgeConfig, SessionTracker

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src" / "mcm_engine"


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


def _seed(s) -> dict[str, int]:
    ids = {}
    ids["k1"] = s.insert_knowledge(KnowledgeRow(
        id=0, topic="mahjong timer", summary="turn clock", detail="body", project="p1"))
    ids["k2"] = s.insert_knowledge(KnowledgeRow(id=0, topic="mahjong scoring", summary="old way"))
    ids["n1"] = s.insert_negative(NegativeRow(
        id=0, category="measurement", what_failed="counted sets", why_failed="order",
        correct_approach="rank", project="p1"))
    ids["e1"] = s.insert_error(ErrorRow(id=0, pattern="database is locked", context="wal"))
    ids["r1"] = s.insert_rule(RuleRow(id=0, title="Nudge deadlock fix", keywords="nudge",
                                      content="# body", file_path="rules/x.md"))
    ids["r2"] = s.insert_rule(RuleRow(id=0, title="Second rule", keywords="second", content="b"))
    s.set_pinned(EntityType.KNOWLEDGE, ids["k1"], True)
    s.set_pinned(EntityType.RULE, ids["r2"], True)
    return ids


def _under(monkeypatch, model, fn):
    monkeypatch.setenv("MCM_ENTRY_MODEL", model)
    return fn()


# ---- the default ---------------------------------------------------------------

def test_unset_means_unified(monkeypatch):
    monkeypatch.delenv("MCM_ENTRY_MODEL", raising=False)
    assert DEFAULT_ENTRY_MODEL == "unified" and entry_model() == "unified"


def test_deploy_examples_default_to_unified():
    helm = (ROOT / "deploy/helm/mcm-engine/templates/configmap.yaml").read_text()
    values = (ROOT / "deploy/helm/mcm-engine/values.yaml").read_text()
    compose = (ROOT / "examples/docker-compose.yml").read_text()
    assert 'default "unified"' in helm and "entryModel: unified" in values
    assert re.findall(r"MCM_ENTRY_MODEL: (\w+)", compose) == ["unified", "unified"]


# ---- reads follow the model, on both backends ----------------------------------

def _all_reads(s, ids):
    out = {}
    for et in EntityType:
        out[et.value] = {
            "by_id": [reads.find_by_id(s, et, i) for i in (1, 2, 999)],
            "exists": [reads.entry_exists(s, et, i) for i in (1, 2, 999)],
            "iter": list(reads.iter_rows(s, et)),
            "page": reads.page_rows(s, et, after_id=1, limit=1),
            "pinned": reads.list_pinned(s, et),
            "count": reads.count_by_type(s, et),
            "count_pinned": reads.count_by_type(s, et, pinned=True),
            "count_unpinned": reads.count_by_type(s, et, pinned=False),
        }
        if et is not EntityType.RULE:
            out[et.value]["count_p1"] = reads.count_by_type(s, et, project="p1")
    return out


def test_every_read_is_the_same_under_both_models(storage, monkeypatch):
    ids = _seed(storage)
    legacy = _under(monkeypatch, "legacy", lambda: _all_reads(storage, ids))
    unified = _under(monkeypatch, "unified", lambda: _all_reads(storage, ids))
    assert legacy == unified
    assert legacy["knowledge"]["count_p1"] == 1 and legacy["rule"]["count_pinned"] == 1
    assert [r.id for r in legacy["knowledge"]["pinned"]] == [ids["k1"]]
    assert [r.id for r in legacy["rule"]["page"]] == [ids["r2"]]


def test_unified_reads_come_from_entries_and_legacy_reads_from_the_old_tables(storage, monkeypatch):
    ids = _seed(storage)
    # drift the entries side only: a title, a pin, a deleted row
    storage.update_entry("knowledge", ids["k2"], title="only in entries", pinned=True)
    storage.delete_entry("error", ids["e1"])

    def read():
        return (
            reads.find_by_id(storage, EntityType.KNOWLEDGE, ids["k2"]).topic,
            [r.topic for r in reads.iter_rows(storage, EntityType.KNOWLEDGE)][-1],
            [r.topic for r in reads.page_rows(storage, EntityType.KNOWLEDGE, after_id=ids["k1"])],
            sorted(r.id for r in reads.list_pinned(storage, EntityType.KNOWLEDGE)),
            reads.count_by_type(storage, EntityType.KNOWLEDGE, pinned=True),
            reads.entry_exists(storage, EntityType.ERROR, ids["e1"]),
            reads.find_by_id(storage, EntityType.ERROR, ids["e1"]) is None,
            reads.count_by_type(storage, EntityType.ERROR),
        )

    assert _under(monkeypatch, "unified", read) == (
        "only in entries", "only in entries", ["only in entries"],
        [ids["k1"], ids["k2"]], 2, False, True, 0)
    assert _under(monkeypatch, "legacy", read) == (
        "mahjong scoring", "mahjong scoring", ["mahjong scoring"], [ids["k1"]], 1, True, False, 1)


def test_storage_methods_keep_reading_the_old_tables_under_unified(storage, monkeypatch):
    """The mirror and the verify read the old tables through these."""
    ids = _seed(storage)
    storage.update_entry("knowledge", ids["k2"], title="only in entries")
    monkeypatch.setenv("MCM_ENTRY_MODEL", "unified")
    assert storage.find_by_id(EntityType.KNOWLEDGE, ids["k2"]).topic == "mahjong scoring"
    assert any("knowledge" in d for d in divergence(storage))


# ---- the tools, by default ------------------------------------------------------

class _FakeMCP:
    def __init__(self):
        self.tools = {}

    def tool(self):
        def deco(fn):
            self.tools[fn.__name__] = fn
            return fn
        return deco


@pytest.fixture
def tools(tmp_path, monkeypatch):
    monkeypatch.delenv("MCM_ENTRY_MODEL", raising=False)
    db = KnowledgeDB(str(tmp_path / "k.db"))
    migrate_core(db)
    s = SqliteStorage(db=db)
    s.ensure_schema()
    ids = _seed(s)
    tracker = SessionTracker(NudgeConfig(
        store_reminder_turns=1000, checkpoint_turns=1000, mandatory_stop_turns=2000))
    mcp = _FakeMCP()
    register_corpus_tools(mcp, db, tracker)
    register_session_tools(mcp, db, tracker, "proj", [])
    s.update_entry("knowledge", ids["k1"], title="served from entries")
    return mcp.tools, s, ids


def test_get_entry_and_scroll_read_entries_by_default(tools, monkeypatch):
    t, s, ids = tools
    assert "served from entries" in t["get_entry"](entity_type="knowledge", entry_id=ids["k1"])
    assert "served from entries" in t["scroll_entries"](entity_type="knowledge")
    monkeypatch.setenv("MCM_ENTRY_MODEL", "legacy")
    got = t["get_entry"](entity_type="knowledge", entry_id=ids["k1"])
    assert "mahjong timer" in got and "served from entries" not in got


def test_session_tools_list_pinned_entries_by_default(tools, monkeypatch):
    t, s, ids = tools
    s.update_entry("knowledge", ids["k2"], pinned=True)
    assert "served from entries" in t["get_resume_context"]()
    assert "  knowledge: 2" in t["session_start"]()
    monkeypatch.setenv("MCM_ENTRY_MODEL", "legacy")
    assert "served from entries" not in t["get_resume_context"]()
    assert "  knowledge: 1" in t["session_start"]()


# ---- nothing outside the read module picks a side for a by-id read --------------

_GENERIC = "find_by_id|entry_exists|iter_entries|page_entries|list_pinned|count_by_type"
# files whose job is the old tables themselves, or the legacy branch of a switch
_READS_OLD_TABLES_ON_PURPOSE = {
    "reads.py", "entries.py", "policies.py", "migrate.py", "cli.py", "corpus_snapshot.py",
    "replay_queries.py", "tools/search.py", "testing/conformance.py",
    "adapters/opensearch/search.py",
}


def test_no_tool_reads_the_old_tables_by_id_directly():
    offenders = []
    for path in sorted(SRC.rglob("*.py")):
        rel = path.relative_to(SRC).as_posix()
        if rel in _READS_OLD_TABLES_ON_PURPOSE or rel.startswith("adapters/"):
            continue
        for n, line in enumerate(path.read_text().splitlines(), 1):
            if re.search(rf"\bstorage\.({_GENERIC})\(", line):
                offenders.append(f"{rel}:{n}")
    assert offenders == []


def test_legacy_only_reads_name_real_storage_methods():
    assert all(hasattr(StorageBackend, name) for name in reads.LEGACY_ONLY_READS)
    assert len(set(reads.LEGACY_ONLY_READS)) == len(reads.LEGACY_ONLY_READS)


# ---- SQLite: one index per kind -------------------------------------------------

def _corpus(s):
    # "alpha" is common among rules and rare among knowledge; one pooled index
    # would give it one weight for both kinds.
    for i in range(30):
        s.insert_rule(RuleRow(id=0, title=f"alpha rule {i}", keywords="alpha",
                              content="alpha " * (i % 5 + 1) + "filler words here"))
    s.insert_rule(RuleRow(id=0, title="beta rule", keywords="beta", content="beta only"))
    for i in range(12):
        s.insert_knowledge(KnowledgeRow(id=0, topic=f"beta note {i}", summary="beta " * (i % 4 + 1),
                                        detail="filler words here"))
    s.insert_knowledge(KnowledgeRow(id=0, topic="alpha note", summary="alpha once"))
    s.insert_knowledge(KnowledgeRow(id=0, topic="both", summary="alpha beta together"))
    for i in range(6):
        s.insert_negative(NegativeRow(id=0, category="alpha", what_failed=f"beta try {i}",
                                      why_failed="alpha " * i, correct_approach="beta"))
        s.insert_error(ErrorRow(id=0, pattern=f"alpha beta failure {i}", context="beta " * i))


@pytest.mark.parametrize("query", ["alpha", "beta", "alpha beta", "alpha gamma beta", "alph bet"])
def test_sqlite_unified_search_matches_the_legacy_ids_order_and_scores(tmp_path, query):
    s = _sqlite(tmp_path)
    _corpus(s)
    search = SqliteSearch(db=s._db)
    seen = 0
    for et in EntityType:
        legacy = [(h.entity_id, round(h.score, 9))
                  for h in search.search(query, entity_types={et}, limit=15)]
        unified = [(h.entity_id, round(h.score, 9))
                   for h in search.search_entries(query, kinds={et.value}, limit=15)]
        assert unified == legacy, et.value
        seen += len(legacy)
    assert seen


def test_search_entries_over_several_kinds_is_ranked_across_them(tmp_path):
    s = _sqlite(tmp_path)
    _corpus(s)
    search = SqliteSearch(db=s._db)
    hits = search.search_entries("alpha beta", limit=8)
    assert len(hits) == 8 and len({h.entity_type for h in hits}) > 1
    assert [h.score for h in hits] == sorted((h.score for h in hits), reverse=True)
    two = search.search_entries("alpha beta", kinds={"rule", "error"}, limit=50)
    assert {h.entity_type for h in two} == {EntityType.RULE, EntityType.ERROR}


def _integrity(db):
    for kind in KINDS:
        fts = entries_fts_table(kind)
        db.execute_write(f"INSERT INTO {fts}({fts}, rank) VALUES('integrity-check', 1)")


def test_the_per_kind_indexes_follow_insert_update_and_delete(tmp_path):
    s = _sqlite(tmp_path)
    search = SqliteSearch(db=s._db)
    k = s.insert_knowledge(KnowledgeRow(id=0, topic="quokka", summary="first"))
    r = s.insert_rule(RuleRow(id=0, title="quokka", keywords="k", content="c"))
    assert [h.entity_id for h in search.search_entries("quokka", kinds={"knowledge"})] == [k]
    assert [h.entity_id for h in search.search_entries("quokka", kinds={"rule"})] == [r]
    s.update_knowledge(k, topic="wombat")
    assert search.search_entries("quokka", kinds={"knowledge"}) == []
    assert [h.entity_id for h in search.search_entries("wombat", kinds={"knowledge"})] == [k]
    _integrity(s._db)
    s.delete_entry("rule", r)
    assert search.search_entries("quokka", kinds={"rule"}) == []
    _integrity(s._db)
    search.reindex()
    assert [h.entity_id for h in search.search_entries("wombat")] == [k]


_POOLED_V21 = """
DROP TRIGGER IF EXISTS entries_{k}_ai; DROP TRIGGER IF EXISTS entries_{k}_ad;
DROP TRIGGER IF EXISTS entries_{k}_au; DROP TABLE IF EXISTS entries_{k}_fts;
DROP VIEW IF EXISTS entries_{k};
"""
_POOLED_FTS = """
CREATE VIRTUAL TABLE entries_fts USING fts5(
    kind UNINDEXED, title, summary, body, tags, facets_text,
    content='entries', content_rowid='rowid', tokenize='porter unicode61');
CREATE TRIGGER entries_ai AFTER INSERT ON entries BEGIN
    INSERT INTO entries_fts(rowid, kind, title, summary, body, tags, facets_text)
    VALUES (new.rowid, new.kind, new.title, new.summary, new.body, new.tags, new.facets_text);
END;
INSERT INTO entries_fts(entries_fts) VALUES('rebuild');
UPDATE _mcm_versions SET version = 21 WHERE component = 'core';
"""


def test_v21_store_with_the_pooled_index_migrates_to_per_kind_indexes(tmp_path):
    path = str(tmp_path / "old.db")
    s = SqliteStorage(db_path=path)
    s.ensure_schema()
    _corpus(s)
    s._db.executescript("".join(_POOLED_V21.format(k=k) for k in KINDS) + _POOLED_FTS)
    s._db.commit()
    s._db.close()

    s2 = SqliteStorage(db_path=path)
    s2.ensure_schema()
    db = s2._db
    assert db.execute("SELECT version FROM _mcm_versions WHERE component='core'").fetchone()[0] \
        == CORE_VERSION >= 22
    names = {r[0] for r in db.execute("SELECT name FROM sqlite_master").fetchall()}
    assert "entries_fts" not in names and "entries_ai" not in names
    assert {entries_fts_table(k) for k in KINDS} <= names
    _integrity(db)
    search = SqliteSearch(db=db)
    for et in EntityType:
        legacy = [(h.entity_id, round(h.score, 9)) for h in search.search("alpha beta", entity_types={et}, limit=15)]
        unified = [(h.entity_id, round(h.score, 9)) for h in search.search_entries("alpha beta", kinds={et.value}, limit=15)]
        assert legacy and unified == legacy, et.value
    assert divergence(s2) == []
    assert SqliteCounters(db=db) is not None
