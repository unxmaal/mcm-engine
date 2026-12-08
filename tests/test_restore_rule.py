"""restore_rule recovers archived rules (issue #16)."""
from __future__ import annotations


from mcm_engine.adapters.sqlite.storage import SqliteStorage
from mcm_engine.backends import RuleRow
from mcm_engine.config import NudgeConfig
from mcm_engine.db import KnowledgeDB
from mcm_engine.schema import migrate_core
from mcm_engine.tracker import SessionTracker
from mcm_engine.tools.rules import register_rules_tools


class FakeMCP:
    def __init__(self):
        self._tools = {}

    def tool(self):
        def deco(fn):
            self._tools[fn.__name__] = fn
            return fn
        return deco

    def __getitem__(self, name):
        return self._tools[name]


def _wire(tmp_path):
    db = KnowledgeDB(tmp_path / "r.db")
    migrate_core(db)
    mcp = FakeMCP()
    tracker = SessionTracker(NudgeConfig(
        store_reminder_turns=1000, checkpoint_turns=1000,
        mandatory_stop_turns=100000,
    ))
    register_rules_tools(mcp, db, tracker, "t")
    return mcp, SqliteStorage(db=db), None


# ---- restore_rule ----

def test_restore_rule_by_ids(tmp_path):
    mcp, storage, _ = _wire(tmp_path)
    rid = storage.insert_rule(RuleRow(id=0, title="R", keywords="kw", content="c"))
    storage.soft_delete_rule(rid)
    res = mcp["restore_rule"](rule_ids=[rid], actor="me")
    assert res["restored"] == 1 and res["rule_ids"] == [rid]
    assert storage.find_rule_by_title("R").archived is False
    assert "restored" in [e.event_type for e in storage.list_rule_events(rid)]


def test_restore_rule_all_archived(tmp_path):
    mcp, storage, _ = _wire(tmp_path)
    ids = [storage.insert_rule(RuleRow(id=0, title=f"R{i}", keywords="kw", content="c"))
           for i in range(3)]
    storage.soft_delete_rule(ids[0])
    storage.soft_delete_rule(ids[1])
    res = mcp["restore_rule"](all_archived=True)
    assert res["restored"] == 2
    assert storage.find_rule_by_title("R0").archived is False
    assert storage.find_rule_by_title("R1").archived is False
    # the never-archived one is untouched (no spurious restore)
    assert storage.find_rule_by_title("R2").archived is False


def test_restore_rule_noop_on_unarchived(tmp_path):
    mcp, storage, _ = _wire(tmp_path)
    rid = storage.insert_rule(RuleRow(id=0, title="Live", keywords="kw", content="c"))
    res = mcp["restore_rule"](rule_ids=[rid])
    assert res["restored"] == 0
