"""#474: every command opens the configured store through one function."""
from __future__ import annotations

import ast
import http.client
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from .identity_support import free_port
from .test_entries_only_193 import BACKENDS, _dsn, _pg_exec
from .test_switch_covers_460 import Admin

from mcm_engine.backends import RuleRow
from mcm_engine.config import load_config
from mcm_engine.server import MCMServer

REPO = Path(__file__).resolve().parents[1]
SRC = REPO / "src" / "mcm_engine"
YAML = "project_name: t\ndb_path: t.db\n"
PG = ("MCM_BACKENDS_STORAGE", "MCM_BACKENDS_COUNTERS", "MCM_BACKENDS_SEARCH")


def _project(tmp: Path) -> Path:
    (tmp / "mcm-engine.yaml").write_text(YAML, encoding="utf-8")
    return tmp


def _server(tmp: Path) -> MCMServer:
    return MCMServer(load_config(config_path=tmp / "mcm-engine.yaml", project_root=tmp), project_root=tmp)


def _ask(port: int, method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=20)
    try:
        conn.request(method, path, json.dumps(body) if body is not None else None,
                     {"Content-Type": "application/json", "X-Mcm-Admin": "1",
                      "Origin": f"http://127.0.0.1:{port}"} if body is not None else {})
        reply = conn.getresponse()
        return reply.status, json.loads(reply.read() or b"{}")
    finally:
        conn.close()


def _admin_once(tmp: Path, env: dict | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "mcm_engine.cli", "admin", "--config", str(tmp / "mcm-engine.yaml"),
         "--project-root", str(tmp), "--host", "127.0.0.1", "--port", str(free_port())],
        cwd=str(tmp), env={**os.environ, **(env or {})}, capture_output=True, text=True, timeout=120)


@pytest.fixture(params=BACKENDS)
def backend(request, tmp_path, monkeypatch):
    _project(tmp_path)
    if request.param == "postgres":
        dsn = _dsn()
        pytest.importorskip("psycopg_pool")
        _pg_exec("DROP SCHEMA public CASCADE; CREATE SCHEMA public")
        for name in PG:
            monkeypatch.setenv(name, "postgres")
        monkeypatch.setenv("MCM_POSTGRES_DSN", dsn)
    return request.param


@pytest.mark.gauntlet("nothing-and-failed-return-the-same-value", site="src/mcm_engine/admin/app.py:serve:chooser")
@pytest.mark.gauntlet("nothing-and-failed-return-the-same-value", site="src/mcm_engine/server.py:MCMServer.__init__:chooser")
def test_admin_shows_a_rule_the_server_stored_and_the_server_reads_its_edit(backend, tmp_path):
    server = _server(tmp_path)
    rule = server.ctx.storage.insert_rule(RuleRow(id=0, title="numbat rule", keywords="k", content="body"))
    with Admin(tmp_path, "127.0.0.1") as admin:
        status, listed = _ask(admin.port, "GET", "/api/rules")
        assert status == 200, listed
        assert [r["title"] for r in listed["rules"]] == ["numbat rule"]
        assert listed["store"] == str(server.ctx.storage.identity)
        status, said = _ask(admin.port, "POST", f"/api/rules/{rule}/metadata", {"importance": 2})
        assert status == 200, said
        assert str(server.ctx.storage.identity) in admin.text()
    assert _server(tmp_path).ctx.storage.find_rule_by_title("numbat rule").importance == 2


def test_admin_start_line_names_the_file(tmp_path):
    _project(tmp_path)
    _server(tmp_path)
    with Admin(tmp_path, "127.0.0.1") as admin:
        said = admin.text()
    assert (tmp_path / "t.db").resolve().as_posix() in said.replace("\\", "/"), said
    assert ":memory:" not in said


def test_admin_refuses_when_the_configured_store_is_absent(tmp_path):
    _project(tmp_path)
    ran = _admin_once(tmp_path)
    assert ran.returncode == 2, ran.stdout + ran.stderr
    assert "t.db" in ran.stderr and "no store" in ran.stderr
    assert not (tmp_path / "t.db").exists()
    assert "admin UI on" not in ran.stdout


def test_admin_refuses_a_file_that_is_not_a_store(tmp_path):
    _project(tmp_path)
    (tmp_path / "t.db").write_bytes(b"")
    ran = _admin_once(tmp_path)
    assert ran.returncode == 2, ran.stdout + ran.stderr
    assert "t.db" in ran.stderr and "cannot read" in ran.stderr
    assert "admin UI on" not in ran.stdout


