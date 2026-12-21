"""#475: the admin pages on the encrypted port, for a paired client that carries the admin mark; #482: the pages' own write defence."""
from __future__ import annotations

import http.client
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from .identity_support import Client, Served, cli, free_port, pinned, send
from .test_entries_only_193 import BACKENDS, _dsn, _pg_exec
from .test_mcp_adapter_439 import binary  # noqa: F401

REPO = Path(__file__).resolve().parents[1]
HOOK = REPO / "hook"
WRITE = {"x-mcm-admin": "1"}
needs_go = pytest.mark.skipif(shutil.which("go") is None, reason="no Go toolchain; the forwarder is not exercised")


@pytest.fixture
def store(tmp_path):
    """A scratch store per backend; the shared Postgres database is left empty, as it was found."""
    from mcm_engine.replay_queries import open_context

    used = []

    def make(backend: str):
        if backend == "sqlite":
            return open_context(str(tmp_path / "s.sqlite")).storage
        _dsn()
        pytest.importorskip("psycopg_pool")
        _pg_exec("DROP SCHEMA public CASCADE; CREATE SCHEMA public")
        used.append(backend)
        return open_context(_dsn()).storage

    yield make
    if used:
        _pg_exec("DROP SCHEMA public CASCADE; CREATE SCHEMA public")


def _enrolled(storage, name: str = "a", spki: str = "sha256:" + "1" * 64):
    storage.add_pairing("0" * 16, "h", name, 1, 10**10)
    return storage.enroll_client("0" * 16, "h", 2, name, spki)


def test_the_schema_number():
    from mcm_engine.schema import CORE_VERSION

    assert CORE_VERSION == 31


@pytest.mark.parametrize("backend", BACKENDS)
def test_a_client_has_no_admin_mark_until_it_is_set_and_it_can_be_cleared(backend, tmp_path, store):
    storage = store(backend)
    row = _enrolled(storage)
    assert row.admin is False and storage.get_client(row.spki).admin is False
    assert storage.set_client_admin(row.id, True) is True
    assert storage.get_client(row.spki).admin is True and [c.admin for c in storage.list_clients()] == [True]
    assert storage.set_client_admin(row.id, True) is False, "already set"
    assert storage.set_client_admin(row.id, False) is True
    assert storage.get_client(row.spki).admin is False
    assert storage.set_client_admin(row.id + 99, True) is False


@pytest.mark.parametrize("backend", BACKENDS)
def test_a_store_from_before_the_mark_gains_it_unset_and_keeps_its_clients(backend, tmp_path, store):
    from mcm_engine.replay_queries import open_context

    storage = store(backend)
    row = _enrolled(storage)
    if backend == "sqlite":
        del storage
        db = sqlite3.connect(tmp_path / "s.sqlite")
        db.execute("ALTER TABLE clients DROP COLUMN admin")
        db.execute("UPDATE _mcm_versions SET version = 30 WHERE component = 'core'")
        db.commit()
        db.close()
        again = open_context(str(tmp_path / "s.sqlite")).storage
    else:
        _pg_exec("ALTER TABLE clients DROP COLUMN admin; UPDATE _mcm_versions SET version = 30 WHERE component = 'core'")
        again = open_context(_dsn()).storage
    kept = again.get_client(row.spki)
    assert kept is not None and kept.id == row.id and kept.name == "a" and kept.admin is False


@pytest.mark.parametrize("backend", BACKENDS)
def test_a_copied_client_keeps_its_mark(backend, tmp_path, store):
    from dataclasses import replace

    storage = store(backend)
    row = _enrolled(storage)
    storage.copy_client(replace(row, id=row.id + 1, spki="sha256:" + "2" * 64, admin=True))
    assert [c.admin for c in storage.list_clients()] == [False, True]


