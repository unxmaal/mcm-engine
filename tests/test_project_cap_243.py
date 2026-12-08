"""Issue #243: a project filter set, an entry of the caller's project is found
however many better-ranked entries of other projects sit above it."""
from __future__ import annotations

import pytest

from mcm_engine.db import KnowledgeDB
from mcm_engine.schema import migrate_core
from mcm_engine.tools import search as search_mod
from mcm_engine.tools.knowledge import register_knowledge_tools
from mcm_engine.tools.search import register_search_tools
from mcm_engine.tracker import NudgeConfig, SessionTracker

STRONG = "deploytoken deploytoken deploytoken"
WEAK = ("long unrelated text about many other things and one deploytoken mention "
        "in a much longer sentence to dilute the rank padding padding padding")


class _Mcp:
    def __init__(self):
        self.tools = {}

    def tool(self):
        def deco(fn):
            self.tools[fn.__name__] = fn
            return fn
        return deco


@pytest.fixture(params=["legacy", "unified"])
def tools(request, tmp_path, monkeypatch):
    monkeypatch.setenv("MCM_ENTRY_MODEL", request.param)
    db = KnowledgeDB(str(tmp_path / "k.db"))
    migrate_core(db)
    mcp = _Mcp()
    tracker = SessionTracker(NudgeConfig())
    tracker.record_call = lambda *a, **k: None  # no nudges in a bulk load
    search_all = register_search_tools(mcp, db, tracker, [], "proj")
    register_knowledge_tools(mcp, db, tracker, "proj", search_all)
    return mcp.tools


def _add(tools, kind, text, project, mark=""):
    if kind == "negative":
        tools["add_negative"](category="c", what_failed=text, why_failed="w",
                              correct_approach=mark or "f", project=project)
    elif kind == "error":
        tools["report_error"](error_text=f"{text} {mark}", project=project)
    else:
        tools["add_knowledge"](topic=f"{text} {mark}"[:120], summary=f"{text} {mark}",
                               project=project)


@pytest.mark.parametrize("kind", ["negative", "error", "knowledge"])
@pytest.mark.parametrize("others", [12, 40, 130])
@pytest.mark.parametrize("scope,detail", [("all", "summary"), ("all", "full"), (None, "summary")])
def test_in_project_entry_survives_other_projects(tools, kind, others, scope, detail):
    for i in range(others):
        _add(tools, kind, f"{STRONG} fail {i}", "other")
    _add(tools, kind, WEAK, "mine", mark="MINEMARK")
    scope = scope or {"negative": "negative", "error": "errors", "knowledge": "knowledge"}[kind]
    out = tools["search"]("deploytoken", scope=scope, detail=detail, project="mine")
    assert "MINEMARK" in out
    assert "fail 0" not in out


def test_unfiltered_search_does_not_widen(tools, monkeypatch):
    """No filter drops anything, so one fetch per scope is enough."""
    for i in range(40):
        _add(tools, "negative", f"{STRONG} fail {i}", "other")
    calls = []
    real = search_mod._scope_block

    def spy(etype, backend, *a, **k):
        class Counting:
            def __getattr__(self, name):
                fn = getattr(backend, name)
                if name in ("search", "search_entries"):
                    def counted(*aa, **kk):
                        calls.append(kk.get("limit"))
                        return fn(*aa, **kk)
                    return counted
                return fn
        return real(etype, Counting(), *a, **k)

    monkeypatch.setattr(search_mod, "_scope_block", spy)
    tools["search"]("deploytoken", scope="negative", detail="summary", limit=5)
    assert calls == [15]


def test_widening_stops_at_the_ceiling(tools, monkeypatch):
    monkeypatch.setattr(search_mod, "_FETCH_CEILING", 24)
    for i in range(40):
        _add(tools, "negative", f"{STRONG} fail {i}", "other")
    _add(tools, "negative", WEAK, "mine", mark="MINEMARK")
    out = tools["search"]("deploytoken", scope="negative", detail="summary", project="mine")
    assert "MINEMARK" not in out
