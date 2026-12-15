"""#275: a recalled entry leaves ``entries`` for the quarantine table. No read
path serves it, the fix loop can still read it, and it can be erased or put
back."""
from __future__ import annotations

import json
import shutil
import sqlite3
from pathlib import Path

import pytest

from mcm_engine.backends import (
    EntityType, ErrorRow, KnowledgeRow, NegativeRow, RelationRow, RuleRow,
)
from mcm_engine.entries import entry_hash
from mcm_engine.replay_queries import open_context
from mcm_engine.tools.cognition import register_cognition_tools
from mcm_engine.tools.corpus import register_corpus_tools
from mcm_engine.tools.decisions import register_decisions_tools
from mcm_engine.tools.knowledge import register_knowledge_tools
from mcm_engine.tools.metrics import register_metrics_tools
from mcm_engine.tools.relations import register_relations_tools
from mcm_engine.tools.rules import register_rules_tools
from mcm_engine.tools.search import register_search_tools
from mcm_engine.tools.session import register_session_tools
from mcm_engine.tracker import NudgeConfig, SessionTracker

from .test_entries_only_193 import BACKENDS, _dsn, _new_store, _pg_exec, _raw
from .test_integrity_272 import _db_errors, _state, _store_v23

FIXTURES = Path(__file__).parent / "fixtures"
MARK = "zzquarantined"
LEAK = MARK + " "  # every marked text field reads "zzquarantined <word>"; an echoed query does not
KINDS = ("knowledge", "negative", "error", "rule")


class _FakeMCP:
    def __init__(self):
        self.tools = {}

    def tool(self):
        def deco(fn):
            self.tools[fn.__name__] = fn
            return fn
        return deco


def _tools(ctx) -> dict:
    mcp, tracker = _FakeMCP(), SessionTracker(NudgeConfig())
    search_all = register_search_tools(mcp, ctx, tracker, [], "proj")
    register_knowledge_tools(mcp, ctx, tracker, "proj", search_all)
    register_session_tools(mcp, ctx, tracker, "proj", [])
    register_rules_tools(mcp, ctx, tracker, "proj")
    register_relations_tools(mcp, ctx, tracker)
    register_decisions_tools(mcp, ctx, tracker, project_name="proj")
    register_corpus_tools(mcp, ctx, tracker)
    register_metrics_tools(mcp, ctx, tracker, project_name="proj")
    register_cognition_tools(mcp, ctx, "proj")
    return mcp.tools


@pytest.fixture(params=BACKENDS)
def env(request, tmp_path):
    store = _new_store(request.param, tmp_path)
    ctx = open_context(store)
    ctx.store, ctx.backend = store, request.param
    return ctx, _tools(ctx)


def _row(m: str) -> str:
    row = {"tool": "Bash", "action": "deny", "reason": f"{m} row", "when": {"program": ["x"]}}
    return f"```mcm-trigger\n{json.dumps(row)}\n```\n"


def _marked(s, kind: str) -> tuple[int, int]:
    """One entry of ``kind`` with the marker in every text field, pinned, plus
    a plain neighbour it is related to. Returns (marked id, neighbour id)."""
    m = MARK
    if kind == "knowledge":
        eid = s.insert_knowledge(KnowledgeRow(
            id=0, topic=f"{m} topic", summary=f"{m} summary", detail=f"{m} detail", tags=m,
            rationale=f"{m} why", alternatives=f"{m} alt", project="proj"))
        other = s.insert_knowledge(KnowledgeRow(id=0, topic="plain", summary="plain"))
    elif kind == "negative":
        eid = s.insert_negative(NegativeRow(
            id=0, category=f"{m} cat", what_failed=f"{m} what", why_failed=f"{m} why",
            correct_approach=f"{m} fix", project="proj"))
        other = s.insert_negative(NegativeRow(id=0, category="plain", what_failed="plain"))
    elif kind == "error":
        eid = s.insert_error(ErrorRow(
            id=0, pattern=f"{m} pattern", context=f"{m} ctx", root_cause=f"{m} cause",
            fix=f"{m} fix", tags=m, project="proj"))
        other = s.insert_error(ErrorRow(id=0, pattern="plain"))
    else:
        eid = s.insert_rule(RuleRow(
            id=0, title=f"{m} title", keywords=m, content=f"# {m} body\n{_row(m)}", description=f"{m} desc",
            category=m, file_path=f"rules/{m}.md", content_hash="h", importance=2))
        other = s.insert_rule(RuleRow(id=0, title="plain", keywords="plain", content="plain"))
    et = EntityType(kind)
    s.set_pinned(et, eid, True)
    s.insert_relation(RelationRow(id=0, source_type=et, source_id=other, target_type=et,
                                  target_id=eid, relation="related"))
    return eid, other


