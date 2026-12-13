"""The entries read path (issue #181): what the tools return for a fixed
store, including the facet-only matches (negative why, error root cause, rule
category). The expected hits were recorded while the old per-table path still
ran beside it and returned the same output (#193 removed that path).
"""
from __future__ import annotations

import re

import pytest

from mcm_engine.adapters.sqlite.counters import SqliteCounters
from mcm_engine.adapters.sqlite.storage import SqliteStorage
from mcm_engine.backends import EntityType, ErrorRow, KnowledgeRow, NegativeRow, RuleRow, SearchHit
from mcm_engine.db import KnowledgeDB
from mcm_engine.entries import mirror_entry
from mcm_engine.schema import migrate_core
from mcm_engine.tools import search as search_mod
from mcm_engine.tools.knowledge import register_knowledge_tools
from mcm_engine.tools.relations import _entry_label, register_relations_tools
from mcm_engine.tools.rules import register_rules_tools
from mcm_engine.tools.search import register_search_tools
from mcm_engine.tools.session import register_session_tools
from mcm_engine.tracker import NudgeConfig, SessionTracker


class _FakeMCP:
    def __init__(self):
        self.tools = {}

    def tool(self):
        def deco(fn):
            self.tools[fn.__name__] = fn
            return fn
        return deco


def _seed(s: SqliteStorage) -> dict[str, int]:
    ids = {}
    ids["k1"] = s.insert_knowledge(KnowledgeRow(
        id=0, topic="mahjong timer", summary="turn clock", detail="the body text",
        tags="mj,timer", kind="finding", project="p1", rationale="because",
        references=[{"type": "file", "target": "x.py:1"}]))
    ids["k2"] = s.insert_knowledge(KnowledgeRow(
        id=0, topic="mahjong scoring", summary="old way", kind="decision"))
    s.supersede_knowledge(ids["k2"], ids["k1"])
    ids["n1"] = s.insert_negative(NegativeRow(
        id=0, category="measurement", what_failed="counted sets",
        why_failed="zebra counts hide order " * 20, correct_approach="compare rankings",
        severity="high", project="p1"))
    ids["e1"] = s.insert_error(ErrorRow(
        id=0, pattern="database is locked", context="wal checkpoint",
        root_cause="giraffe contention", fix="retry once", tags="sqlite"))
    ids["r1"] = s.insert_rule(RuleRow(
        id=0, title="Nudge deadlock fix", keywords="nudge,deadlock", content="# body",
        description="desc", category="okapi", file_path="rules/x.md"))
    ids["r2"] = s.insert_rule(RuleRow(id=0, title="Archived nudge", keywords="nudge",
                                      content="b", description="d"))
    s.soft_delete_rule(ids["r2"])
    ids["r3"] = s.insert_rule(RuleRow(id=0, title="Recalled nudge", keywords="nudge", content="b"))
    s._db.execute_write("UPDATE rules SET status = 'recalled' WHERE id = ?", (ids["r3"],))
    s._db.commit()
    with s.transaction():
        mirror_entry(s, EntityType.RULE, ids["r3"])
    ids["r4"] = s.insert_rule(RuleRow(id=0, title="Superseded nudge", keywords="nudge", content="b"))
    s.supersede_rule(ids["r4"], ids["r1"], "t")
    ids["r5"] = s.insert_rule(RuleRow(id=0, title="Linked rule", keywords="unrelatedword",
                                      content="b", description="linked"))
    s.set_pinned(EntityType.RULE, ids["r1"], True)
    s.set_pinned(EntityType.KNOWLEDGE, ids["k1"], True)
    s.record_outcome(ids["r1"], "judge", True)
    s.set_rule_metadata(ids["r1"], importance=2, scope="universal", actor="t")
    return ids


@pytest.fixture
def env(tmp_path):
    db = KnowledgeDB(str(tmp_path / "k.db"))
    migrate_core(db)
    s = SqliteStorage(db=db)
    s.ensure_schema()
    ids = _seed(s)
    tracker = SessionTracker(NudgeConfig(
        store_reminder_turns=1000, checkpoint_turns=1000, mandatory_stop_turns=2000,
    ))
    mcp = _FakeMCP()
    root = tmp_path / "proj"
    (root / "rules").mkdir(parents=True)
    search_all = register_search_tools(mcp, db, tracker, [])
    register_knowledge_tools(mcp, db, tracker, "proj", search_all)
    register_session_tools(mcp, db, tracker, "proj", [])
    register_rules_tools(mcp, db, tracker, "proj")
    register_relations_tools(mcp, db, tracker)
    mcp.tools["link_knowledge"](source_type="rule", source_id=ids["r1"], target_type="rule",
                                target_id=ids["r5"], relation="supports")
    return mcp.tools, s, ids


