"""#232: any entry can record whether it worked. The outcome is stored on the
entry, search shows it, and a fix that failed ranks below one that did not."""
from __future__ import annotations

import pytest

from mcm_engine.backends import EntityType, ErrorRow, KnowledgeRow, NegativeRow, RuleRow
from mcm_engine.replay_queries import open_context
from mcm_engine.schema import CORE_VERSION

from .test_entries_only_193 import BACKENDS, _new_store, _raw
from .test_quarantine_275 import _store_v24, _tools

KINDS = ("knowledge", "negative", "error", "rule")


@pytest.fixture(params=BACKENDS)
def env(request, tmp_path):
    ctx = open_context(_new_store(request.param, tmp_path))
    ctx.backend = request.param
    return ctx, _tools(ctx)


def _one(s, kind: str, word: str = "quokka") -> int:
    if kind == "knowledge":
        return s.insert_knowledge(KnowledgeRow(id=0, topic=f"{word} note", summary=f"{word} s"))
    if kind == "negative":
        return s.insert_negative(NegativeRow(id=0, category=word, what_failed=f"{word} failed"))
    if kind == "error":
        return s.insert_error(ErrorRow(id=0, pattern=f"{word} error", fix="restart it"))
    return s.insert_rule(RuleRow(id=0, title=f"{word} rule", keywords=word, content="b",
                                 created_by="author"))


@pytest.mark.parametrize("kind", KINDS)
def test_an_outcome_is_recorded_on_an_entry_of_any_kind(env, kind):
    ctx, tools = env
    s = ctx.storage
    eid = _one(s, kind)
    out = tools["report_outcome"](rule_ids=[eid], passed=False, actor="judge", entity_type=kind)
    assert f"{eid}: failed recorded" in out
    tools["report_outcome"](rule_ids=[eid], passed=True, actor="judge2", entity_type=kind)
    tools["report_outcome"](rule_ids=[eid], passed=False, actor="judge3", entity_type=kind)
    e = s.find_entry(kind, eid)
    assert (e.facets["correct_count"], e.facets["incorrect_count"]) == (1, 2)
    assert s.list_outcomes(kind, eid) == [("judge", False), ("judge2", True), ("judge3", False)]
    # the entry's own text and its updated_at are not touched by an outcome
    assert e.updated_at == e.created_at
    # an id of another kind with the same number is not affected
    for other in KINDS:
        if other != kind:
            assert s.list_outcomes(other, eid) == []


def test_report_outcome_defaults_to_rules_and_keeps_the_author_guard(env):
    ctx, tools = env
    s = ctx.storage
    rid = _one(s, "rule")
    assert "self-report" in tools["report_outcome"](rule_ids=[rid], passed=True, actor="author")
    assert "passed recorded" in tools["report_outcome"](rule_ids=[rid], passed=True, actor="judge")
    assert s.find_entry("rule", rid).facets.get("correct_count") == 1
    assert s.list_rule_outcomes(rid) == [("author", True), ("judge", True)]
    assert "outcome" in [ev.event_type for ev in s.list_rule_events(rid)]
    assert "not found" in tools["report_outcome"](rule_ids=[rid + 40], passed=True,
                                                  entity_type="error")


@pytest.mark.parametrize("kind", KINDS)
def test_search_shows_the_outcome_on_the_hit(env, kind):
    ctx, tools = env
    eid = _one(ctx.storage, kind)
    assert "worked" not in tools["search"](query="quokka") and "failed 1" not in tools["search"](
        query="quokka")
    tools["report_outcome"](rule_ids=[eid], passed=False, actor="j1", entity_type=kind)
    tools["report_outcome"](rule_ids=[eid], passed=True, actor="j2", entity_type=kind)
    tools["report_outcome"](rule_ids=[eid], passed=True, actor="j3", entity_type=kind)
    for detail in ("summary", "full"):
        assert "[worked 2, failed 1]" in tools["search"](query="quokka", detail=detail)


@pytest.mark.parametrize("kind", KINDS)
def test_a_fix_that_failed_ranks_below_one_that_did_not(env, kind):
    ctx, tools = env
    s = ctx.storage
    first, second = _one(s, kind, "numbat"), _one(s, kind, "numbat")
    scope = {"knowledge": "knowledge", "negative": "negative", "error": "errors",
             "rule": "rules"}[kind]

    def order():
        out = tools["search"](query="numbat", scope=scope)
        return sorted((first, second), key=lambda i: out.index(f"#{i}]"))

    for actor in ("j1", "j2", "j3"):
        tools["report_outcome"](rule_ids=[first], passed=False, actor=actor, entity_type=kind)
    assert order() == [second, first]
    for actor in ("j1", "j2", "j3"):
        tools["report_outcome"](rule_ids=[second], passed=False, actor=actor, entity_type=kind)
        tools["report_outcome"](rule_ids=[first], passed=True, actor=actor + "b", entity_type=kind)
        tools["report_outcome"](rule_ids=[first], passed=True, actor=actor + "c", entity_type=kind)
    assert order() == [first, second]


def test_a_revision_starts_with_no_outcome(env):
    ctx, tools = env
    s = ctx.storage
    tools["add_rule"](title="Fix it", keywords="wallaby", content="# try a", actor="author")
    old = s.find_rule_by_title("Fix it")
    tools["report_outcome"](rule_ids=[old.id], passed=False, actor="judge")
    tools["add_rule"](title="Fix it", keywords="wallaby", content="# try b", actor="author")
    new = s.find_rule_by_title("Fix it")
    assert new.id != old.id and (new.correct_count, new.incorrect_count) == (0, 0)
    assert s.find_entry("rule", old.id).facets["incorrect_count"] == 1
    assert "failed 1" not in tools["search"](query="wallaby", scope="rules")


@pytest.mark.parametrize("backend", BACKENDS)
def test_outcomes_recorded_before_this_version_stay_with_their_rule(backend, tmp_path):
    store = _store_v24(backend, tmp_path)
    before = sorted(_raw(store, "SELECT rule_id, actor FROM rule_outcomes", fetch=True))
    ctx = open_context(store)
    s = ctx.storage
    assert _raw(store, "SELECT version FROM _mcm_versions WHERE component = 'core'",
                fetch=True)[0][0] == CORE_VERSION == 26
    assert [a for a, _ in s.list_outcomes("rule", 1)] == ["judge", "judge2", "judge"]
    assert s.list_outcomes("knowledge", 1) == []
    assert sorted(_raw(store, "SELECT rule_id, actor FROM rule_outcomes WHERE kind = 'rule'",
                       fetch=True)) == before
    eid = s.insert_error(ErrorRow(id=0, pattern="p"))
    s.record_outcome(eid, "judge", False, kind="error")
    assert s.find_entry("error", eid).facets["incorrect_count"] == 1