def _reads(kind: str, eid: int, other: int) -> dict:
    """Every tool that returns stored text, with a call that would show the entry."""
    return {
        "search": dict(query=MARK, detail="full", include_archived=True, limit=50),
        "report_error": dict(error_text=MARK),
        "get_entry": dict(entity_type=kind, entry_id=eid),
        "scroll_entries": dict(entity_type=kind),
        "list_rules": dict(include_archived=True),
        "export_rules": {},
        "list_triggers": {},
        "read_rule": dict(file_path=f"rules/{MARK}.md"),
        "get_related": dict(entry_type=kind, entry_id=other),
        "trace_chain": dict(entry_type=kind, entry_id=other, direction="both"),
        "session_start": {},
        "get_resume_context": {},
        "session_summary": {},
        "find_duplicate_entries": dict(entity_type=kind),
        "find_conflicting_entries": dict(entity_type=kind),
        "find_duplicate_rules": {},
        "find_conflicting_rules": {},
        "consolidation_report": {},
        "recall_events": {},
        "session_metrics_report": {},
        "cognition_candidates": dict(watched=[f"{kind}#{eid}", f"{kind}#{other}"]),
    }


# Tools that write, or return nothing stored. A new tool must be put in one list.
NOT_READS = {
    "add_knowledge", "add_negative", "add_rule", "import_rules", "kb_recall", "link_knowledge",
    "pin_item", "promote_to_rule", "recall_entry", "record_decision", "record_session_metrics",
    "reinforce_knowledge", "reinforce_rule", "report_outcome", "restore_rule", "sanitize_corpus",
    "sanitize_knowledge", "save_snapshot", "session_handoff", "set_rule_metadata",
    "sift_candidates", "supersede_knowledge", "supersede_rule", "sync_rules", "unlink_knowledge",
    "unpin_item", "unsupersede_knowledge", "unsupersede_rule",
    "mark_quarantine_filed", "restore_entry",
    "list_quarantine",  # the one tool that is meant to show a quarantined entry
}


def test_every_tool_is_classified_as_a_read_or_not(env):
    _, tools = env
    assert set(tools) == set(_reads("rule", 1, 2)) | NOT_READS


@pytest.mark.parametrize("kind", KINDS)
def test_no_read_tool_serves_a_recalled_entry(env, kind):
    ctx, tools = env
    eid, other = _marked(ctx.storage, kind)
    assert LEAK in tools["search"](query=MARK, detail="full")
    assert (LEAK in tools["list_triggers"]()) == (kind == "rule")
    out = tools["recall_entry"](entity_type=kind, entry_id=eid, reason="held a secret",
                                principal="sweeper")
    assert "quarantine" in out.lower(), out
    for name, kwargs in _reads(kind, eid, other).items():
        got = tools[name](**kwargs)
        assert LEAK not in got, (name, got[:300])
    assert "NOT_FOUND" in tools["get_entry"](entity_type=kind, entry_id=eid)
    assert ctx.storage.find_entry(kind, eid) is None
    view = {"knowledge": "knowledge", "negative": "negative_knowledge", "error": "errors",
            "rule": "rules"}[kind]
    assert _raw(ctx.store, f"SELECT COUNT(*) FROM {view} WHERE id = {eid}", fetch=True)[0][0] == 0
    # its relations went with it
    assert ctx.storage.count_relations() == 0


@pytest.mark.parametrize("kind", KINDS)
def test_the_quarantined_row_is_the_entry_as_it_was(env, kind):
    ctx, tools = env
    eid, _ = _marked(ctx.storage, kind)
    before = ctx.storage.find_entry(kind, eid)
    tools["recall_entry"](entity_type=kind, entry_id=eid, reason="why", principal="sweeper")
    q = ctx.storage.find_quarantined(kind, eid)
    assert entry_hash(q.entry) == entry_hash(before)
    assert (q.recalled_by, q.reason, q.issue_ref, q.erased_at) == ("sweeper", "why", None, None)
    assert q.recalled_at is not None and len(q.relations) == 1
    listed = tools["list_quarantine"]()
    assert MARK in listed and f"{kind} #{eid}" in listed and "why" in listed