EXPECTED = [
    ['KNOWLEDGE:1'],
    ['KNOWLEDGE:2', 'KNOWLEDGE:1'],
    ['KNOWLEDGE:1'],
    ['KNOWLEDGE:1'],
    [],
    ['RULE:1'],
    ['RULE:1', 'RULE:4', 'RULE:2'],
    ['RULE:1'],
    ['NEGATIVE:1'],
    ['NEGATIVE:1'],
    ['ERROR:1'],
    ['RULE:1'],
    ['ERROR:1'],
    ['NEGATIVE:1'],
    [],
]

QUERIES = [
    dict(query="mahjong"),
    dict(query="mahjong", include_archived=True),
    dict(query="mahjong", detail="full"),
    dict(query="mahjong", project="p1"),
    dict(query="mahjong", project="other"),
    dict(query="nudge"),
    dict(query="nudge", include_archived=True),
    dict(query="nudge", scope="rules", detail="full"),
    dict(query="zebra"),                      # negative why_failed only
    dict(query="zebra", detail="full"),
    dict(query="giraffe"),                    # error root_cause only
    dict(query="okapi"),                      # rule category only
    dict(query="locked", scope="errors"),
    dict(query="measurement", scope="negative"),
    dict(query="nothing-matches-this"),
]


_TAG = re.compile(r"^\[([A-Z]+)(?:/[A-Z]+)? #(\d+)\]", re.M)


@pytest.mark.parametrize("n", range(len(QUERIES)))
def test_search_returns_the_recorded_hits(env, n):
    tools, _, ids = env
    out = tools["search"](**QUERIES[n])
    got = [f"{k}:{i}" for k, i in _TAG.findall(out)]
    # The pinned, live hit leads. The order of the rest turns on row age to the
    # second, so only their set is recorded.
    assert got[:1] == EXPECTED[n][:1] and sorted(got) == sorted(EXPECTED[n])


def test_search_reads_through_find_entry(env, monkeypatch):
    tools, s, ids = env
    calls = []
    real = s.find_entry

    def spy(kind, eid):
        calls.append((kind, eid))
        return real(kind, eid)
    monkeypatch.setattr(s, "find_entry", spy)
    # the tools were registered on a Context built from the same db; patch the
    # class method so every instance is covered
    monkeypatch.setattr(SqliteStorage, "find_entry", lambda self, k, i: spy(k, i))
    out = tools["search"](query="mahjong")
    assert "[KNOWLEDGE/FINDING #" in out
    assert ("knowledge", ids["k1"]) in calls


def test_facets_are_searchable(env, monkeypatch):
    _, s, ids = env
    from mcm_engine.adapters.sqlite.search import SqliteSearch
    search = SqliteSearch(db=s._db)
    hits = search.search_entries("giraffe", kinds={"error"})
    assert [(h.entity_type, h.entity_id) for h in hits] == [(EntityType.ERROR, ids["e1"])]
    assert search.search_entries("giraffe", kinds={"rule"}) == []
    hits = search.search_entries("okapi")
    assert [(h.entity_type, h.entity_id) for h in hits] == [(EntityType.RULE, ids["r1"])]
    # the knowledge kind is indexed like the legacy knowledge_fts did
    assert [h.entity_id for h in search.search_entries("decision", kinds={"knowledge"})] == [ids["k2"]]


def test_facets_text_is_backfilled_for_rows_written_before_the_column(tmp_path):
    path = str(tmp_path / "k.db")
    s = SqliteStorage(db_path=path)
    s.ensure_schema()
    e = s.insert_error(ErrorRow(id=0, pattern="p", root_cause="wombat root"))
    s._db.execute_write("UPDATE entries SET facets_text = NULL WHERE kind = 'error'")
    s._db.commit()
    from mcm_engine.adapters.sqlite.search import SqliteSearch
    s2 = SqliteStorage(db_path=path)
    s2.ensure_schema()
    assert [h.entity_id for h in SqliteSearch(db=s2._db).search_entries("wombat")] == [e]
