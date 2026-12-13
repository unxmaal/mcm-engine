"""Tests for the rule tools."""
import pytest

from mcm_engine.config import NudgeConfig
from mcm_engine.tracker import SessionTracker
from mcm_engine.tools.knowledge import register_knowledge_tools
from mcm_engine.tools.rules import (
    register_rules_tools,
)
from mcm_engine.tools.search import register_search_tools
from mcm_engine.tools.session import register_session_tools


class FakeMCP:
    def __init__(self):
        self._tools = {}

    def tool(self):
        def decorator(fn):
            self._tools[fn.__name__] = fn
            return fn
        return decorator

    def __getitem__(self, name):
        return self._tools[name]


@pytest.fixture
def rules_env(db, project_root):
    """Full tool environment with rules tools registered."""
    mcp = FakeMCP()
    tracker = SessionTracker(NudgeConfig(
        store_reminder_turns=100,
        checkpoint_turns=100,
        mandatory_stop_turns=200,
    ))
    rules_path = project_root / "rules"

    search_all_fn = register_search_tools(mcp, db, tracker, [])
    register_knowledge_tools(mcp, db, tracker, "test-project", search_all_fn)
    register_session_tools(mcp, db, tracker, "test-project", [])
    register_rules_tools(mcp, db, tracker, "test-project")

    return mcp, db, tracker, rules_path, project_root


# --- add_rule tests ---

class TestAddRule:
    def test_stores_the_rule_in_the_database_only(self, rules_env):
        mcp, db, tracker, rules_path, project_root = rules_env
        result = mcp["add_rule"](
            title="Test Rule",
            keywords="test, rule",
            content="This is a test rule.",
            category="testing",
        )
        assert "Rule added" in result
        assert "File:" not in result

        row = db.execute("SELECT * FROM rules WHERE title = 'Test Rule'").fetchone()
        assert row["keywords"] == "test, rule"
        assert row["category"] == "testing"
        assert row["content"] == "This is a test rule."
        assert row["content_hash"]
        assert not row["file_path"]
        assert not list(project_root.rglob("*.md"))

    def test_content_hash_follows_the_content(self, rules_env):
        mcp, db, tracker, rules_path, project_root = rules_env
        mcp["add_rule"](title="Hashed", keywords="k", content="v1")
        active = "SELECT content_hash FROM rules WHERE title = 'Hashed' AND status = 'active'"
        h1 = db.execute(active).fetchone()[0]
        mcp["add_rule"](title="Hashed", keywords="k", content="v2")
        h2 = db.execute(active).fetchone()[0]
        assert h1 and h2 and h1 != h2

    def test_dedup_updates_existing(self, rules_env):
        mcp, db, tracker, rules_path, project_root = rules_env
        mcp["add_rule"](title="Dup Rule", keywords="first", content="v1")
        result = mcp["add_rule"](title="Dup Rule", keywords="second", content="v2")
        assert "Rule revised" in result

        rows = db.execute(
            "SELECT * FROM rules WHERE title = 'Dup Rule' AND status = 'active'").fetchall()
        assert len(rows) == 1
        assert rows[0]["keywords"] == "second"

# --- read_rule tests ---

class TestReadRule:
    def test_reads_the_stored_body_by_label(self, rules_env):
        mcp, db, tracker, rules_path, project_root = rules_env
        mcp["add_rule"](
            title="Readable Rule",
            keywords="read",
            content="# Readable Rule\n\nContent here.\n",
            file_path="rules/readable.md",
        )
        result = mcp["read_rule"](file_path="rules/readable.md")
        assert "# Readable Rule" in result
        assert "Content here." in result

    def test_increments_hit_count(self, rules_env):
        mcp, db, tracker, rules_path, project_root = rules_env
        mcp["add_rule"](
            title="Counter Rule",
            keywords="counter",
            content="Body.",
            file_path="rules/counter.md",
        )

        mcp["read_rule"](file_path="rules/counter.md")
        mcp["read_rule"](file_path="rules/counter.md")

        row = db.execute(
            "SELECT hit_count FROM rules WHERE file_path = 'rules/counter.md'"
        ).fetchone()
        assert row["hit_count"] >= 2

    def test_handles_missing(self, rules_env):
        mcp, db, tracker, rules_path, project_root = rules_env
        result = mcp["read_rule"](file_path="rules/nope.md")
        assert "not found" in result


