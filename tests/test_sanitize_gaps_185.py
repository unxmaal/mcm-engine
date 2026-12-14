"""#185: a leaked tail is cleaned out of every text column of every kind, the
fields trapped in it are recovered, a bare trailing close tag of the column's
own name is removed, and rules are swept and guarded like the other kinds."""
from __future__ import annotations

import pytest

from mcm_engine.backends import EntityType, ErrorRow, KnowledgeRow, NegativeRow, RuleRow
from mcm_engine.corpus_snapshot import census
from mcm_engine.replay_queries import open_context
from mcm_engine.sanitize import clean_entry

from .test_entries_only_193 import BACKENDS, _new_store
from .test_quarantine_275 import _tools

K = EntityType.KNOWLEDGE
N = EntityType.NEGATIVE
E = EntityType.ERROR
R = EntityType.RULE

DETAIL_TAIL = (
    "The timer drifts by a second per round.\n\nMeasured on two phones.</detail>\n"
    "<kind>context</kind>\n<project>unxmaal</project>\n<tags>mahjong,timer</tags>\n</invoke>"
)
TITLE_BLOB = (
    'Entries expand keeps nullable timestamps</title>\n'
    '<parameter name="content"># 4.0 entries expand\n\nBody line.</parameter>\n'
    '<parameter name="keywords">entries,expand</parameter>\n'
    '<parameter name="category">mcm-engine</parameter>\n</invoke>'
)


# ---- the cleaner ----------------------------------------------------------------------

def test_a_tail_in_knowledge_detail_is_cut_and_its_fields_recovered():
    fields = {"summary": "timer drift", "detail": DETAIL_TAIL, "kind": "finding",
              "tags": "", "project": None}
    out = clean_entry(K, fields)
    assert out == {
        "detail": "The timer drifts by a second per round.\n\nMeasured on two phones.",
        "kind": "context", "project": "unxmaal", "tags": "mahjong,timer",
    }


def test_recovery_never_replaces_a_value_that_is_already_set():
    fields = {"summary": "s", "detail": DETAIL_TAIL, "kind": "decision",
              "tags": "kept", "project": "mine"}
    assert clean_entry(K, fields) == {
        "detail": "The timer drifts by a second per round.\n\nMeasured on two phones."}


def test_a_title_that_swallowed_the_rule_is_split_back():
    out = clean_entry(R, {"title": TITLE_BLOB, "content": None, "keywords": "",
                          "category": None, "description": None})
    assert out == {
        "title": "Entries expand keeps nullable timestamps",
        "content": "# 4.0 entries expand\n\nBody line.",
        "keywords": "entries,expand", "category": "mcm-engine",
        "description": "# 4.0 entries expand\n\nBody line.",
    }


@pytest.mark.parametrize("etype,column,text", [
    (R, "content", "# Body\n\nLast line.</content>"),
    (R, "content", "# Body\n\nLast line.\n</content>\n"),
    (E, "context", "ran make check on the pod</context>"),
    (E, "pattern", "KeyError: 'lane'</error_text>"),
    (E, "fix", "pin the version</fix>"),
    (N, "why_failed", "the pod cannot see local files</why_failed>"),
    (K, "summary", "one line</summary>"),
    (K, "rationale", "because</rationale>"),
])
def test_a_bare_trailing_close_tag_of_the_columns_own_name_is_removed(etype, column, text):
    out = clean_entry(etype, {column: text})
    assert out[column] == text[:text.index("</")].rstrip()


@pytest.mark.parametrize("etype,column,text", [
    # another field's tag at the end is prose
    (E, "pattern", "HTML parse error: unexpected closing tag </summary>"),
    (R, "content", "Close the block with </detail>"),
    (K, "detail", "The <tags> element is ignored; use <kind> instead"),
])
def test_text_that_only_mentions_a_tag_is_left_alone(etype, column, text):
    assert clean_entry(etype, {column: text}) == {}


def test_a_rule_description_copied_from_the_body_follows_the_body():
    body = "# Body\n\nLast line.</content>"
    out = clean_entry(R, {"title": "t", "content": body, "description": body})
    assert out == {"content": "# Body\n\nLast line.", "description": "# Body\n\nLast line."}
    kept = clean_entry(R, {"title": "t", "content": body, "description": "hand written"})
    assert kept == {"content": "# Body\n\nLast line."}


def test_a_recovered_field_is_cleaned_too_so_one_pass_is_enough():
    pattern = ('KeyError: lane</error_text>\n'
               '<parameter name="context">ran make check</context>\n</invoke>')
    out = clean_entry(E, {"pattern": pattern, "context": None})
    assert out == {"pattern": "KeyError: lane", "context": "ran make check"}
    assert clean_entry(E, {**{"pattern": pattern, "context": None}, **out}) == {}


def test_a_clean_entry_needs_nothing():
    assert clean_entry(K, {"summary": "s", "detail": "d", "kind": "finding"}) == {}
    assert clean_entry(R, {"title": "t", "content": "# b", "keywords": "k"}) == {}


# ---- the sweep and the census ------------------------------------------------------------

@pytest.fixture(params=BACKENDS)
def env(request, tmp_path):
    ctx = open_context(_new_store(request.param, tmp_path))
    return ctx, _tools(ctx)


