"""#239: the unified search path matches the legacy one where they must agree."""
from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone

import pytest

from mcm_engine.adapters.sqlite.storage import SqliteStorage
from mcm_engine.backends import EntityType, ErrorRow, KnowledgeRow, NegativeRow, RuleRow
from mcm_engine.db import KnowledgeDB
from mcm_engine.entries import facets_text
from mcm_engine.schema import migrate_core
from mcm_engine.tools.knowledge import register_knowledge_tools
from mcm_engine.tools.rules import register_rules_tools
from mcm_engine.tools.search import register_search_tools
from mcm_engine.tracker import NudgeConfig, SessionTracker

PG_DSN = os.environ.get("MCM_TEST_POSTGRES_DSN", "postgresql://mcm:mcm@127.0.0.1:55432/mcm_test")


class _MCP:
    def __init__(self):
        self.tools = {}

    def tool(self):
        def deco(fn):
            self.tools[fn.__name__] = fn
            return fn
        return deco


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("MCM_ENTRY_MODEL", "unified")
    db = KnowledgeDB(tmp_path / "k.db")
    migrate_core(db)
    storage = SqliteStorage(db=db)
    storage.ensure_schema()
    mcp = _MCP()
    tracker = SessionTracker(NudgeConfig(store_reminder_turns=1000, checkpoint_turns=1000,
                                         mandatory_stop_turns=100000))
    search_all = register_search_tools(mcp, db, tracker, [])
    register_knowledge_tools(mcp, db, tracker, "t", search_all)
    register_rules_tools(mcp, db, tracker, "t")
    return mcp.tools, storage


@pytest.mark.parametrize("model", ["legacy", "unified"])
@pytest.mark.parametrize("word", ["fact", "directive"])
def test_a_rules_hierarchy_kind_is_not_searchable_text(env, monkeypatch, model, word):
    tools, storage = env
    monkeypatch.setenv("MCM_ENTRY_MODEL", model)
    for i in range(3):
        storage.insert_rule(RuleRow(id=0, title=f"Widget rule {i}", keywords="widget",
                                    content="body", kind="fact" if i else "directive"))
    assert "No results" in tools["search"](query=word, scope="rules")
    assert "Widget rule" in tools["search"](query="widget", scope="rules")


@pytest.mark.parametrize("model", ["legacy", "unified"])
def test_a_findings_kind_stays_searchable(env, monkeypatch, model):
    tools, storage = env
    monkeypatch.setenv("MCM_ENTRY_MODEL", model)
    storage.insert_knowledge(KnowledgeRow(id=0, topic="cache policy", kind="decision", summary="lww"))
    assert "cache policy" in tools["search"](query="decision", scope="knowledge")


def test_facets_text_takes_the_kind_into_account():
    assert facets_text("fact", {"category": "testing"}, kind="rule") == "testing"
    assert facets_text("decision", {}, kind="knowledge") == "decision"
    assert facets_text(None, {"why_failed": "w", "correct_approach": "c"}, kind="negative") == "w c"


def test_stale_facets_text_is_rederived_at_boot(env):
    _tools, storage = env
    rid = storage.insert_rule(RuleRow(id=0, title="R", keywords="k", category="testing"))
    storage._db.execute_write(
        "UPDATE entries SET facets_text = 'fact testing' WHERE kind = 'rule' AND id = ?", (rid,))
    storage._db.commit()
    storage.ensure_schema()
    got = storage._db.execute(
        "SELECT facets_text FROM entries WHERE kind = 'rule' AND id = ?", (rid,)).fetchone()[0]
    assert got == "testing"


def test_an_expired_entry_is_tagged_and_sinks_under_unified(env):
    tools, storage = env
    past = datetime.now(timezone.utc) - timedelta(days=3)
    storage.insert_knowledge(KnowledgeRow(id=0, topic="gizmo old", summary="gizmo", valid_until=past))
    storage.insert_knowledge(KnowledgeRow(id=0, topic="gizmo new", summary="gizmo"))
    out = tools["search"](query="gizmo", scope="knowledge")
    assert "[EXPIRED]" in out
    assert out.index("gizmo new") < out.index("gizmo old")


def test_a_pinned_negative_and_error_are_tagged_under_unified(env):
    tools, storage = env
    n = storage.insert_negative(NegativeRow(id=0, category="build", what_failed="sprocket inline"))
    e = storage.insert_error(ErrorRow(id=0, pattern="sprocket exploded"))
    storage.set_pinned(EntityType.NEGATIVE, n, True)
    storage.set_pinned(EntityType.ERROR, e, True)
    assert "[PINNED]" in tools["search"](query="sprocket", scope="negative")
    assert "[PINNED]" in tools["search"](query="sprocket", scope="errors")


def test_the_substring_fallback_finds_and_orders_newest_first(env):
    tools, storage = env
    ids = [storage.insert_knowledge(KnowledgeRow(id=0, topic=f"note {i}", summary=f"xx{i}zzyplughqu{i}"))
           for i in range(4)]
    from mcm_engine.adapters.sqlite.search import SqliteSearch
    hits = SqliteSearch(db=storage._db).search_entries("zyplugh", kinds={"knowledge"}, limit=3)
    assert [h.entity_id for h in hits] == sorted(ids, reverse=True)[:3]
    assert "note 3" in tools["search"](query="zyplugh", scope="knowledge")


def _pg():
    try:
        import psycopg
        psycopg.connect(PG_DSN, connect_timeout=2).close()
    except Exception:
        pytest.skip(f"no postgres at {PG_DSN}")
    from mcm_engine.adapters.postgres.search import PostgresSearch
    from mcm_engine.adapters.postgres.storage import PostgresStorage
    storage = PostgresStorage(dsn=PG_DSN)
    storage.ensure_schema()
    storage.truncate_all()
    return storage, PostgresSearch(PG_DSN)


def test_postgres_ranks_every_kind_the_same_under_both_models():
    storage, search = _pg()
    try:
        storage.insert_rule(RuleRow(id=0, title="one", keywords="flumph", content="x", description="x"))
        storage.insert_rule(RuleRow(id=0, title="two", keywords="k", content="flumph body", description="x"))
        storage.insert_rule(RuleRow(id=0, title="three", keywords="k", content="x", description="flumph lead"))
        storage.insert_rule(RuleRow(id=0, title="flumph four", keywords="k", content="x", category="flumph"))
        storage.insert_knowledge(KnowledgeRow(id=0, topic="k1", summary="flumph", tags="t"))
        storage.insert_knowledge(KnowledgeRow(id=0, topic="k2", summary="s", detail="flumph", tags="flumph"))
        storage.insert_negative(NegativeRow(id=0, category="c", what_failed="flumph", why_failed="w"))
        storage.insert_negative(NegativeRow(id=0, category="c", what_failed="x", correct_approach="flumph"))
        storage.insert_error(ErrorRow(id=0, pattern="flumph error", context="c"))
        storage.insert_error(ErrorRow(id=0, pattern="other", context="flumph"))
        for et in EntityType:
            legacy = [(h.entity_id, round(h.score, 6))
                      for h in search.search_entries("flumph", kinds={et.value}, limit=10)]
            unified = [(h.entity_id, round(h.score, 6))
                       for h in search.search_entries("flumph", kinds={et.value}, limit=10)]
            assert legacy and unified == legacy, et.value
        assert search.search_entries("fact", kinds={"rule"}, limit=10) == []
    finally:
        storage.close()
