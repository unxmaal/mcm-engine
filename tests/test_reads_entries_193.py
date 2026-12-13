"""#193, first step: every read comes from ``entries`` and MCM_ENTRY_MODEL is gone.

Each test makes the old table disagree with ``entries`` by raw SQL and checks
which side answers."""
from __future__ import annotations

import os
import re
from pathlib import Path

import pytest

from mcm_engine import policies, reads, replay_queries
from mcm_engine.backends import EntityType, ErrorRow, KnowledgeRow, NegativeRow, RuleRow
from mcm_engine.replay_queries import ReplayQuery, open_context
from mcm_engine.tools import search as search_mod

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(params=["sqlite", "postgres"])
def ctx(request, tmp_path):
    if request.param == "sqlite":
        c = open_context(str(tmp_path / "k.db"))
    else:
        dsn = os.environ.get("MCM_TEST_POSTGRES_DSN")
        if not dsn:
            pytest.skip("MCM_TEST_POSTGRES_DSN not set")
        import psycopg
        with psycopg.connect(dsn, autocommit=True) as conn:
            conn.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public")
        c = open_context(dsn)
    c.backend = request.param
    return c


def _raw(c, sql: str) -> None:
    if c.backend == "sqlite":
        c.storage._db.execute_write(sql)
        c.storage._db.commit()
    else:
        import psycopg
        with psycopg.connect(os.environ["MCM_TEST_POSTGRES_DSN"], autocommit=True) as conn:
            conn.execute(sql)


def _seed(s) -> dict[str, int]:
    ids = {}
    ids["k1"] = s.insert_knowledge(KnowledgeRow(
        id=0, topic="mahjong timer", summary="turn clock", detail="body", project="p1"))
    ids["k2"] = s.insert_knowledge(KnowledgeRow(id=0, topic="mahjong scoring", summary="old way"))
    ids["n1"] = s.insert_negative(NegativeRow(
        id=0, category="measurement", what_failed="counted quokka sets", why_failed="order"))
    ids["e1"] = s.insert_error(ErrorRow(id=0, pattern="wombat database is locked", context="wal"))
    ids["r1"] = s.insert_rule(RuleRow(
        id=0, title="Nudge deadlock fix", keywords="nudge", content="# numbat body",
        file_path="rules/x.md", content_hash="hash-entries"))
    ids["r2"] = s.insert_rule(RuleRow(id=0, title="Second rule", keywords="second", content="b"))
    return ids


# ---- the lookups that still read the old tables ---------------------------------

def test_topic_and_kind_lookup_reads_entries(ctx):
    s, ids = ctx.storage, _seed(ctx.storage)
    _raw(ctx, f"UPDATE knowledge SET topic = 'legacy topic' WHERE id = {ids['k1']}")
    assert s.find_knowledge_by_topic_kind("mahjong timer", "finding").id == ids["k1"]
    assert s.find_knowledge_by_topic_kind("legacy topic", "finding") is None
    assert s.find_knowledge_by_topic_kind("mahjong timer", "decision") is None


def test_similar_knowledge_reads_entries(ctx):
    s, ids = ctx.storage, _seed(ctx.storage)
    _raw(ctx, "DELETE FROM knowledge")
    got = s.find_similar_knowledge("mahjong timer")
    assert got is not None and got.id == ids["k1"] and got.topic == "mahjong timer"
    assert s.find_similar_knowledge("zzqqxx") is None


@pytest.mark.gauntlet(
    "state-is-whichever-row-came-last",
    site="src/mcm_engine/adapters/sqlite/storage.py:SqliteStorage.find_similar_knowledge")
def test_similar_knowledge_takes_the_newest_of_equal_matches(ctx):
    s = ctx.storage
    first = s.insert_knowledge(KnowledgeRow(id=0, topic="pangolin note", summary="same text"))
    second = s.insert_knowledge(KnowledgeRow(id=0, topic="pangolin note", summary="same text"))
    s.update_entry("knowledge", first, hit_count=3)   # a later write to the older row
    assert second > first and s.find_similar_knowledge("pangolin").id == second


def test_rule_lookups_read_entries(ctx):
    s, ids = ctx.storage, _seed(ctx.storage)
    _raw(ctx, "UPDATE rules SET title = 'legacy title', content_hash = 'hash-legacy', "
              f"file_path = 'rules/legacy.md' WHERE id = {ids['r1']}")
    assert s.find_rule_by_title("Nudge deadlock fix").id == ids["r1"]
    assert s.find_rule_by_title("legacy title") is None
    assert s.find_rule_by_file_path("rules/x.md").id == ids["r1"]
    assert s.find_rule_by_file_path("rules/legacy.md") is None
    assert s.find_rule_by_content_hash("hash-entries").id == ids["r1"]
    assert s.find_rule_by_content_hash("hash-legacy") is None
    assert s.find_rule_by_content_hash("") is None
    with_paths = s.list_rules_with_file_paths()
    assert [(r.id, r.file_path) for r in with_paths] == [(ids["r1"], "rules/x.md")]