def test_the_command_sets_and_clears_the_mark_and_the_list_shows_it(tmp_path):
    with Served(tmp_path) as up:
        client = Client(up, "laptop")
        listed = cli(tmp_path, "clients", "list")
        assert "ADMIN" in listed.stdout.splitlines()[0]
        assert json.loads(cli(tmp_path, "clients", "list", "--json").stdout)[0]["admin"] is False
        ran = cli(tmp_path, "clients", "admin", "laptop")
        assert ran.returncode == 0 and "mcm-hook admin" in ran.stdout, ran.stderr
        assert json.loads(cli(tmp_path, "clients", "list", "--json").stdout)[0]["admin"] is True
        row = [line for line in cli(tmp_path, "clients", "list").stdout.splitlines() if "laptop" in line][0]
        assert " yes " in row
        assert cli(tmp_path, "clients", "admin", "laptop").returncode == 0, "setting it twice is not a failure"
        ran = cli(tmp_path, "clients", "admin", str(client.id), "--id", "--off")
        assert ran.returncode == 0, ran.stderr
        assert json.loads(cli(tmp_path, "clients", "list", "--json").stdout)[0]["admin"] is False
        assert cli(tmp_path, "clients", "admin", "nobody").returncode == 1
        cli(tmp_path, "clients", "revoke", "laptop")
        ran = cli(tmp_path, "clients", "admin", "laptop")
        assert ran.returncode == 1 and "revoked" in ran.stderr


def _add_rule(conn, title: str = "numbat rule") -> None:
    status, said = send(conn, "POST", "/api/v1/call/add_rule", {"title": title, "keywords": "numbat", "content": "body"})
    assert status == 200, said


def _page(conn, path: str) -> tuple[int, dict, str]:
    conn.request("GET", path)
    reply = conn.getresponse()
    return reply.status, {k.lower(): v for k, v in reply.getheaders()}, reply.read().decode("utf-8", "replace")


@pytest.fixture
def paired(tmp_path):
    with Served(tmp_path, env={"MCM_REVOKE_CHECK": "1"}) as up:
        client = Client(up, "laptop")
        conn = client.open()
        _add_rule(conn)
        yield up, client, conn
        conn.close()


def test_a_paired_client_without_the_mark_is_refused_the_admin_pages_and_told_the_fix(paired):
    up, client, conn = paired
    for method, path in (("GET", "/admin/"), ("GET", "/admin/api/rules"), ("GET", "/admin/graph"), ("GET", "/admin"),
                         ("POST", "/admin/api/rules/1/metadata"), ("GET", "/admin/nothing")):
        status, said = send(conn, method, path, {"importance": 2} if method == "POST" else None, WRITE)
        assert status == 403 and said["error"] == "admin_not_allowed", (path, status, said)
        assert "mcm-engine clients admin laptop" in said["fix"]
    assert send(conn, "GET", "/api/v1/capabilities")[0] == 200, "the mark is about the admin pages only"


def test_a_marked_client_reads_the_pages_and_changes_a_rule_and_the_log_names_it(paired, tmp_path):
    from mcm_engine.replay_queries import open_context

    up, client, conn = paired
    assert cli(tmp_path, "clients", "admin", "laptop").returncode == 0
    status, headers, text = _page(conn, "/admin/")
    assert status == 200 and headers["content-type"].startswith("text/html") and "<html" in text.lower()
    assert headers["x-frame-options"] == "DENY" and headers["cache-control"] == "no-store"
    assert "access-control-allow-origin" not in headers
    status, headers, text = _page(conn, "/admin/graph")
    assert status == 200 and "<html" in text.lower()
    status, listed = send(conn, "GET", "/admin/api/rules")
    assert status == 200 and [r["title"] for r in listed["rules"]] == ["numbat rule"]
    rule = listed["rules"][0]["id"]
    assert send(conn, "GET", "/admin/api/graph")[0] == 200
    status, said = send(conn, "POST", f"/admin/api/rules/{rule}/metadata", {"importance": 2, "actor": "someone-else"}, WRITE)
    assert status == 200, said
    storage = open_context(str(tmp_path / "t.db"), ensure=False).storage
    assert storage.find_rule_by_title("numbat rule").importance == 2
    actors = {e.actor for e in storage.list_rule_events(rule)}
    assert f"client:{client.id}:laptop" in actors and "someone-else" not in actors and "admin-ui" not in actors


def test_a_write_needs_the_pages_own_header_and_a_json_body(paired, tmp_path):
    up, client, conn = paired
    cli(tmp_path, "clients", "admin", "laptop")
    rule = send(conn, "GET", "/admin/api/rules")[1]["rules"][0]["id"]
    path = f"/admin/api/rules/{rule}/metadata"
    assert send(conn, "POST", path, {"importance": 2})[0] == 403, "no header"
    assert send(conn, "POST", path, {"importance": 2}, {**WRITE, "content-type": "text/plain"})[0] == 403
    assert send(conn, "POST", path, {"importance": 2}, {**WRITE, "origin": "https://elsewhere.example"})[0] == 403
    assert send(conn, "POST", path, "x" * 70000, WRITE)[0] == 413
    conn.close()
    conn = client.open()
    assert send(conn, "PUT", path, {"importance": 2}, WRITE)[0] == 405
    assert send(conn, "GET", "/admin/api/rules")[1]["rules"][0]["importance"] != 2
    conn.close()


