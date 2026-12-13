"""#231: an entry is never overwritten. Adding one whose title already exists
makes a new entry that supersedes the old one, and the old text stays as it
was."""
from __future__ import annotations

import re
from pathlib import Path

import pytest

from mcm_engine.backends import EntityType, KnowledgeRow, NegativeRow, RelationRow, RuleRow
from mcm_engine.replay_queries import open_context

from .test_entries_only_193 import BACKENDS, _new_store
from .test_quarantine_275 import _tools

SRC = Path(__file__).resolve().parent.parent / "src" / "mcm_engine"


@pytest.fixture(params=BACKENDS)
def env(request, tmp_path):
    ctx = open_context(_new_store(request.param, tmp_path))
    return ctx, _tools(ctx)


def _text(e) -> tuple:
    """What #231 says may never change on an existing entry."""
    return (e.title, e.subkind, e.summary, e.body, e.tags, e.project,
            tuple(sorted((k, str(v)) for k, v in e.facets.items())))


def _only(storage, kind: str, **where) -> list:
    return [e for e in storage.iter_entries_unified(kind)
            if all(getattr(e, k) == v for k, v in where.items())]


# ---- add_knowledge ------------------------------------------------------------------

def test_adding_knowledge_under_an_existing_topic_supersedes_it(env):
    ctx, tools = env
    s = ctx.storage
    tools["add_knowledge"](topic="tile count", summary="there are 136", detail="first detail",
                           tags="mj", rationale="counted")
    old = _only(s, "knowledge", title="tile count")[0]
    before = _text(old)
    s.set_pinned(EntityType.KNOWLEDGE, old.id, True)
    other = s.insert_knowledge(KnowledgeRow(id=0, topic="other", summary="s"))
    s.insert_relation(RelationRow(id=0, source_type=EntityType.KNOWLEDGE, source_id=other,
                                  target_type=EntityType.KNOWLEDGE, target_id=old.id,
                                  relation="related"))
    out = tools["add_knowledge"](topic="tile count", summary="there are 144",
                                 detail="second detail", tags="mj")
    rows = _only(s, "knowledge", title="tile count")
    assert len(rows) == 2, out
    new = [e for e in rows if e.id != old.id][0]
    was = s.find_entry("knowledge", old.id)
    assert _text(was) == before
    assert (was.status, was.superseded_by) == ("superseded", new.id)
    assert (new.status, new.summary, new.body) == ("active", "there are 144", "second detail")
    assert f"#{old.id}" in out and f"#{new.id}" in out and "supersede" in out.lower()
    # what hung off the old entry follows the new one
    assert new.pinned and not was.pinned
    assert (other, new.id) in [(r.source_id, r.target_id) for r in s.iter_relations()]
    # a search serves the new wording only
    found = tools["search"](query="tile", detail="full")
    assert "there are 144" in found and "there are 136" not in found
    # and the next change supersedes the newest, not the first
    tools["add_knowledge"](topic="tile count", summary="there are 152")
    newest = [e for e in _only(s, "knowledge", title="tile count") if e.status == "active"]
    assert len(newest) == 1 and newest[0].summary == "there are 152"
    assert s.find_entry("knowledge", new.id).superseded_by == newest[0].id
    assert s.find_entry("knowledge", old.id).superseded_by == new.id


def test_adding_the_same_knowledge_again_changes_nothing(env):
    ctx, tools = env
    args = dict(topic="same", summary="s", detail="d", tags="t", rationale="r", alternatives="a")
    tools["add_knowledge"](**args)
    out = tools["add_knowledge"](**args)
    assert ctx.storage.count_entries("knowledge") == 1
    assert "unchanged" in out.lower()


# ---- add_rule -----------------------------------------------------------------------

def test_adding_a_rule_under_an_existing_title_supersedes_it(env):
    ctx, tools = env
    s = ctx.storage
    tools["add_rule"](title="Use uv", keywords="python,uv", content="# old body",
                      category="tooling", actor="alice")
    old = _only(s, "rule", title="Use uv")[0]
    before = _text(old)
    s.set_rule_metadata(old.id, importance=2, scope="universal", actor="alice")
    before = _text(s.find_entry("rule", old.id))
    s.set_pinned(EntityType.RULE, old.id, True)
    out = tools["add_rule"](title="Use uv", keywords="python,uv,pip", content="# new body",
                            category="tooling", actor="bob")
    rows = _only(s, "rule", title="Use uv")
    assert len(rows) == 2, out
    new = [e for e in rows if e.id != old.id][0]
    was = s.find_entry("rule", old.id)
    assert _text(was) == before
    assert (was.status, was.superseded_by, was.body) == ("superseded", new.id, "# old body")
    assert (new.status, new.body, new.tags) == ("active", "# new body", "python,uv,pip")
    assert (new.facets["importance"], new.facets["scope"], new.pinned) == (2, "universal", True)
    assert new.facets["created_by"] == "bob"
    assert [e.event_type for e in s.list_rule_events(new.id)] == ["created"]
    assert "superseded" in [e.event_type for e in s.list_rule_events(old.id)]
    assert f"#{old.id}" in out and f"#{new.id}" in out
    found = tools["search"](query="uv", scope="rules", detail="full")
    assert "new body" in found and "old body" not in found
    assert s.find_rule_by_title("Use uv").id == new.id


