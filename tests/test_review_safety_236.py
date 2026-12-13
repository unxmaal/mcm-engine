"""#236 a failed entries backfill stops the server; #237 replay-queries and
corpus-census leave the store as they found it; #238 no command prints a
store's password."""
from __future__ import annotations

import dataclasses
import json
import shutil
import sqlite3
import sys
from pathlib import Path

import pytest

from mcm_engine.backends import ErrorRow, KnowledgeRow, NegativeRow, RuleRow
from mcm_engine.cli import main as cli_main
from mcm_engine.config import MCMConfig
from mcm_engine import entries as entries_mod
from mcm_engine.entries import EntriesBackfillError
from mcm_engine.replay_queries import open_context
from mcm_engine.server import MCMServer

FIXTURE = Path(__file__).parent / "fixtures" / "replay_mini.jsonl"


def _seed(storage):
    storage.insert_knowledge(KnowledgeRow(id=0, topic="mahjong timer", summary="turn clock",
                                          detail="body", tags="mj"))
    storage.insert_negative(NegativeRow(id=0, category="measurement", what_failed="counted sets",
                                        why_failed="zebra", correct_approach="rank"))
    storage.insert_error(ErrorRow(id=0, pattern="database is locked", context="wal"))
    storage.insert_rule(RuleRow(id=0, title="Nudge deadlock fix", keywords="nudge",
                                content="# body", description="d", file_path="rules/x.md"))

DSN = "postgresql://mcm:s3cret-pw@db.example:5432/mcm"


STORE_4_1 = Path(__file__).parent / "fixtures" / "store_4_1.sqlite"


def _store_4_1(tmp_path) -> str:
    path = str(tmp_path / "k.db")
    shutil.copy(STORE_4_1, path)
    return path


def _has_old_tables(path: str) -> bool:
    with sqlite3.connect(path) as c:
        return c.execute("SELECT COUNT(*) FROM sqlite_master WHERE type = 'table' "
                         "AND name IN ('knowledge', 'rules')").fetchone()[0] == 2


def test_server_refuses_to_start_when_the_last_check_does_not_pass(tmp_path, monkeypatch):
    cfg = MCMConfig(project_name="t", db_path=_store_4_1(tmp_path),
                    log_path=str(tmp_path / "log.txt"))
    real = entries_mod._TO_ENTRY["knowledge"]
    monkeypatch.setitem(entries_mod._TO_ENTRY, "knowledge",
                        lambda r: dataclasses.replace(real(r), body=None))
    with pytest.raises(EntriesBackfillError):
        MCMServer(cfg, project_root=tmp_path)
    assert _has_old_tables(cfg.db_path)


def test_replay_queries_does_not_migrate_the_store_it_reads(tmp_path, capsys, monkeypatch):
    path = _store_4_1(tmp_path)
    monkeypatch.setattr(sys, "argv", ["mcm-engine", "replay-queries", str(FIXTURE),
                                      "--store", path])
    # An older store is refused, with what to do; reading it never migrates it.
    with pytest.raises(SystemExit) as exc:
        cli_main()
    assert exc.value.code == 2
    assert "--prepare on a COPY" in capsys.readouterr().err
    assert _has_old_tables(path)


def test_replay_queries_refuses_a_store_newer_than_this_build(tmp_path, capsys, monkeypatch):
    import sqlite3
    from mcm_engine.replay_queries import open_context
    from mcm_engine.schema import CORE_VERSION
    path = str(tmp_path / "new.db")
    open_context(path)
    with sqlite3.connect(path) as conn:
        conn.execute("UPDATE _mcm_versions SET version = ? WHERE component = 'core'",
                     (CORE_VERSION + 1,))
    monkeypatch.setattr(sys, "argv", ["mcm-engine", "replay-queries", str(FIXTURE),
                                      "--store", path])
    with pytest.raises(SystemExit) as exc:
        cli_main()
    assert exc.value.code == 2
    assert "Use the build that wrote it" in capsys.readouterr().err


def test_replay_queries_prepare_migrates(tmp_path, capsys, monkeypatch):
    path = _store_4_1(tmp_path)
    monkeypatch.setattr(sys, "argv", ["mcm-engine", "replay-queries", str(FIXTURE),
                                      "--store", path, "--prepare"])
    cli_main()
    capsys.readouterr()
    assert not _has_old_tables(path)


def test_corpus_census_does_not_change_the_store(tmp_path, capsys, monkeypatch):
    path = _store_4_1(tmp_path)
    def rows():
        with sqlite3.connect(path) as c:
            return [c.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                    for t in ("knowledge", "rules", "entries", "entry_ids")]
    before = rows()
    monkeypatch.setattr(sys, "argv", ["mcm-engine", "corpus-census", path])
    cli_main()
    assert "knowledge" in capsys.readouterr().out
    assert _has_old_tables(path) and rows() == before


def _sqlite_behind_a_dsn(tmp_path, monkeypatch):
    path = str(tmp_path / "k.db")
    _seed(open_context(path).storage)
    import mcm_engine.replay_queries as rq
    real = rq.open_context
    monkeypatch.setattr(rq, "open_context", lambda store, **kw: real(path, **kw))


def test_corpus_verify_entries_does_not_print_the_password(tmp_path, capsys, monkeypatch):
    _sqlite_behind_a_dsn(tmp_path, monkeypatch)
    monkeypatch.setattr(sys, "argv", ["mcm-engine", "corpus-verify-entries", "--store", DSN])
    cli_main()
    out = capsys.readouterr().out
    assert "s3cret-pw" not in out
    assert json.loads(out)["store"] == "postgresql://mcm:***@db.example:5432/mcm"


def test_replay_queries_does_not_print_or_save_the_password(tmp_path, capsys, monkeypatch):
    _sqlite_behind_a_dsn(tmp_path, monkeypatch)
    report = tmp_path / "report.json"
    monkeypatch.setattr(sys, "argv", ["mcm-engine", "replay-queries", str(FIXTURE),
                                      "--store", DSN, "--out", str(report)])
    cli_main()
    assert "s3cret-pw" not in capsys.readouterr().out
    assert "s3cret-pw" not in Path(report).read_text(encoding="utf-8")
