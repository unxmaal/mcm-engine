"""#330 gap 1: a rule can have a project, and the producers reach it like any other kind."""
from __future__ import annotations

import inspect
import json

import pytest

from mcm_engine import cognition
from mcm_engine.backends import EntityType, KnowledgeRow, RuleRow
from mcm_engine.ingest.adjudicate import Action, Verdict, commit_verdicts
from mcm_engine.replay_queries import open_context

from .test_cognition_301 import P, facts, k, link, r, rejected, rule, scan
from .test_entries_only_193 import BACKENDS, _new_store
from .test_quarantine_275 import _tools
from .test_triggers_300 import ROW, block


@pytest.fixture(params=BACKENDS)
def env(request, tmp_path):
    ctx = open_context(_new_store(request.param, tmp_path))
    return ctx, _tools(ctx)


def _live(s, title: str) -> list:
    return [e for e in s.iter_entries_unified("rule") if e.title == title and e.status == "active"]


def _one(s, title: str):
    (e,) = _live(s, title)
    return e


# ---- the writers --------------------------------------------------------------------

def test_add_rule_stores_a_project_and_leaves_it_empty_when_none_is_given(env):
    ctx, tools = env
    s = ctx.storage
    assert inspect.signature(tools["add_rule"]).parameters["project"].default == ""
    tools["add_rule"](title="scoped", keywords="kw", content="scoped body", project="alpha")
    tools["add_rule"](title="shared", keywords="kw", content="shared body")
    scoped, shared = _one(s, "scoped"), _one(s, "shared")
    assert scoped.project == "alpha" and not shared.project
    assert s.find_by_id(EntityType.RULE, scoped.id).project == "alpha"
    assert s.find_rule_by_title("scoped").project == "alpha"
    assert s.find_by_id(EntityType.RULE, shared.id).project is None
    assert s.count_entries("rule", project="alpha") == 1


def test_the_same_title_in_two_projects_is_one_live_rule_the_newer(env):
    ctx, tools = env
    s = ctx.storage
    tools["add_rule"](title="retry budget", keywords="kw", content="three tries", project="alpha")
    first = _one(s, "retry budget")
    out = tools["add_rule"](title="retry budget", keywords="kw", content="five tries", project="beta")
    newer = _one(s, "retry budget")
    assert "supersedes" in out and newer.id != first.id
    assert (newer.project, newer.body) == ("beta", "five tries")
    was = s.find_entry("rule", first.id)
    assert (was.status, was.superseded_by, was.project) == ("superseded", newer.id, "alpha")
    # no project given keeps the one it has; the same text under another project is a change
    tools["add_rule"](title="retry budget", keywords="kw", content="six tries")
    assert _one(s, "retry budget").project == "beta"
    assert "Unchanged" in tools["add_rule"](title="retry budget", keywords="kw", content="six tries",
                                            project="beta")
    assert "supersedes" in tools["add_rule"](title="retry budget", keywords="kw", content="six tries",
                                             project="gamma")
    assert _one(s, "retry budget").project == "gamma"
    assert "global" in inspect.getdoc(tools["add_rule"])


def test_import_rules_carries_a_project_per_rule(env):
    ctx, tools = env
    s = ctx.storage
    got = tools["import_rules"](rules=[
        {"title": "one", "keywords": "kw", "content": "one body", "project": "alpha"},
        {"title": "two", "keywords": "kw", "content": "two body"}])
    assert got["created"] == 2
    assert _one(s, "one").project == "alpha" and not _one(s, "two").project
    got = tools["import_rules"](rules=[
        {"title": "one", "keywords": "kw", "content": "one body", "project": "beta"},
        {"title": "two", "keywords": "kw", "content": "two body"}])
    assert (got["updated"], got["skipped"]) == (1, 1)
    assert _one(s, "one").project == "beta" and not _one(s, "two").project
    tools["import_rules"](rules=[{"title": "one", "keywords": "kw", "content": "one again"}])
    assert _one(s, "one").project == "beta"
    out = {x["title"]: x["project"] for x in json.loads(tools["export_rules"]())["rules"]}
    assert out == {"one": "beta", "two": ""}


def test_a_promoted_rule_takes_the_project_of_its_source(env):
    ctx, tools = env
    s = ctx.storage
    kid = s.insert_knowledge(KnowledgeRow(id=0, topic="t", summary="s", detail="d", project="alpha"))
    bare = s.insert_knowledge(KnowledgeRow(id=0, topic="u", summary="s", detail="d"))
    tools["promote_to_rule"](source_type="knowledge", source_id=kid, title="promoted")
    tools["promote_to_rule"](source_type="knowledge", source_id=bare, title="promoted bare")
    assert _one(s, "promoted").project == "alpha" and not _one(s, "promoted bare").project