def test_re_adding_a_rule_without_a_body_keeps_the_body(env):
    ctx, tools = env
    s = ctx.storage
    tools["add_rule"](title="Keep", keywords="a", content="# the body")
    tools["add_rule"](title="Keep", keywords="a,b")
    active = [e for e in _only(s, "rule", title="Keep") if e.status == "active"]
    assert len(active) == 1 and s.count_entries("rule") == 2
    assert (active[0].body, active[0].tags, active[0].summary) == ("# the body", "a,b", "# the body")


def test_adding_the_same_rule_again_changes_nothing(env):
    ctx, tools = env
    args = dict(title="Same", keywords="k", content="# body", category="c")
    tools["add_rule"](**args)
    out = tools["add_rule"](**args)
    assert ctx.storage.count_entries("rule") == 1 and "unchanged" in out.lower()


def test_import_rules_update_supersedes(env):
    ctx, tools = env
    s = ctx.storage
    tools["add_rule"](title="Imported", keywords="k", content="# v1")
    old = s.find_rule_by_title("Imported")
    tools["import_rules"](rules=[{"title": "Imported", "keywords": "k", "content": "# v2"}],
                          on_duplicate="update")
    assert s.count_entries("rule") == 2
    assert s.find_entry("rule", old.id).body == "# v1"
    assert s.find_entry("rule", old.id).status == "superseded"
    assert s.find_rule_by_title("Imported").content == "# v2"


# ---- storage --------------------------------------------------------------------------

def test_a_superseded_entry_of_any_kind_is_not_served(env):
    ctx, tools = env
    s = ctx.storage
    a = s.insert_negative(NegativeRow(id=0, category="wombat", what_failed="old way"))
    b = s.revise(EntityType.NEGATIVE, a, NegativeRow(id=0, category="wombat", what_failed="new way"))
    assert s.find_entry("negative", a).superseded_by == b
    found = tools["search"](query="wombat", detail="full")
    assert "new way" in found and "old way" not in found


def test_revise_refuses_an_entry_that_is_not_the_current_one(env):
    ctx, _ = env
    s = ctx.storage
    a = s.insert_knowledge(KnowledgeRow(id=0, topic="t", summary="v1"))
    b = s.revise(EntityType.KNOWLEDGE, a, KnowledgeRow(id=0, topic="t", summary="v2"))
    with pytest.raises(ValueError):
        s.revise(EntityType.KNOWLEDGE, a, KnowledgeRow(id=0, topic="t", summary="v3"))
    assert s.count_entries("knowledge") == 2 and s.find_entry("knowledge", b).status == "active"


@pytest.mark.gauntlet("two-durable-writes-with-no-repair-for-the-gap",
                      site="src/mcm_engine/typed.py:TypedEntries.revise")
def test_a_revision_that_fails_part_way_writes_nothing(env, monkeypatch):
    ctx, _ = env
    s = ctx.storage
    a = s.insert_rule(RuleRow(id=0, title="t", keywords="k", content="v1"))
    b = s.insert_rule(RuleRow(id=0, title="other", keywords="k"))
    s.insert_relation(RelationRow(id=0, source_type=EntityType.RULE, source_id=b,
                                  target_type=EntityType.RULE, target_id=a, relation="related"))

    def boom(*args, **kwargs):
        raise RuntimeError("synthetic failure after the insert")

    monkeypatch.setattr(type(s), "update_entry", boom)
    with pytest.raises(RuntimeError):
        s.revise(EntityType.RULE, a, RuleRow(id=0, title="t", keywords="k", content="v2"))
    monkeypatch.undo()
    assert s.count_entries("rule") == 2 and s.count_relations() == 1
    assert (s.find_entry("rule", a).status, s.find_entry("rule", a).body) == ("active", "v1")
    assert [e.event_type for e in s.list_rule_events(a)] == []


# ---- nothing else edits text in place ---------------------------------------------------

# Where an in-place field update is the point: the storage layer itself, the
# sanitizer (it removes junk the entry should never have held) and test seeding.
_MAY_UPDATE_IN_PLACE = {"typed.py", "tools/corpus.py", "testing/seed.py", "testing/conformance.py",
                        "integrity.py", "legacy.py"}


def test_no_tool_or_cli_path_updates_an_entry_in_place():
    offenders = []
    for path in sorted(SRC.rglob("*.py")):
        rel = path.relative_to(SRC).as_posix()
        if rel in _MAY_UPDATE_IN_PLACE or rel.startswith("adapters/"):
            continue
        for n, line in enumerate(path.read_text().splitlines(), 1):
            if re.search(r"\.update_(knowledge|rule|negative|error)\(", line):
                offenders.append(f"{rel}:{n}")
    assert offenders == []
