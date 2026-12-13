"""#193, last step: what only existed to bridge the old tables is gone."""
from __future__ import annotations

import importlib
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from mcm_engine.adapters.sqlite.search import SqliteSearch
from mcm_engine.backends import EntityType, SearchBackend
from mcm_engine.config import MCMConfig
from mcm_engine.server import MCMServer
from mcm_engine.transport import build_asgi_app

SRC = Path(__file__).resolve().parent.parent / "src" / "mcm_engine"


def test_the_reads_module_is_gone():
    with pytest.raises(ImportError):
        importlib.import_module("mcm_engine.reads")


def test_search_backends_have_one_search_method():
    assert not hasattr(SearchBackend, "search")
    assert not hasattr(SqliteSearch, "search")
    for path in ("adapters/postgres/search.py", "adapters/opensearch/search.py",
                 "adapters/sqlite/search.py"):
        assert "    def search(" not in (SRC / path).read_text(), path


def test_readyz_probes_search_through_search_entries(tmp_path):
    server = MCMServer(MCMConfig(project_name="t", db_path=str(tmp_path / "t.db")),
                       project_root=tmp_path)
    called = []
    real = server.ctx.search.search_entries
    server.ctx.search.search_entries = lambda *a, **k: (called.append((a, k)), real(*a, **k))[1]
    body = TestClient(build_asgi_app(server, transport="sse")).get("/readyz").json()
    assert body["checks"]["search"] == "ok" and called


def test_snapshot_inserts_through_the_one_typed_insert():
    text = (SRC / "corpus_snapshot.py").read_text()
    assert "insert_row(" in text
    for name in ("insert_knowledge", "insert_negative", "insert_error", "insert_rule"):
        assert name not in text, name


def test_typed_reads_come_from_storage(tmp_path):
    from mcm_engine.backends import KnowledgeRow
    from mcm_engine.replay_queries import open_context
    s = open_context(str(tmp_path / "k.db")).storage
    kid = s.insert_knowledge(KnowledgeRow(id=0, topic="t", summary="s"))
    assert s.find_by_id(EntityType.KNOWLEDGE, kid).topic == "t"
    assert s.entry_exists(EntityType.KNOWLEDGE, kid)
    assert [r.id for r in s.iter_entries(EntityType.KNOWLEDGE)] == [kid]
    assert [r.id for r in s.page_entries(EntityType.KNOWLEDGE)] == [kid]
    assert s.list_pinned(EntityType.KNOWLEDGE) == []
    assert s.count_by_type(EntityType.KNOWLEDGE) == 1