def test_an_ingested_refinement_keeps_the_project_and_an_ingested_addition_has_none(env):
    ctx, _ = env
    s = ctx.storage
    old = s.insert_rule(RuleRow(id=0, title="old wording", keywords="kw", content="old", project="alpha"))
    report = commit_verdicts(s, ctx.counters, [
        Verdict(action=Action.REFINE, title="new wording", keywords="kw", content="new",
                target_rule_id=old),
        Verdict(action=Action.ADD, title="found", keywords="kw", content="found body")])
    assert (report.created, report.superseded, report.errors) == (2, 1, 0)
    assert _one(s, "new wording").project == "alpha" and not _one(s, "found").project


# ---- reads that take a project ------------------------------------------------------

def test_search_shows_a_rule_whatever_project_the_search_names(env):
    ctx, tools = env
    tools["add_rule"](title="zebra crossing rule", keywords="zebra", content="zebra body", project="alpha")
    tools["add_rule"](title="zebra shared rule", keywords="zebra", content="zebra other body")
    for project in ("", "alpha", "beta"):
        out = tools["search"](query="zebra", project=project)
        assert "zebra crossing rule" in out and "zebra shared rule" in out, project


def test_list_triggers_with_a_project_leaves_out_another_projects_rule(env):
    ctx, tools = env
    tools["add_rule"](title="theirs", keywords="kw", content="Why.\n\n" + block(ROW), project="alpha")
    tools["add_rule"](title="shared", keywords="kw",
                      content="Why.\n\n" + block({**ROW, "when": {"program": ["gizmo"]}}))
    count = lambda project: len(json.loads(tools["list_triggers"](project=project))["rows"])  # noqa: E731
    assert (count(""), count("alpha"), count("beta")) == (2, 2, 1)


# ---- the producers ------------------------------------------------------------------

def test_a_rule_with_a_project_is_a_root_and_a_bootstrap_reference(env):
    ctx, _ = env
    s = ctx.storage
    old, new = rule(s, "Old cache rule", project=P), rule(s, "New cache rule", project=P)
    user = rule(s, "Uses the cache rule", project=P)
    link(s, user, old, "related")
    assert s.supersede_rule(old[1], new[1], "t")
    said, unsaid = rule(s, "Claim", project=P), rule(s, "Counterclaim", project=P)
    link(s, said, unsaid, "contradicts")
    s.set_pinned(EntityType.RULE, said[1], True)
    quiet, quieter = rule(s, "shared claim"), rule(s, "shared counterclaim")
    link(s, quiet, quieter, "contradicts")
    s.set_pinned(EntityType.RULE, quiet[1], True)
    theirs, theirs2 = rule(s, "their claim", project="other"), rule(s, "their counter", project="other")
    link(s, theirs, theirs2, "contradicts")
    policy = cognition.Policy(sampled_roots=32)
    doc = scan(ctx, cursor=f"{cognition.PROTOCOL_VERSION}:rule:0:0", policy=policy)
    assert facts(doc) == [
        ("related_replaced", tuple(sorted([r(user), r(old), r(new)]))),
        ("sources_disagree", tuple(sorted([r(said), r(unsaid)])))]
    assert doc["input"]["checked"] == 1, "only the pinned rule of this project is a bootstrap reference"
    labels = {}
    for c in doc["candidates"]:
        labels.update(c["labels"])
    assert labels[r(said)] == "Claim" and r(old) not in labels
    text = json.dumps(doc)
    assert not any(r(x) in text for x in (quiet, quieter, theirs, theirs2))
    # a rule of another project is refused even by reference; a shared one answers to it
    doc = scan(ctx, watched=[r(theirs)], producers=["conflicting_evidence"])
    assert doc["candidates"] == [] and rejected(doc, "conflicting_evidence") == {"out_of_scope": 1}
    assert facts(scan(ctx, watched=[r(quiet)], producers=["conflicting_evidence"])) == [
        ("sources_disagree", tuple(sorted([r(quiet), r(quieter)])))]


def test_a_decision_in_the_project_and_a_rule_in_the_project_are_both_roots(env):
    ctx, _ = env
    s = ctx.storage
    a, b = rule(s, "Left", project=P), k(s, "Right")
    link(s, a, b, "contradicts")
    doc = scan(ctx, cursor=f"{cognition.PROTOCOL_VERSION}:rule:0:0", producers=["exploration"])
    assert facts(doc) == [("sources_disagree", tuple(sorted([r(a), r(b)])))]


def test_rules_are_counted_by_project_like_other_kinds(env):
    ctx, tools = env
    tools["add_rule"](title="scoped", keywords="kw", content="scoped body", project=P)
    tools["add_rule"](title="shared", keywords="kw", content="shared body")
    assert ctx.storage.count_by_type(EntityType.RULE, project=P) == 1
    assert ctx.storage.count_by_type(EntityType.RULE) == 2