def test_the_admin_pages_are_not_on_the_plain_port_and_not_for_a_stranger(paired, tmp_path):
    up, client, conn = paired
    cli(tmp_path, "clients", "admin", "laptop")
    plain = http.client.HTTPConnection("127.0.0.1", up.port, timeout=20)
    for path in ("/admin/", "/admin/api/rules"):
        status, headers, text = _page(plain, path)
        assert status in (401, 404) and "numbat" not in text and "<html" not in text.lower(), (path, status)
    plain.close()
    from mcm_engine import identity

    bare = pinned(up.tls_port, identity.pin(up.identity))
    status, said = send(bare, "GET", "/admin/api/rules")
    assert status == 401 and said["error"] == "client_certificate_required"
    bare.close()


def test_a_path_under_admin_never_reaches_the_rest_of_the_server(paired, tmp_path):
    up, client, conn = paired
    cli(tmp_path, "clients", "admin", "laptop")
    for path in ("/admin/../api/v1/capabilities", "/admin/%2e%2e/api/v1/capabilities", "/admin/api/v1/capabilities",
                 "/admin//api/rules", "/admin/mcp", "/administrator"):
        status, said = send(conn, "GET", path)
        assert status == 404 and "capabilities" not in said, (path, status, said)


def test_clearing_the_mark_or_revoking_the_client_ends_its_access_within_the_check(paired, tmp_path):
    up, client, conn = paired
    cli(tmp_path, "clients", "admin", "laptop")
    assert send(conn, "GET", "/admin/api/rules")[0] == 200
    cli(tmp_path, "clients", "admin", "laptop", "--off")
    began = time.monotonic()
    status, said = send(conn, "GET", "/admin/api/rules")
    assert status == 403 and said["error"] == "admin_not_allowed" and time.monotonic() - began < 1.0
    cli(tmp_path, "clients", "admin", "laptop")
    assert send(conn, "GET", "/admin/api/rules")[0] == 200
    cli(tmp_path, "clients", "revoke", "laptop")
    status, said = send(conn, "GET", "/admin/api/rules")
    assert status == 403 and said["error"] == "revoked"


# --- #482: the admin UI on its own port


class Direct:
    """The admin handler over a scratch store, in this process."""

    def __init__(self, tmp_path, **how):
        from mcm_engine.admin.app import make_server
        from mcm_engine.backends import RuleRow
        from mcm_engine.replay_queries import open_context

        self.storage = open_context(str(tmp_path / "d.sqlite")).storage
        self.rule = self.storage.insert_rule(RuleRow(id=0, title="numbat rule", keywords="k", content="body"))
        self.httpd = make_server(self.storage, host="127.0.0.1", port=0, **how)
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def ask(self, method: str, path: str, body=None, headers: dict | None = None) -> tuple[int, dict]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=20)
        try:
            conn.putrequest(method, path, skip_host=True)
            sent = {"host": f"127.0.0.1:{self.port}", **(headers or {})}
            raw = json.dumps(body).encode() if body is not None else b""
            if body is not None:
                sent.setdefault("content-type", "application/json")
                sent["content-length"] = str(len(raw))
            for k, v in sent.items():
                conn.putheader(k, v)
            conn.endheaders(raw)
            reply = conn.getresponse()
            text = reply.read().decode("utf-8", "replace")
            try:
                return reply.status, json.loads(text)
            except ValueError:
                return reply.status, {"_text": text}
        finally:
            conn.close()

    def importance(self) -> int:
        return self.storage.find_rule_by_title("numbat rule").importance

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture
def direct(tmp_path):
    d = Direct(tmp_path)
    yield d
    d.close()


def test_the_page_changes_a_rule_with_its_own_header(direct):
    here = f"http://127.0.0.1:{direct.port}"
    status, said = direct.ask("POST", f"/api/rules/{direct.rule}/metadata", {"importance": 2}, {**WRITE, "origin": here})
    assert status == 200 and direct.importance() == 2, said