def test_a_recall_that_fails_part_way_leaves_the_entry_and_no_quarantine_row(env, monkeypatch):
    ctx, tools = env
    eid, _ = _marked(ctx.storage, "rule")
    before = entry_hash(ctx.storage.find_entry("rule", eid))

    def boom(*a, **k):
        raise RuntimeError("synthetic failure after the copy")

    monkeypatch.setattr(type(ctx.storage), "delete_entry", boom)
    out = tools["recall_entry"](entity_type="rule", entry_id=eid, reason="r")
    assert "failed" in out
    monkeypatch.undo()
    assert entry_hash(ctx.storage.find_entry("rule", eid)) == before
    assert ctx.storage.find_quarantined("rule", eid) is None
    assert ctx.storage.count_relations() == 1


def test_recalling_what_is_not_there_says_so(env):
    ctx, tools = env
    eid, _ = _marked(ctx.storage, "error")
    assert "NOT_FOUND" in tools["recall_entry"](entity_type="error", entry_id=eid + 50)
    tools["recall_entry"](entity_type="error", entry_id=eid, reason="r")
    again = tools["recall_entry"](entity_type="error", entry_id=eid, reason="r")
    assert "already" in again and "quarantine" in again
    assert len(ctx.storage.list_quarantine()) == 1


@pytest.mark.parametrize("kind", KINDS)
def test_restore_puts_the_same_entry_back_under_the_same_id(env, kind):
    ctx, tools = env
    eid, other = _marked(ctx.storage, kind)
    before = entry_hash(ctx.storage.find_entry(kind, eid))
    tools["recall_entry"](entity_type=kind, entry_id=eid, reason="mistake")
    out = tools["restore_entry"](entity_type=kind, entry_id=eid)
    assert "Restored" in out, out
    assert entry_hash(ctx.storage.find_entry(kind, eid)) == before
    assert ctx.storage.find_quarantined(kind, eid) is None
    rel = [(r.source_id, r.target_id) for r in ctx.storage.iter_relations()]
    assert rel == [(other, eid)]
    assert LEAK in tools["search"](query=MARK, detail="full")


def test_filing_stamps_the_issue_and_erase_leaves_no_text(env):
    ctx, tools = env
    eid, _ = _marked(ctx.storage, "knowledge")
    tools["recall_entry"](entity_type="knowledge", entry_id=eid, reason="token in detail",
                          principal="sweeper")
    assert f"knowledge #{eid}" in tools["list_quarantine"](unfiled_only=True)
    out = tools["mark_quarantine_filed"](entity_type="knowledge", entry_id=eid,
                                         issue_ref="group/sieve#12", erase=False)
    assert "group/sieve#12" in out
    assert f"knowledge #{eid}" not in tools["list_quarantine"](unfiled_only=True)
    assert MARK in tools["list_quarantine"](unfiled_only=False)
    out = tools["mark_quarantine_filed"](entity_type="knowledge", entry_id=eid,
                                         issue_ref="group/sieve#12", erase=True)
    assert "erased" in out.lower()
    q = ctx.storage.find_quarantined("knowledge", eid)
    assert q.entry is None and q.relations == [] and q.erased_at is not None
    assert (q.issue_ref, q.reason, q.recalled_by) == ("group/sieve#12", "token in detail", "sweeper")
    row = _raw(ctx.store, f"SELECT * FROM quarantine WHERE kind = 'knowledge' AND id = {eid}",
               fetch=True)
    assert MARK not in json.dumps(row, default=str)
    assert MARK not in tools["list_quarantine"](unfiled_only=False)
    assert "erased" in tools["restore_entry"](entity_type="knowledge", entry_id=eid)
    assert ctx.storage.find_entry("knowledge", eid) is None


def test_erase_is_the_default_when_filing(env):
    ctx, tools = env
    eid, _ = _marked(ctx.storage, "negative")
    tools["recall_entry"](entity_type="negative", entry_id=eid, reason="r")
    tools["mark_quarantine_filed"](entity_type="negative", entry_id=eid, issue_ref="x#1")
    assert ctx.storage.find_quarantined("negative", eid).entry is None


def test_filing_what_is_not_quarantined_says_so(env):
    _, tools = env
    assert "NOT_FOUND" in tools["mark_quarantine_filed"](entity_type="rule", entry_id=9,
                                                         issue_ref="x#1")
    assert "NOT_FOUND" in tools["restore_entry"](entity_type="rule", entry_id=9)