def test_admin_waits_for_a_database_it_cannot_reach_and_says_so(tmp_path):
    pytest.importorskip("psycopg_pool")
    _project(tmp_path)
    env = {name: "postgres" for name in PG}
    env["MCM_POSTGRES_DSN"] = f"postgresql://nobody:nothing@127.0.0.1:{free_port()}/absent?connect_timeout=2"
    proc = subprocess.Popen(
        [sys.executable, "-m", "mcm_engine.cli", "admin", "--config", str(tmp_path / "mcm-engine.yaml"),
         "--project-root", str(tmp_path), "--host", "127.0.0.1", "--port", str(free_port())],
        cwd=str(tmp_path), env={**os.environ, **env}, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    seen: list[str] = []
    reader = threading.Thread(target=lambda: [seen.append(line) for line in proc.stderr], daemon=True)
    reader.start()
    try:
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline and not any("waiting for the database" in line for line in seen):
            assert proc.poll() is None, "it waits; it does not give up: " + "".join(seen)
            time.sleep(0.2)
    finally:
        proc.terminate()
        proc.wait(timeout=30)
    err = "".join(seen)
    assert "waiting for the database" in err and "nothing" not in err
    assert "admin UI on" not in proc.stdout.read()


def test_open_store_opens_the_configured_file(tmp_path):
    from mcm_engine.wiring import open_store

    _project(tmp_path)
    _server(tmp_path)
    config = load_config(config_path=tmp_path / "mcm-engine.yaml", project_root=tmp_path)
    ctx = open_store(config, tmp_path)
    assert ctx.storage.identity.location == str((tmp_path / "t.db").resolve())
    assert ctx.counters is not None and ctx.search is not None


def test_open_store_refuses_a_store_other_than_the_configured_one(tmp_path):
    from mcm_engine.authority import WrongStoreError
    from mcm_engine.wiring import open_store

    _project(tmp_path)
    config = load_config(config_path=tmp_path / "mcm-engine.yaml", project_root=tmp_path)
    config.backends.storage_options["db_path"] = ":memory:"
    with pytest.raises(WrongStoreError) as caught:
        open_store(config, tmp_path)
    assert "t.db" in str(caught.value) and ":memory:" in str(caught.value)


def test_open_store_must_exist_makes_no_file(tmp_path):
    from mcm_engine.authority import WrongStoreError
    from mcm_engine.wiring import open_store

    _project(tmp_path)
    config = load_config(config_path=tmp_path / "mcm-engine.yaml", project_root=tmp_path)
    with pytest.raises(WrongStoreError):
        open_store(config, tmp_path, must_exist=True)
    assert not (tmp_path / "t.db").exists()


@pytest.mark.gauntlet("nothing-and-failed-return-the-same-value", site="src/mcm_engine/hooks/session_end.py:_write_local:chooser")
def test_session_end_hook_writes_the_configured_store(tmp_path):
    from mcm_engine.hooks import session_end

    _project(tmp_path)
    server = _server(tmp_path)
    session_end._write_local(tmp_path, {"cc_session_id": "s-474", "out_tokens": 7})
    assert [m.cc_session_id for m in server.ctx.storage.list_session_metrics()] == ["s-474"]


@pytest.mark.gauntlet("nothing-and-failed-return-the-same-value", site="src/mcm_engine/hooks/pre_compact.py:_write_local:chooser")
def test_pre_compact_hook_writes_the_configured_store(tmp_path):
    from mcm_engine.hooks import pre_compact

    _project(tmp_path)
    server = _server(tmp_path)
    pre_compact._write_local(tmp_path, {"progress": "numbat progress"})
    assert server.ctx.storage.get_last_snapshot().progress == "numbat progress"


@pytest.mark.gauntlet("nothing-and-failed-return-the-same-value", site="src/mcm_engine/hooks/mcp_enforcement.py:_local_recall:chooser")
def test_ambient_recall_reads_the_configured_store(tmp_path):
    from mcm_engine.hooks import mcp_enforcement

    _project(tmp_path)
    server = _server(tmp_path)
    server.ctx.storage.insert_rule(RuleRow(id=0, title="numbat rule", keywords="numbat", content="numbat body"))
    found = mcp_enforcement._local_recall("numbat", tmp_path)
    assert found and found[0] == "numbat rule"


@pytest.mark.parametrize("hook", ["session_end", "pre_compact", "mcp_enforcement"])
def test_a_hook_makes_no_store_where_none_is_configured(hook, tmp_path):
    import importlib

    from mcm_engine.authority import WrongStoreError

    _project(tmp_path)
    module = importlib.import_module(f"mcm_engine.hooks.{hook}")
    with pytest.raises(WrongStoreError):
        if hook == "mcp_enforcement":
            module._local_recall("numbat", tmp_path)
        else:
            module._write_local(tmp_path, {"cc_session_id": "s", "progress": "p"})
    assert not (tmp_path / "t.db").exists()


def _calls(tree: ast.AST) -> set[str]:
    return {node.func.id if isinstance(node.func, ast.Name) else node.func.attr
            for node in ast.walk(tree) if isinstance(node, ast.Call)
            and isinstance(node.func, (ast.Name, ast.Attribute))}


def test_only_wiring_builds_a_context_from_a_config():
    """A caller that builds its own context skips the path wiring: the cause of #474."""
    builders = {"build_context", "build_verified_context"}
    outside = sorted(
        path.relative_to(REPO).as_posix() for path in SRC.rglob("*.py")
        if path.name != "wiring.py" and builders & _calls(ast.parse(path.read_text(encoding="utf-8"))))
    assert outside == []


def test_nothing_else_copies_the_path_wiring():
    copies = sorted(
        path.relative_to(REPO).as_posix() for path in SRC.rglob("*.py")
        if path.name != "wiring.py" and 'storage_options["db_path"] =' in path.read_text(encoding="utf-8"))
    assert copies == []