def test_content_hash_lookup_skips_archived_and_superseded(ctx):
    s, ids = ctx.storage, _seed(ctx.storage)
    s.soft_delete_rule(ids["r1"])
    assert s.find_rule_by_content_hash("hash-entries") is None
    s.restore_rule(ids["r1"])
    assert s.find_rule_by_content_hash("hash-entries").id == ids["r1"]
    s.supersede_rule(ids["r1"], ids["r2"], "t")
    assert s.find_rule_by_content_hash("hash-entries") is None


def test_rule_lists_read_entries(ctx):
    s, ids = ctx.storage, _seed(ctx.storage)
    s.set_rule_metadata(ids["r2"], importance=2)
    s.soft_delete_rule(ids["r1"])
    TRUE = "TRUE" if ctx.backend == "postgres" else "1"
    _raw(ctx, f"UPDATE rules SET importance = 0, archived = {TRUE} WHERE id = {ids['r2']}")
    _raw(ctx, f"UPDATE rules SET importance = 2, archived = NOT {TRUE} WHERE id = {ids['r1']}")
    assert [r.id for r in s.list_rules()] == [ids["r2"]]
    assert [r.id for r in s.list_rules(min_importance=2)] == [ids["r2"]]
    assert [r.id for r in s.list_rules(include_archived=True)] == [ids["r2"], ids["r1"]]
    assert [r.id for r in s.list_rules(include_archived=True, limit=1)] == [ids["r2"]]
    assert [r.id for r in s.list_archived_rules()] == [ids["r1"]]


def test_list_rules_never_lists_a_recalled_rule(ctx):
    s, ids = ctx.storage, _seed(ctx.storage)
    s.update_entry("rule", ids["r1"], status="recalled")
    assert [r.id for r in s.list_rules(include_archived=True)] == [ids["r2"]]


def test_knowledge_counts_read_entries(ctx):
    s, ids = ctx.storage, _seed(ctx.storage)
    old = "datetime('now', '-200 days')" if ctx.backend == "sqlite" else "now() - interval '200 days'"
    _raw(ctx, f"UPDATE entries SET created_at = {old} WHERE kind = 'knowledge' AND id = {ids['k2']}")
    assert s.count_recent_knowledge(7) == 1
    assert s.count_stale_knowledge(90) == 1
    _raw(ctx, f"UPDATE entries SET pinned = (1 = 1) WHERE kind = 'knowledge' AND id = {ids['k2']}")
    assert s.count_stale_knowledge(90) == 0
    _raw(ctx, "DELETE FROM knowledge")
    assert s.count_recent_knowledge(7) == 1


# ---- the switch is gone ------------------------------------------------------------

def test_the_env_var_no_longer_selects_a_read_path(ctx, monkeypatch):
    s, ids = ctx.storage, _seed(ctx.storage)
    monkeypatch.setenv("MCM_ENTRY_MODEL", "legacy")
    _raw(ctx, f"UPDATE rules SET title = 'legacy title' WHERE id = {ids['r1']}")
    _raw(ctx, "DELETE FROM errors")
    assert reads.find_by_id(s, EntityType.RULE, ids["r1"]).title == "Nudge deadlock fix"
    assert reads.entry_exists(s, EntityType.ERROR, ids["e1"])
    assert [r.id for r in reads.iter_rows(s, EntityType.ERROR)] == [ids["e1"]]
    assert [r.id for r in reads.page_rows(s, EntityType.ERROR)] == [ids["e1"]]
    assert reads.count_by_type(s, EntityType.ERROR) == 1
    assert policies.read_entry(s, EntityType.RULE, ids["r1"]).title == "Nudge deadlock fix"


def test_search_reads_entries_whatever_the_env_says(ctx, monkeypatch):
    ids = _seed(ctx.storage)
    monkeypatch.setenv("MCM_ENTRY_MODEL", "legacy")
    for table in ("knowledge", "negative_knowledge", "errors", "rules"):
        _raw(ctx, f"DELETE FROM {table}")
    for word, want in (("mahjong", ("KNOWLEDGE", ids["k1"])), ("quokka", ("NEGATIVE", ids["n1"])),
                       ("wombat", ("ERROR", ids["e1"])), ("numbat", ("RULE", ids["r1"]))):
        got: list = []
        search_mod._search_all_scopes(
            ctx.search, ctx.storage, ctx.counters, word, 10, [], min_rank=0.0, project="",
            entity_types=search_mod._SCOPE_MAP["all"], ids_out=got)
        assert want in [tuple(i) for i in got], (word, got)


