"""#236 a failed entries backfill stops the server; #237 replay-queries and
corpus-census leave the store as they found it; #238 no command prints a
store's password."""
from __future__ import annotations

import dataclasses
import json
import sqlite3
import sys
from pathlib import Path

import pytest

from mcm_engine.backends import ErrorRow, KnowledgeRow, NegativeRow, RuleRow
from mcm_engine.cli import main as cli_main
from mcm_engine.config import MCMConfig
from mcm_engine import entries as entries_mod
from mcm_engine.entries import EntriesBackfillError, divergence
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


def _store_with_a_backfill_that_cannot_verify(tmp_path, monkeypatch) -> MCMConfig:
    cfg = MCMConfig(project_name="t", db_path=str(tmp_path / "k.db"),
                    log_path=str(tmp_path / "log.txt"))
    open_context(str(tmp_path / "k.db")).storage._db.close()
    c = sqlite3.connect(str(tmp_path / "k.db"))
    c.execute("INSERT INTO knowledge (topic, summary, detail) VALUES ('t', 's', 'kept?')")
    c.execute("DELETE FROM entries")
    c.execute("DELETE FROM entry_ids")
    c.commit()
    c.close()
    real = entries_mod._TO_ENTRY["knowledge"]
    monkeypatch.setitem(entries_mod._TO_ENTRY, "knowledge",
                        lambda r: dataclasses.replace(real(r), body=None))
    return cfg


def test_server_refuses_to_start_when_the_backfill_does_not_verify(tmp_path, monkeypatch):
    cfg = _store_with_a_backfill_that_cannot_verify(tmp_path, monkeypatch)
    with pytest.raises(EntriesBackfillError):
        MCMServer(cfg, project_root=tmp_path)


def _drifted_store(tmp_path) -> str:
    path = str(tmp_path / "k.db")
    ctx = open_context(path)
    _seed(ctx.storage)
    ctx.storage.delete_entry("knowledge", 1)
    ctx.storage._db.close()
    return path


def _drift(path: str) -> list[str]:
    ctx = open_context(path, ensure=False)
    try:
        return divergence(ctx.storage)
    finally:
        ctx.storage._db.close()


def test_replay_queries_does_not_repair_the_store_it_reads(tmp_path, capsys, monkeypatch):
    path = _drifted_store(tmp_path)
    before = _drift(path)
    assert before
    monkeypatch.setattr(sys, "argv", ["mcm-engine", "replay-queries", str(FIXTURE),
                                      "--store", path])
    cli_main()
    capsys.readouterr()
    assert _drift(path) == before


def test_replay_queries_prepare_migrates_and_repairs(tmp_path, capsys, monkeypatch):
    path = _drifted_store(tmp_path)
    monkeypatch.setattr(sys, "argv", ["mcm-engine", "replay-queries", str(FIXTURE),
                                      "--store", path, "--prepare"])
    cli_main()
    capsys.readouterr()
    assert _drift(path) == []


def test_corpus_census_does_not_change_the_store(tmp_path, capsys, monkeypatch):
    path = _drifted_store(tmp_path)
    before = _drift(path)
    monkeypatch.setattr(sys, "argv", ["mcm-engine", "corpus-census", path])
    cli_main()
    assert "knowledge" in capsys.readouterr().out
    assert _drift(path) == before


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