@pytest.mark.parametrize("headers", [
    {},
    {"x-mcm-admin": "1", "content-type": "text/plain"},
    {"content-type": "application/json"},
    {"x-mcm-admin": "1", "origin": "https://elsewhere.example"},
    {"x-mcm-admin": "1", "origin": "http://127.0.0.1:1"},
    {"x-mcm-admin": "1", "origin": "null"},
])
def test_a_write_another_page_could_send_is_refused_and_changes_nothing(direct, headers):
    before = direct.importance()
    status, said = direct.ask("POST", f"/api/rules/{direct.rule}/metadata", {"importance": 2}, headers)
    assert status == 403 and direct.importance() == before, said


@pytest.mark.parametrize("host", ["kb.elsewhere.example:8090", "elsewhere.example", "10.1.2.3:8090", ""])
def test_on_this_machine_a_request_named_for_another_host_is_refused(direct, host):
    for path in ("/api/rules", "/", "/api/graph"):
        status, said = direct.ask("GET", path, headers={"host": host})
        assert status == 421 and "numbat" not in json.dumps(said), (path, status)
    status, said = direct.ask("POST", f"/api/rules/{direct.rule}/metadata", {"importance": 2}, {**WRITE, "host": host})
    assert status == 421 and direct.importance() != 2


@pytest.mark.parametrize("host", ["127.0.0.1:18090", "localhost:9", "[::1]:8090", "127.0.0.1"])
def test_on_this_machine_any_port_of_a_local_name_is_served(direct, host):
    assert direct.ask("GET", "/api/rules", headers={"host": host})[0] == 200
    assert direct.ask("GET", "/healthz", headers={"host": "anything.example"})[0] == 200, "a probe is not a page"


def test_beyond_this_machine_a_write_still_needs_the_header(tmp_path, monkeypatch):
    monkeypatch.setenv("MCM_ALLOWED_HOSTS", "kb.elsewhere.example")
    d = Direct(tmp_path, local=False)
    try:
        here = f"kb.elsewhere.example:{d.port}"
        assert d.ask("GET", "/api/rules", headers={"host": here})[0] == 200
        assert d.ask("POST", f"/api/rules/{d.rule}/metadata", {"importance": 2}, {"host": here})[0] == 403
    finally:
        d.close()


def test_the_pages_send_the_header_and_ask_for_paths_the_forwarder_knows():
    static = REPO / "src" / "mcm_engine" / "admin" / "static"
    index = (static / "index.html").read_text(encoding="utf-8")
    assert '"X-Mcm-Admin": "1"' in index
    for name in ("index.html", "graph.html"):
        text = (static / name).read_text(encoding="utf-8")
        assert "http://" not in text.replace("http://www.w3.org", "") and "https://" not in text, "no other site is loaded"


# --- what names the fix


def test_the_refusal_and_the_status_name_the_forwarder():
    from mcm_engine import oldpath, status

    assert "mcm-hook admin" in oldpath.admin_refusal("0.0.0.0", on=True)
    assert "mcm-engine clients admin" in oldpath.admin_refusal("0.0.0.0", on=True)
    assert "mcm-hook admin" in oldpath.admin_warning("0.0.0.0")
    said = {"paired_only": True, "paired_only_from": "6.0.0", "clients": {"paired": 1, "admin": 0}}
    assert "mcm-hook admin" in status.admin_line(said) and "mcm-engine clients admin" in status.admin_line(said)
    said["clients"]["admin"] = 2
    assert "2" in status.admin_line(said) and "mcm-hook admin" in status.admin_line(said)


def test_status_counts_the_marked_clients(tmp_path):
    with Served(tmp_path) as up:
        Client(up, "laptop")
        Client(up, "agent")
        cli(tmp_path, "clients", "admin", "laptop")
        ran = cli(tmp_path, "status", "--json", "--port", str(up.port), "--tls-port", str(up.tls_port), "--admin-port", "0",
                  env={"MCM_PAIRED_ONLY": "true"})
        said = json.loads(ran.stdout)
        assert said["clients"]["admin"] == 1
        text = cli(tmp_path, "status", "--port", str(up.port), "--tls-port", str(up.tls_port), "--admin-port", "0",
                   env={"MCM_PAIRED_ONLY": "true"}).stdout
        assert "mcm-hook admin" in text


def test_the_readme_has_the_section():
    readme = " ".join((REPO / "README.md").read_text(encoding="utf-8").split())
    for token in ("mcm-hook admin", "mcm-engine clients admin", "--port"):
        assert token in readme


# --- the forwarder against the real server