# --- promote_to_rule tests ---

class TestPromoteToRule:
    def test_from_knowledge(self, rules_env):
        mcp, db, tracker, rules_path, project_root = rules_env
        mcp["add_knowledge"](
            topic="WAL mode",
            summary="Use WAL for concurrency",
            detail="WAL allows concurrent reads while writing",
            tags="sqlite,wal",
        )
        row = db.execute("SELECT id FROM knowledge LIMIT 1").fetchone()

        result = mcp["promote_to_rule"](
            source_type="knowledge",
            source_id=row["id"],
            title="SQLite WAL Mode",
            category="database",
        )
        assert "Rule added" in result
        rule = db.execute("SELECT content FROM rules WHERE title = 'SQLite WAL Mode'").fetchone()
        assert "WAL allows concurrent reads" in rule["content"]
        assert not list(project_root.rglob("*.md"))

    def test_from_negative(self, rules_env):
        mcp, db, tracker, rules_path, project_root = rules_env
        mcp["add_negative"](
            category="build",
            what_failed="inline C in YAML",
            why_failed="unmaintainable",
            correct_approach="use patches/ dir",
        )
        row = db.execute("SELECT id FROM negative_knowledge LIMIT 1").fetchone()

        result = mcp["promote_to_rule"](
            source_type="negative",
            source_id=row["id"],
            title="No Inline C in YAML",
            category="build",
        )
        assert "Rule added" in result

    def test_from_error(self, rules_env):
        mcp, db, tracker, rules_path, project_root = rules_env
        mcp["report_error"](
            error_text="undefined reference to getline",
            context="linking nano",
        )
        row = db.execute("SELECT id FROM errors LIMIT 1").fetchone()

        # Add root_cause and fix to the error
        from mcm_engine.adapters.sqlite.storage import SqliteStorage
        SqliteStorage(db=db).update_error(
            row["id"], root_cause="IRIX lacks getline", fix="use compat getline")

        result = mcp["promote_to_rule"](
            source_type="error",
            source_id=row["id"],
            title="IRIX Missing getline",
            category="compat",
        )
        assert "Rule added" in result

    def test_invalid_source_type(self, rules_env):
        mcp, db, tracker, rules_path, project_root = rules_env
        result = mcp["promote_to_rule"](
            source_type="invalid",
            source_id=1,
            title="Nope",
        )
        assert "Invalid source_type" in result

    def test_missing_source_id(self, rules_env):
        mcp, db, tracker, rules_path, project_root = rules_env
        result = mcp["promote_to_rule"](
            source_type="knowledge",
            source_id=9999,
            title="Nope",
        )
        assert "not found" in result


class TestRulesIntegration:
    def test_search_finds_rules(self, rules_env):
        mcp, db, tracker, rules_path, project_root = rules_env
        mcp["add_rule"](
            title="IRIX dlmalloc in executables only",
            keywords="dlmalloc, malloc, heap",
            content="Never link dlmalloc into shared libraries.",
            category="linker",
        )

        result = mcp["search"](query="dlmalloc")
        assert "RULE" in result
        assert "dlmalloc" in result.lower()

    def test_report_error_auto_searches_rules(self, rules_env):
        mcp, db, tracker, rules_path, project_root = rules_env
        mcp["add_rule"](
            title="IRIX lacks getline",
            keywords="getline, undefined, missing",
            content="Use compat getline implementation.",
            category="compat",
        )

        result = mcp["report_error"](error_text="undefined reference to getline")
        assert "Error logged" in result
        # Should find the rule about getline
        assert "getline" in result.lower()

    def test_session_start_shows_rules_count(self, rules_env):
        mcp, db, tracker, rules_path, project_root = rules_env
        mcp["add_rule"](title="Rule A", keywords="a", content="body a")
        mcp["add_rule"](title="Rule B", keywords="b", content="body b")

        result = mcp["session_start"]()
        assert "Rules indexed: 2" in result