def _seed(s):
    ids = {
        "k": s.insert_knowledge(KnowledgeRow(id=0, topic="timer", summary="timer drift",
                                             detail=DETAIL_TAIL)),
        "r_title": s.insert_rule(RuleRow(id=0, title=TITLE_BLOB, keywords="")),
        "r_body": s.insert_rule(RuleRow(id=0, title="Body tail", keywords="k",
                                        content="# Body\n\nLast.</content>",
                                        description="# Body\n\nLast.</content>")),
        "e": s.insert_error(ErrorRow(id=0, pattern="KeyError: 'lane'",
                                     context="ran make check</context>")),
        "n": s.insert_negative(NegativeRow(id=0, category="c", what_failed="did x",
                                           why_failed="because</why_failed>")),
        "clean": s.insert_rule(RuleRow(id=0, title="Clean", keywords="k", content="# fine")),
    }
    return ids


def _polluted(storage) -> dict:
    return {k: t["polluted"]["count"] for k, t in census(storage)["tables"].items()}


def test_the_census_counts_every_kind_and_column(env):
    ctx, _ = env
    _seed(ctx.storage)
    assert _polluted(ctx.storage) == {"knowledge": 1, "negative": 1, "error": 1, "rule": 2}


def test_a_dry_run_reports_and_changes_nothing(env):
    ctx, tools = env
    ids = _seed(ctx.storage)
    out = tools["sanitize_corpus"]()
    assert "5 polluted across 4 table(s)" in out
    assert ctx.storage.find_entry("rule", ids["r_body"]).body.endswith("</content>")
    assert _polluted(ctx.storage)["rule"] == 2


def test_apply_cleans_all_four_kinds_and_the_census_reads_zero(env):
    ctx, tools = env
    s = ctx.storage
    ids = _seed(s)
    out = tools["sanitize_corpus"](dry_run=False)
    assert "5 polluted across 4 table(s)" in out
    assert _polluted(s) == {"knowledge": 0, "negative": 0, "error": 0, "rule": 0}

    k = s.find_by_id(K, ids["k"])
    assert (k.kind, k.project, k.tags) == ("context", "unxmaal", "mahjong,timer")
    assert k.detail.endswith("Measured on two phones.")
    r = s.find_by_id(R, ids["r_title"])
    assert (r.title, r.keywords, r.category) == (
        "Entries expand keeps nullable timestamps", "entries,expand", "mcm-engine")
    assert r.content == "# 4.0 entries expand\n\nBody line."
    b = s.find_by_id(R, ids["r_body"])
    assert (b.content, b.description) == ("# Body\n\nLast.", "# Body\n\nLast.")
    assert s.find_by_id(E, ids["e"]).context == "ran make check"
    assert s.find_by_id(N, ids["n"]).why_failed == "because"
    assert s.find_by_id(R, ids["clean"]).content == "# fine"
    # the replaced text is printed: after the write it is the only copy
    assert "</content>" in out and "<kind>context</kind>" in out
    # a second run finds nothing
    assert "0 polluted" in tools["sanitize_corpus"](dry_run=False)
    # the cleaned rule is found by its real title
    assert "Entries expand" in tools["search"](query="nullable timestamps", scope="rules")


def test_sanitize_corpus_takes_rule_as_a_kind(env):
    ctx, tools = env
    _seed(ctx.storage)
    assert "2 polluted across 1 table(s)" in tools["sanitize_corpus"](entity_type="rule")


# ---- the store-time guard ------------------------------------------------------------------

def test_add_rule_splits_a_title_that_swallowed_the_rule(env):
    ctx, tools = env
    out = tools["add_rule"](title=TITLE_BLOB, keywords="")
    r = ctx.storage.find_rule_by_title("Entries expand keeps nullable timestamps")
    assert r is not None, out
    assert (r.content, r.keywords, r.category) == (
        "# 4.0 entries expand\n\nBody line.", "entries,expand", "mcm-engine")
    assert "leaked tool-call markup was removed" in out


def test_add_rule_removes_a_bare_trailing_content_tag(env):
    ctx, tools = env
    out = tools["add_rule"](title="Tail", keywords="k", content="# Body\n\nLast.</content>")
    assert ctx.storage.find_rule_by_title("Tail").content == "# Body\n\nLast."
    assert "leaked tool-call markup was removed" in out


def test_add_knowledge_recovers_kind_and_tags_from_a_detail_tail(env):
    ctx, tools = env
    out = tools["add_knowledge"](topic="timer", summary="timer drift", detail=DETAIL_TAIL)
    k = ctx.storage.find_knowledge_by_topic_kind("timer", "context")
    assert k is not None, out
    assert (k.tags, k.project) == ("mahjong,timer", "unxmaal")
    assert k.detail.endswith("Measured on two phones.")
    assert "leaked tool-call markup was removed" in out


def test_report_error_and_add_negative_clean_their_other_columns(env):
    ctx, tools = env
    s = ctx.storage
    tools["report_error"](error_text="KeyError: 'lane'", context="ran make check</context>")
    assert [e.context for e in s.iter_entries(E)] == ["ran make check"]
    tools["add_negative"](category="c", what_failed="did x", why_failed="because</why_failed>")
    assert [n.why_failed for n in s.iter_entries(N)] == ["because"]


def test_import_rules_cleans_each_rule(env):
    ctx, tools = env
    tools["import_rules"](rules=[
        {"title": TITLE_BLOB},
        {"title": "Tail", "keywords": "k", "content": "# Body\n\nLast.</content>"},
    ])
    s = ctx.storage
    assert s.find_rule_by_title("Entries expand keeps nullable timestamps").keywords == "entries,expand"
    assert s.find_rule_by_title("Tail").content == "# Body\n\nLast."
