"""Shared fixtures for mcm-engine tests."""
import os
import sqlite3
import sys
import tempfile
from pathlib import Path

import pytest

from mcm_engine.config import MCMConfig, NudgeConfig
from mcm_engine.db import KnowledgeDB
from mcm_engine.plugin import MCMPlugin, SearchScope
from mcm_engine.schema import migrate_core
from mcm_engine.tracker import SessionTracker

# A hook started by a test must not find the project of the session running the tests (#349).
os.environ.pop("CLAUDE_PROJECT_DIR", None)

GIVEN_POSTGRES_DSN = os.environ.get("MCM_TEST_POSTGRES_DSN", "")
_RUN_DATABASE = ""


def _own_database() -> None:
    """This run's own database on the server it was given: two runs at once never share a schema (#465)."""
    global _RUN_DATABASE
    if not GIVEN_POSTGRES_DSN or _RUN_DATABASE:
        return
    import atexit
    import uuid
    from urllib.parse import urlsplit, urlunsplit

    import psycopg
    from psycopg.conninfo import make_conninfo

    name = f"mcm_run_{os.getpid()}_{uuid.uuid4().hex[:8]}"
    with psycopg.connect(GIVEN_POSTGRES_DSN, autocommit=True) as c:
        c.execute(f'CREATE DATABASE "{name}"')
    _RUN_DATABASE = name
    # A URL stays a URL: code and tests tell Postgres from SQLite by how the text begins.
    url = urlsplit(GIVEN_POSTGRES_DSN)
    os.environ["MCM_TEST_POSTGRES_DSN"] = (urlunsplit(url._replace(path="/" + name)) if url.scheme
                                           else make_conninfo(GIVEN_POSTGRES_DSN, dbname=name))
    atexit.register(_drop_own_database)


def _drop_own_database() -> None:
    global _RUN_DATABASE
    if not _RUN_DATABASE:
        return
    import psycopg

    name, _RUN_DATABASE = _RUN_DATABASE, ""
    os.environ["MCM_TEST_POSTGRES_DSN"] = GIVEN_POSTGRES_DSN
    with psycopg.connect(GIVEN_POSTGRES_DSN, autocommit=True) as c:
        c.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


_own_database()


def pytest_unconfigure(config):
    _drop_own_database()


@pytest.fixture(autouse=True)
def _scratch_identity(tmp_path_factory, monkeypatch):
    """A server started by a test keeps its key under the test run's own directory (#433)."""
    monkeypatch.setenv("MCM_IDENTITY_DIR", str(tmp_path_factory.getbasetemp() / "identity"))


@pytest.fixture(autouse=True)
def _sse_exit_flag_kept():
    """Fails the test that leaves the SSE library's process-wide exit flag set, not the SSE tests after it (#437)."""
    yield
    from sse_starlette.sse import AppStatus

    if AppStatus.should_exit:
        AppStatus.should_exit = False
        pytest.fail("this test left sse_starlette's AppStatus.should_exit set: every later SSE reply in this "
                    "process would end unsent (#437). A server started in-process must take no signal handler.")


def _tool_homes() -> dict:
    """Where the tools the suite runs keep their caches and settings, fixed before HOME moves."""
    import shutil
    import subprocess

    kept = {}
    if shutil.which("go"):
        for name in ("GOCACHE", "GOPATH", "GOMODCACHE"):
            kept[name] = subprocess.run(["go", "env", name], capture_output=True, text=True).stdout.strip()
    if shutil.which("uv"):
        kept["UV_CACHE_DIR"] = subprocess.run(["uv", "cache", "dir"], capture_output=True, text=True).stdout.strip()
    home = os.path.expanduser("~")
    for name, path in (("DOCKER_CONFIG", os.path.join(home, ".docker")), ("GIT_CONFIG_GLOBAL", os.path.join(home, ".gitconfig"))):
        if os.path.exists(path):
            kept[name] = path
    return {k: v for k, v in kept.items() if v and k not in os.environ}


@pytest.fixture(autouse=True, scope="session")
def _no_pairing_of_this_machine(tmp_path_factory):
    """A hook started by a test belongs to a user with no pairing: the config directory is the run's own (#445).
    Once a user is paired nothing in the environment moves the hook off that pairing, so the user itself is replaced."""
    user = tmp_path_factory.getbasetemp() / "user"
    moved = {"XDG_CONFIG_HOME": str(user / "config"), "APPDATA": str(user / "appdata")}
    if sys.platform == "darwin":
        moved = {**_tool_homes(), **moved, "HOME": str(user)}
    user.mkdir(parents=True, exist_ok=True)
    before = {name: os.environ.get(name) for name in moved}
    os.environ.update(moved)
    yield
    for name, value in before.items():
        if value is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = value


@pytest.fixture
def tmp_dir(tmp_path):
    """A temporary directory for test files."""
    return tmp_path


@pytest.fixture
def db(tmp_path):
    """A KnowledgeDB instance with core schema applied."""
    db_path = tmp_path / "test.db"
    database = KnowledgeDB(db_path)
    migrate_core(database)
    return database


@pytest.fixture
def tracker():
    """A SessionTracker with default config."""
    return SessionTracker(NudgeConfig())


@pytest.fixture
def config(tmp_path):
    """A basic MCMConfig."""
    return MCMConfig(
        project_name="test-project",
        db_path=str(tmp_path / "test.db"),
    )


class MockPlugin(MCMPlugin):
    """A test plugin that creates a custom table and search scope."""

    @property
    def name(self) -> str:
        return "mock-plugin"

    @property
    def version(self) -> int:
        return 1

    def get_schema_sql(self) -> str:
        return """
        CREATE TABLE IF NOT EXISTS mock_data (
            id INTEGER PRIMARY KEY,
            title TEXT NOT NULL,
            body TEXT,
            created_at TEXT DEFAULT (datetime('now'))
        );

        CREATE VIRTUAL TABLE IF NOT EXISTS mock_fts USING fts5(
            title, body,
            content='mock_data',
            content_rowid='id'
        );

        CREATE TRIGGER IF NOT EXISTS mock_ai AFTER INSERT ON mock_data BEGIN
            INSERT INTO mock_fts(rowid, title, body)
            VALUES (new.id, new.title, new.body);
        END;
        """

    def get_search_scopes(self) -> list[SearchScope]:
        return [
            SearchScope(
                name="mock",
                label="MOCK",
                fts_table="mock_fts",
                base_table="mock_data",
                fts_columns=["title", "body"],
                display_columns=["title", "body"],
                like_columns=["title", "body"],
            )
        ]

    def on_session_start(self, db) -> dict[str, str]:
        row = db.execute("SELECT COUNT(*) as cnt FROM mock_data").fetchone()
        return {"Mock items": str(row["cnt"])}

    def get_nudge(self, tracker) -> str | None:
        if tracker.turn_count >= 5:
            return "MOCK NUDGE: Plugin says hello"
        return None


@pytest.fixture
def mock_plugin():
    """A MockPlugin instance."""
    return MockPlugin()


@pytest.fixture
def rules_dir(tmp_path):
    """A temporary rules directory."""
    d = tmp_path / "rules"
    d.mkdir()
    return d


@pytest.fixture
def project_root(tmp_path):
    """A temporary project root with rules dir."""
    rules = tmp_path / "rules"
    rules.mkdir()
    return tmp_path