def test_related_rules_read_entries(ctx, monkeypatch):
    from mcm_engine.backends import RelationRow

    s, ids = ctx.storage, _seed(ctx.storage)
    s.insert_relation(RelationRow(
        id=0, source_type=EntityType.RULE, source_id=ids["r1"],
        target_type=EntityType.RULE, target_id=ids["r2"], relation="related"))
    _raw(ctx, "DELETE FROM rules")
    monkeypatch.setenv("MCM_ENTRY_MODEL", "legacy")
    out = search_mod._spread_related_rules(
        [(1.0, "x", ids["r1"])], s, ctx.counters, include_archived=False, cap=3)
    assert len(out) == 1 and f"[RULE #{ids['r2']}][related]" in out[0]


def test_removed_names():
    for name in ("use_unified", "entry_model", "ENTRY_MODELS", "DEFAULT_ENTRY_MODEL"):
        assert not hasattr(policies, name), name
    assert not hasattr(reads, "LEGACY_ONLY_READS")
    for kind in ("knowledge", "rule", "negative", "error"):
        assert not hasattr(search_mod, f"_score_and_format_{kind}"), kind


def test_nothing_shipped_mentions_the_env_var():
    hits = []
    paths = [*sorted((ROOT / "src").rglob("*.py")), ROOT / ".github/workflows/ci.yml",
             ROOT / "examples/docker-compose.yml", ROOT / "deploy/helm/mcm-engine/values.yaml",
             ROOT / "deploy/helm/mcm-engine/templates/configmap.yaml"]
    for p in paths:
        text = p.read_text(encoding="utf-8")
        if re.search(r"MCM_ENTRY_MODEL|entryModel|entry_model", text):
            hits.append(str(p.relative_to(ROOT)))
    assert hits == []


def test_local_recall_reads_entries(ctx, monkeypatch, tmp_path):
    from mcm_engine import wiring
    from mcm_engine.hooks import mcp_enforcement as enf

    ids = _seed(ctx.storage)
    _raw(ctx, "DELETE FROM rules")
    monkeypatch.setenv("MCM_PROJECT_NAME", "t")
    monkeypatch.setattr(wiring, "build_verified_context", lambda config: ctx)
    assert enf._local_recall("numbat", tmp_path) == ("Nudge deadlock fix", "rules/x.md")
    assert enf._local_recall("zzqqxx", tmp_path) is None
    assert ids["r1"]


# ---- replay runs one read path ------------------------------------------------------

def _queries(ids):
    return [
        ReplayQuery("search", {"query": "mahjong", "scope": "all"}, "t.jsonl", 1),
        ReplayQuery("search", {"query": "zzqqxx"}, "t.jsonl", 2),
        ReplayQuery("report_error", {"error_text": "wombat database is locked"}, "t.jsonl", 3),
        ReplayQuery("get_entry", {"entity_type": "rule", "entry_id": ids["r1"]}, "t.jsonl", 4),
        ReplayQuery("get_entry", {"entity_type": "rule", "entry_id": 999}, "t.jsonl", 5),
        ReplayQuery("read_rule", {"file_path": "rules/x.md"}, "t.jsonl", 6),
    ]


def test_replay_runs_each_query_once_and_reports_one_side(ctx, monkeypatch):
    ids = _seed(ctx.storage)
    calls = []
    real = replay_queries._ranked_ids
    monkeypatch.setattr(replay_queries, "_ranked_ids",
                        lambda *a, **k: (calls.append(a[1].seq), real(*a, **k))[1])
    report = replay_queries.replay(ctx, _queries(ids), store="s").as_dict()
    assert calls == [1, 2, 3]
    assert report["counts"] == {"search": 2, "report_error": 1, "get_entry": 2, "read_rule": 1}
    assert report["results"]["search"] == {"n": 2, "empty": 1, "empty_share": 0.5}
    assert report["results"]["get_entry"] == {"n": 2, "missing": 1, "missing_share": 0.5}
    assert report["results"]["read_rule"] == {"n": 1, "missing": 0, "missing_share": 0.0}
    ranked = {r["seq"]: [tuple(i) for i in r["ids"]] for r in report["ranked"]}
    assert set(ranked) == {1, 2, 3} and ranked[2] == []
    assert ("KNOWLEDGE", ids["k1"]) in ranked[1]
    assert "agreement" not in report and "disagreements" not in report
    assert "legacy" not in str(report)
    text = replay_queries.format_report(replay_queries.replay(ctx, _queries(ids), store="s"))
    assert "legacy" not in text and "unified" not in text


def test_replay_does_not_move_hit_counts(ctx):
    ids = _seed(ctx.storage)
    before = ctx.storage.find_entry("knowledge", ids["k1"]).hit_count
    replay_queries.replay(ctx, _queries(ids), store="s")
    ctx.counters.flush()
    assert ctx.storage.find_entry("knowledge", ids["k1"]).hit_count == before


def test_two_replays_of_one_store_compare_identical(ctx):
    ids = _seed(ctx.storage)
    a = replay_queries.replay(ctx, _queries(ids), store="s").as_dict()
    b = replay_queries.replay(ctx, _queries(ids), store="s").as_dict()
    cmp = replay_queries.compare_reports(a, b)
    assert cmp["search"]["identical"] == 1.0 and cmp["report_error"]["identical"] == 1.0