@needs_go
def test_the_forwarder_serves_the_real_admin_pages_to_a_marked_client_only(tmp_path):
    from mcm_engine.replay_queries import open_context

    def argv(*words: str) -> str:
        return json.dumps([sys.executable, "-m", "mcm_engine.cli", "clients", *words, "--config",
                           str(tmp_path / "mcm-engine.yaml"), "--project-root", str(tmp_path)])

    with Served(tmp_path, env={"MCM_REVOKE_CHECK": "1"}) as up:
        seed = Client(up, "seed")
        conn = seed.open()
        _add_rule(conn)
        conn.close()
        made = cli(tmp_path, "pair", "--name", "go-admin", "--url", f"https://127.0.0.1:{up.tls_port}")
        assert made.returncode == 0, made.stderr
        ran = subprocess.run(
            ["go", "test", "-timeout", "240s", "-count=1", "-v", "-run", "TestAdminRealServer", "./..."], cwd=str(HOOK),
            env={**os.environ, "ADMIN_SEAM_PAIRING": made.stdout.strip(), "ADMIN_SEAM_MARK": argv("admin", "go-admin"),
                 "ADMIN_SEAM_UNMARK": argv("admin", "go-admin", "--off"), "ADMIN_SEAM_REVOKE": argv("revoke", "go-admin"),
                 "MCM_IDENTITY_DIR": str(up.identity)},
            capture_output=True, text=True, timeout=600)
        log = up.stop()
    out = ran.stdout + ran.stderr
    assert ran.returncode == 0 and "--- PASS: TestAdminRealServer" in out, out
    storage = open_context(str(tmp_path / "t.db"), ensure=False).storage
    rule = storage.find_rule_by_title("numbat rule")
    assert rule.importance == 2
    actors = [e.actor for e in storage.list_rule_events(rule.id)]
    assert sum("go-admin" in (a or "") for a in actors) == 1, actors
    assert '"GET /admin/api/rules' in log and '"POST /admin/api/rules/' in log
    asked = [line for line in log.splitlines() if "HTTP/1.1\"" in line]
    assert not [line for line in asked if "/mcp" in line], "the forwarder asked for nothing but the admin pages"
    assert made.stdout.strip() not in out


@needs_go
def test_the_forwarder_test_says_so_when_no_server_was_given():
    ran = subprocess.run(["go", "test", "-timeout", "240s", "-count=1", "-v", "-run", "TestAdminRealServer", "./..."],
                         cwd=str(HOOK), env={**os.environ, "ADMIN_SEAM_PAIRING": ""}, capture_output=True, text=True,
                         timeout=600)
    assert ran.returncode == 0 and "--- SKIP: TestAdminRealServer" in ran.stdout, ran.stdout + ran.stderr


# --- the command as a process


@needs_go
def test_the_command_stops_when_told_and_leaves_its_address_closed(tmp_path, binary):
    import signal
    import socket

    from .test_client_pairing_445 import _pair, _scratch_env

    exe, home = binary, tmp_path / "home"
    (tmp_path / "srv").mkdir()
    with Served(tmp_path / "srv") as up:
        assert _pair(exe, up, home, "desk").returncode == 0
        refused = subprocess.run([str(exe), "admin"], capture_output=True, text=True, cwd=str(home),
                                 env=_scratch_env(home), timeout=60)
        assert refused.returncode == 3 and "mcm-engine clients admin desk" in refused.stderr and refused.stdout == ""
        assert cli(tmp_path / "srv", "clients", "admin", "desk").returncode == 0
        wide = subprocess.run([str(exe), "admin", "--bind", "0.0.0.0"], capture_output=True, text=True, cwd=str(home),
                              env=_scratch_env(home), timeout=60)
        assert wide.returncode == 2 and "loopback" in wide.stderr and wide.stdout == ""
        port = free_port()
        proc = subprocess.Popen([str(exe), "admin", "--port", str(port)], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True, cwd=str(home), env=_scratch_env(home))
        try:
            assert proc.stdout.readline().strip() == f"http://127.0.0.1:{port}/"
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=20)
            status, headers, text = _page(conn, "/")
            assert status == 200 and "<html" in text.lower()
            for name in ("set-cookie", "authorization", "access-control-allow-origin"):
                assert name not in headers
            conn.close()
            held = socket.create_connection(("127.0.0.1", port), timeout=5)
            if os.name == "nt":
                proc.terminate()
            else:
                proc.send_signal(signal.SIGINT)
            code = proc.wait(timeout=15)
            held.close()
            assert os.name == "nt" or code == 0, proc.stderr.read()
            with pytest.raises(OSError):
                socket.create_connection(("127.0.0.1", port), timeout=2).close()
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=20)
