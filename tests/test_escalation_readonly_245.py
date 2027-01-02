"""Issue #245: no escalation or mandatory stop refuses a tool that only reads."""
from __future__ import annotations

import pytest

from mcm_engine.db import KnowledgeDB
from mcm_engine.schema import migrate_core
from mcm_engine.tools.knowledge import register_knowledge_tools
from mcm_engine.tools.search import register_search_tools
from mcm_engine.tracker import MandatoryStopError, NudgeConfig, SessionTracker

READS = sorted(SessionTracker.NEVER_REFUSED)
WRITES = ["add_knowledge", "add_rule", "add_negative", "report_error", "link_knowledge",
          "pin_item", "supersede_rule", "kb_recall", "sanitize_corpus", "import_rules"]


def _escalated(nudge: str) -> SessionTracker:
    """A tracker whose `nudge` has been ignored past the threshold, driven the
    way a session drives it: calls, each followed by the nudge check."""
    t = SessionTracker(NudgeConfig())
    for i in range(400):
        try:
            t.record_call("search", topic="same topic" if nudge == "hyper_focus" else f"t{i}")
        except MandatoryStopError:
            pytest.fail("search was refused while driving the tracker")
        t.get_nudge("same topic" if nudge == "hyper_focus" else f"t{i}")
        if t.ignored_counts.get(nudge, 0) >= t.config.nudge_escalation_threshold:
            return t
    pytest.fail(f"{nudge} never escalated")


@pytest.mark.parametrize("nudge", ["checkpoint", "store_reminder", "hyper_focus"])
@pytest.mark.parametrize("tool", READS)
def test_a_read_is_never_refused_by_an_escalation(nudge, tool):
    t = _escalated(nudge)
    for _ in range(50):
        t.record_call(tool, topic="x")
        t.get_nudge("x")


@pytest.mark.parametrize("nudge", ["checkpoint", "store_reminder", "hyper_focus"])
@pytest.mark.parametrize("tool", WRITES)
def test_a_write_is_still_refused_by_an_escalation(nudge, tool):
    t = _escalated(nudge)
    if tool in t.RESOLVES[nudge]:
        t.record_call(tool)  # the resolving tool is how the block clears
        return
    with pytest.raises(MandatoryStopError, match="ESCALATED BLOCK"):
        t.record_call(tool)


@pytest.mark.parametrize("tool", READS)
def test_a_read_is_never_refused_by_the_mandatory_stop(tool):
    cfg = NudgeConfig(mandatory_stop_blocking=True, mandatory_stop_turns=5,
                      mandatory_stop_grace=1, nudge_escalation_threshold=10_000)
    t = SessionTracker(cfg)
    for _ in range(6):
        t.record_call("link_knowledge")
    with pytest.raises(MandatoryStopError, match="BLOCKED"):
        t.record_call("link_knowledge")
    for _ in range(40):
        t.record_call(tool, topic="x")
    assert not t.is_blocked(tool)
    with pytest.raises(MandatoryStopError, match="BLOCKED"):
        t.record_call("add_knowledge")


def test_every_never_refused_tool_is_a_read():
    assert not SessionTracker.NEVER_REFUSED & set(WRITES)
    assert SessionTracker.READ_ONLY_TOOLS <= SessionTracker.NEVER_REFUSED
    for name in ("search", "get_entry", "read_rule", "scroll_entries"):
        assert name in SessionTracker.NEVER_REFUSED


def test_an_escalated_nudge_is_shown_on_every_read():
    t = _escalated("checkpoint")
    for _ in range(5):
        t.record_call("search", topic="y")
        assert "CHECKPOINT" in (t.get_nudge() or "")


def test_the_block_clears_with_the_named_tools():
    t = _escalated("checkpoint")
    with pytest.raises(MandatoryStopError):
        t.record_call("link_knowledge")
    t.record_call("save_snapshot")
    t.last_checkpoint_turn = t.turn_count
    t.record_call("add_knowledge")
    t.record_store()
    t.record_call("link_knowledge")


class _Mcp:
    def __init__(self):
        self.tools = {}

    def tool(self):
        def deco(fn):
            self.tools[fn.__name__] = fn
            return fn
        return deco


def test_search_tool_still_answers_past_the_escalation(tmp_path):
    """The registered search tool, on a real store, with a real tracker."""
    db = KnowledgeDB(str(tmp_path / "k.db"))
    migrate_core(db)
    mcp = _Mcp()
    tracker = SessionTracker(NudgeConfig())
    search_all = register_search_tools(mcp, db, tracker, [], "proj")
    register_knowledge_tools(mcp, db, tracker, "proj", search_all)
    mcp.tools["add_knowledge"](topic="widgetry", summary="widgetry is stored here")
    for i in range(120):
        out = mcp.tools["search"]("widgetry", scope="knowledge")
        assert "widgetry is stored here" in out
    assert tracker.ignored_counts.get("checkpoint", 0) >= tracker.config.nudge_escalation_threshold
    assert "past the limit of" in out and "REMINDER" in out
    with pytest.raises(MandatoryStopError):
        mcp.tools["add_knowledge"](topic="more", summary="refused until a snapshot")