def test_the_chain_a_recalled_entry_superseded_is_named_and_can_go_with_it(env):
    ctx, tools = env
    s = ctx.storage
    a = s.insert_rule(RuleRow(id=0, title=f"{MARK} first wording", keywords="k", content="a"))
    b = s.insert_rule(RuleRow(id=0, title=f"{MARK} second wording", keywords="k", content="b"))
    c = s.insert_rule(RuleRow(id=0, title=f"{MARK} third wording", keywords="k", content="c"))
    assert s.supersede_rule(a, b, "t") and s.supersede_rule(b, c, "t")
    out = tools["recall_entry"](entity_type="rule", entry_id=c, reason="secret")
    assert f"rule #{b}" in out and f"rule #{a}" in out and "chain=True" in out
    assert s.find_entry("rule", a) is not None and s.find_entry("rule", b) is not None
    assert "Restored" in tools["restore_entry"](entity_type="rule", entry_id=c)
    out = tools["recall_entry"](entity_type="rule", entry_id=c, reason="secret", chain=True)
    assert all(s.find_entry("rule", i) is None for i in (a, b, c)), out
    assert sorted(q.id for q in s.list_quarantine()) == [a, b, c]
    assert LEAK not in tools["search"](query=MARK, detail="full", include_archived=True)


def test_kb_recall_quarantines_too(env):
    ctx, tools = env
    eid, _ = _marked(ctx.storage, "knowledge")
    out = tools["kb_recall"](claim_id=eid, reason="r", principal="gov")
    assert "quarantine" in out.lower()
    assert ctx.storage.find_entry("knowledge", eid) is None
    assert ctx.storage.find_quarantined("knowledge", eid).recalled_by == "gov"


def test_recalled_is_no_longer_a_status(env):
    from mcm_engine.schema import ENTRY_STATUSES
    ctx, _ = env
    assert ENTRY_STATUSES == ("active", "superseded")
    rid = ctx.storage.insert_rule(RuleRow(id=0, title="r", keywords="k"))
    with pytest.raises(_db_errors()):
        ctx.storage.update_entry("rule", rid, touch=False, status="recalled")


# ---- stores that already hold a recalled rule -----------------------------------------

def _store_v24(backend: str, tmp_path) -> str:
    if backend == "sqlite":
        path = tmp_path / "v24.sqlite"
        shutil.copy(FIXTURES / "store_5_0_v24.sqlite", path)
        return str(path)
    _pg_exec("DROP SCHEMA public CASCADE; CREATE SCHEMA public")
    _pg_exec((FIXTURES / "store_5_0_v24.pg.sql").read_text())
    return _dsn()


@pytest.mark.parametrize("origin", ["v23", "v24"])
@pytest.mark.parametrize("backend", BACKENDS)
def test_a_rule_recalled_before_this_version_moves_to_quarantine_at_start(backend, origin, tmp_path):
    from mcm_engine.integrity import preflight
    from mcm_engine.schema import CORE_VERSION
    store = (_store_v23 if origin == "v23" else _store_v24)(backend, tmp_path)
    _raw(store, "UPDATE entries SET status = 'recalled' WHERE kind = 'rule' AND id = 4")
    before = _state(store)
    report = preflight(store)
    assert _state(store) == before
    assert report.ok and report.to_version == CORE_VERSION
    assert report.summary["recalled rule moved to quarantine"] == 1
    assert any("rule #4" in line for line in report.named)
    ctx = open_context(store)
    s = ctx.storage
    assert s.find_entry("rule", 4) is None
    q = s.find_quarantined("rule", 4)
    assert q.entry.title == "Plain rule" and q.recalled_by == "upgrade"
    assert s.count_entries("rule") == 3
    with pytest.raises(_db_errors()):
        s.update_entry("rule", 1, touch=False, status="recalled")
    # a second start has nothing left to move
    assert open_context(store).storage.integrity_report.summary.get(
        "recalled rule moved to quarantine") is None


def test_sqlite_recall_needs_no_postgres(tmp_path):
    ctx = open_context(str(tmp_path / "k.db"))
    tools = _tools(ctx)
    eid, _ = _marked(ctx.storage, "rule")
    assert "postgres" not in tools["recall_entry"](entity_type="rule", entry_id=eid).lower()
    with sqlite3.connect(str(tmp_path / "k.db")) as conn:
        assert conn.execute("SELECT COUNT(*) FROM quarantine").fetchone()[0] == 1
