"""#233: the database is the only store. No tool reads or writes a rule file,
the watcher and the mirror are gone, and sync_rules refuses."""
from __future__ import annotations

import importlib
import inspect
import tomllib
from pathlib import Path

import pytest

from mcm_engine.adapters.sqlite.storage import SqliteStorage
from mcm_engine.backends import EntityType, RuleRow
from mcm_engine.config import NudgeConfig, load_config
from mcm_engine.db import KnowledgeDB
from mcm_engine.schema import migrate_core
from mcm_engine.tools.rules import register_rules_tools
from mcm_engine.tracker import SessionTracker

REPO = Path(__file__).resolve().parent.parent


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


@pytest.fixture
def wired(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    db = KnowledgeDB(tmp_path / "r.db")
    migrate_core(db)
    mcp = FakeMCP()
    tracker = SessionTracker(NudgeConfig(
        store_reminder_turns=1000, checkpoint_turns=1000,
        mandatory_stop_turns=100000,
    ))
    if "project_root" in inspect.signature(register_rules_tools).parameters:
        register_rules_tools(mcp, db, tracker, "t", [tmp_path / "rules"], tmp_path)
    else:
        register_rules_tools(mcp, db, tracker, "t")
    return mcp, SqliteStorage(db=db), tmp_path


def _md_files(root: Path) -> list[Path]:
    return sorted(root.rglob("*.md"))


def test_add_rule_writes_no_file(wired):
    mcp, storage, root = wired
    out = mcp["add_rule"](title="DB only", keywords="kw", content="body", category="cat")
    assert _md_files(root) == []
    row = storage.find_rule_by_title("DB only")
    assert row.content == "body"
    assert not row.file_path
    assert "File:" not in out


def test_add_rule_keeps_file_path_as_a_label_without_touching_disk(wired):
    mcp, storage, root = wired
    out = mcp["add_rule"](title="Labelled", keywords="kw", content="body",
                          file_path="rules/cat/labelled.md")
    assert "does not exist" not in out
    assert _md_files(root) == []
    assert storage.find_rule_by_title("Labelled").file_path == "rules/cat/labelled.md"
    assert "body" in mcp["read_rule"]("rules/cat/labelled.md")


def test_add_rule_does_not_read_a_body_from_disk(wired):
    mcp, storage, root = wired
    on_disk = root / "seed.md"
    on_disk.write_text("# Seed\n\n**Keywords:** kw\n\nDISK BODY\n", encoding="utf-8")
    out = mcp["add_rule"](title="Seed", keywords="kw", file_path="seed.md")
    assert storage.find_rule_by_title("Seed") is None
    assert "content" in out and "not added" in out.lower()


def test_read_rule_serves_the_stored_body_not_the_file(wired):
    mcp, storage, root = wired
    path = root / "stale.md"
    path.write_text("DISK BODY", encoding="utf-8")
    storage.insert_rule(RuleRow(id=0, title="Stale", keywords="kw",
                                file_path=str(path), content="DB BODY"))
    out = mcp["read_rule"](str(path))
    assert "DB BODY" in out
    assert "DISK BODY" not in out


def test_read_rule_does_not_serve_a_file_with_no_row(wired):
    mcp, _storage, root = wired
    path = root / "loose.md"
    path.write_text("DISK BODY", encoding="utf-8")
    out = mcp["read_rule"](str(path))
    assert "DISK BODY" not in out
    assert "not found" in out.lower()


def test_sync_rules_refuses_and_changes_nothing(wired):
    mcp, storage, root = wired
    (root / "rules").mkdir()
    (root / "rules" / "new.md").write_text(
        "# From disk\n\n**Keywords:** kw\n\nbody\n", encoding="utf-8")
    kept = storage.insert_rule(RuleRow(id=0, title="Kept", keywords="kw",
                                       file_path="rules/gone.md", content="x"))
    out = mcp["sync_rules"](actor="a", source_repo="r", source_ref="f",
                            source_commit="c", force=True)
    assert "removed" in out.lower()
    assert "add_rule" in out
    assert storage.find_rule_by_title("From disk") is None
    assert not storage.find_by_id(EntityType.RULE, kept).archived


@pytest.mark.parametrize("module", [
    "mcm_engine.files", "mcm_engine.files.watcher", "mcm_engine.mirror",
    "mcm_engine.rules_links", "mcm_engine.destructive",
])
def test_the_file_sync_modules_are_gone(module):
    with pytest.raises(ModuleNotFoundError):
        importlib.import_module(module)


def test_watchdog_is_not_a_dependency():
    deps = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))["project"]["dependencies"]
    assert not [d for d in deps if d.startswith("watchdog")]


def test_the_server_has_no_watcher():
    from mcm_engine.server import MCMServer
    assert not hasattr(MCMServer, "start_watcher")
    assert not hasattr(MCMServer, "stop_watcher")


def _config(tmp_path, body: str):
    p = tmp_path / "mcm-engine.yaml"
    p.write_text("project_name: t\n" + body, encoding="utf-8")
    return load_config(p, tmp_path)


def test_config_refuses_files_mode(tmp_path, monkeypatch):
    monkeypatch.delenv("MCM_SOURCE_OF_TRUTH", raising=False)
    with pytest.raises(ValueError, match="files"):
        _config(tmp_path, "source_of_truth: files\n")


def test_config_refuses_files_mode_from_the_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("MCM_SOURCE_OF_TRUTH", "files")
    with pytest.raises(ValueError, match="files"):
        _config(tmp_path, "")


def test_config_accepts_database_mode_and_an_old_rules_path(tmp_path, monkeypatch):
    monkeypatch.delenv("MCM_SOURCE_OF_TRUTH", raising=False)
    cfg = _config(tmp_path, "source_of_truth: database\nrules_path: rules/\n")
    assert not hasattr(cfg, "rules_path")
    assert not hasattr(cfg, "source_of_truth")
    assert not hasattr(cfg, "files_are_authoritative")


def test_export_mirror_command_is_gone(capsys, monkeypatch):
    from mcm_engine import cli
    monkeypatch.setattr("sys.argv", ["mcm-engine", "export-mirror", "--out", "x", "--remote"])
    monkeypatch.setattr(cli, "cmd_export_mirror", lambda args: None, raising=False)
    with pytest.raises(SystemExit) as e:
        cli.main()
    assert e.value.code == 2
    assert "invalid choice" in capsys.readouterr().err
