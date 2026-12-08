"""#235: text that only mentions a tag is stored whole; a leaked serialized
tail is still split off, and the caller is told when it was."""
from __future__ import annotations

import pytest

from mcm_engine.adapters.sqlite.storage import SqliteStorage
from mcm_engine.backends import ErrorRow
from mcm_engine.config import NudgeConfig
from mcm_engine.db import KnowledgeDB
from mcm_engine.sanitize import (
    clean_error,
    clean_negative,
    clean_summary_detail,
    is_polluted,
    strip_tool_call_fragments,
)
from mcm_engine.schema import migrate_core
from mcm_engine.tools.corpus import register_corpus_tools
from mcm_engine.tools.knowledge import register_knowledge_tools
from mcm_engine.tools.rules import register_rules_tools
from mcm_engine.tools.search import register_search_tools
from mcm_engine.tracker import SessionTracker

LEGIT = [
    "HTML parse error: unexpected closing tag </summary> at line 12 col 4 in docs/index.html; expected </details>",
    "</context> mismatched tag in server.xml line 3",
    'TypeError: <parameter name="q"> must be str, got int (request 7)',
    "Wrapping the changelog in <details><summary>old</summary> on GitHub Pages hides it",
    "Emitting </invoke> inside a tool argument breaks the parser",
    "The <tags> element is ignored; use <kind> instead",
    "docs say to close with </detail> but the reader wants </details>",
]

LEAKED_NEGATIVE = (
    'ran the sync from a laptop</what_failed>\n'
    '<parameter name="why_failed">the pod cannot see local files</parameter>\n'
    '<parameter name="correct_approach">use add_rule</parameter>\n'
    '</invoke>'
)


@pytest.mark.parametrize("text", LEGIT)
def test_text_that_mentions_a_tag_is_not_pollution(text):
    assert not is_polluted(text)
    assert clean_error(text, None, None, None) == (text, None, None, None, False)
    assert clean_negative(text, None, None) == (text, None, None, False)
    assert clean_summary_detail(text, None) == (text, None, False)
    assert strip_tool_call_fragments(text) == text


def test_a_leaked_tail_is_still_split_into_its_columns():
    assert is_polluted(LEAKED_NEGATIVE)
    assert clean_negative(LEAKED_NEGATIVE, None, None) == (
        "ran the sync from a laptop", "the pod cannot see local files", "use add_rule", True)


def test_a_leak_after_legitimate_tag_text_cuts_only_the_leak():
    text = "parser chokes on </summary> in prose</what_failed>\n<parameter name=\"why_failed\">w</parameter>\n</invoke>"
    assert clean_negative(text, None, None) == ("parser chokes on </summary> in prose", "w", None, True)


def test_siblings_written_as_plain_tags_are_salvaged():
    text = ("real text</what_failed>\n<why_failed>because Y</why_failed>\n"
            "<correct_approach>do Z</correct_approach>")
    assert clean_negative(text, None, None) == ("real text", "because Y", "do Z", True)


def test_a_headline_serialized_as_a_parameter_is_recovered():
    text = '<parameter name="error_text">REAL ERR</parameter>\n<parameter name="context">c</parameter>'
    assert clean_error(text, None, None, None) == ("REAL ERR", "c", None, None, True)


def test_the_census_predicate_and_the_cleaners_agree():
    for text in LEGIT + [LEAKED_NEGATIVE, "x <detail>y", "plain"]:
        assert is_polluted(text) == clean_negative(text, None, None)[3] == clean_error(text, None, None, None)[4]


class _MCP:
    def __init__(self):
        self.tools = {}

    def tool(self):
        def deco(fn):
            self.tools[fn.__name__] = fn
            return fn
        return deco


@pytest.fixture
def env(tmp_path):
    db = KnowledgeDB(tmp_path / "k.db")
    migrate_core(db)
    mcp = _MCP()
    tracker = SessionTracker(NudgeConfig(store_reminder_turns=1000, checkpoint_turns=1000,
                                         mandatory_stop_turns=100000))
    search_all = register_search_tools(mcp, db, tracker, [])
    register_knowledge_tools(mcp, db, tracker, "t", search_all)
    register_rules_tools(mcp, db, tracker, "t")
    register_corpus_tools(mcp, db, tracker)
    return mcp.tools, db


def test_report_error_stores_the_whole_error_text(env):
    tools, db = env
    tools["report_error"](error_text=LEGIT[0])
    assert db.execute("SELECT pattern FROM errors").fetchone()[0] == LEGIT[0]


def test_add_negative_stores_the_whole_text(env):
    tools, db = env
    tools["add_negative"](category="c", what_failed=LEGIT[4], why_failed="w", correct_approach="f")
    assert db.execute("SELECT what_failed FROM negative_knowledge").fetchone()[0] == LEGIT[4]


def test_add_knowledge_stores_the_whole_summary(env):
    tools, db = env
    tools["add_knowledge"](topic="t1", summary=LEGIT[3])
    assert db.execute("SELECT summary FROM knowledge").fetchone()[0] == LEGIT[3]


def test_add_rule_keeps_content_that_mentions_tool_call_tags(env):
    tools, db = env
    body = 'A stray </invoke> or <parameter name="q"> in prose is fine.\n\nMore text.'
    tools["add_rule"](title="r1", keywords="k", content=body)
    assert db.execute("SELECT content FROM rules").fetchone()[0] == body


def test_the_caller_is_told_when_leaked_markup_was_removed(env):
    tools, db = env
    out = tools["add_negative"](category="c", what_failed=LEAKED_NEGATIVE)
    assert "leaked tool-call markup" in out
    out = tools["report_error"](error_text='boom</error_text>\n<parameter name="context">ctx</parameter>\n</invoke>')
    assert "leaked tool-call markup" in out
    assert "leaked tool-call markup" not in tools["report_error"](error_text=LEGIT[0])


def test_sanitize_corpus_reports_the_value_it_replaced(env):
    tools, db = env
    storage = SqliteStorage(db=db)
    eid = storage.insert_error(ErrorRow(
        id=0, pattern='boom</error_text>\n<parameter name="context">ctx</parameter>\n</invoke>'))
    legit = storage.insert_error(ErrorRow(id=0, pattern=LEGIT[1]))
    out = tools["sanitize_corpus"](dry_run=False)
    assert '<parameter name=\\"context\\">ctx' in out or '<parameter name="context">ctx' in out
    rows = dict(db.execute("SELECT id, pattern FROM errors").fetchall())
    assert rows[eid] == "boom"
    assert rows[legit] == LEGIT[1]
