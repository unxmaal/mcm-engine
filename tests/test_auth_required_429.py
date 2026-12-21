"""#429: with bearer tokens required a request is served or told 401 with a reason; no store answers 500."""
from __future__ import annotations

import http.client
import os
import subprocess
import sys

import pytest
from starlette.testclient import TestClient

from mcm_engine.config import MCMConfig
from mcm_engine.server import MCMServer
from mcm_engine.transport import build_asgi_app

from .identity_support import Client, Served, cli, free_port, pinned, send

TEST_DSN = os.environ.get("MCM_TEST_POSTGRES_DSN")
needs_postgres = pytest.mark.skipif(not TEST_DSN, reason="MCM_TEST_POSTGRES_DSN not set")
INITIALIZE = {"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {
    "protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}}}
MCP = {"accept": "application/json, text/event-stream"}
NO_CERT = (401, {"error": "client_certificate_required"})
CALLS = [("GET", "/api", None, {}), ("GET", "/api/v1/capabilities", None, {}),
         ("POST", "/api/v1/call/search", {"query": "x"}, {}), ("POST", "/mcp", INITIALIZE, MCP),
         ("POST", "/v1/claims", {"claim": "x"}, {})]


def _pin(up) -> str:
    from mcm_engine import identity
    return identity.pin(up.identity)


def _plain(up) -> http.client.HTTPConnection:
    return http.client.HTTPConnection("127.0.0.1", up.port, timeout=20)


def _bearer(token: str) -> dict:
    return {"authorization": f"Bearer {token}"}


def _sqlite_app(tmp_path):
    server = MCMServer(MCMConfig(project_name="t", db_path=str(tmp_path / "t.db")), project_root=tmp_path)
    return server, build_asgi_app(server, transport="streamable-http")


def test_on_sqlite_every_request_is_told_401_with_a_reason_and_none_500(tmp_path, monkeypatch):
    monkeypatch.setenv("MCM_AUTH_REQUIRED", "true")
    _, app = _sqlite_app(tmp_path)
    with TestClient(app, raise_server_exceptions=False) as client:
        for method, path, body, extra in CALLS:
            for auth, reason in (({}, "bearer token required"), ({"authorization": "Basic abc"}, "bearer token required"),
                                 (_bearer("lst_anything"), "this store keeps no bearer tokens")):
                r = client.request(method, path, json=body, headers={**extra, **auth, "host": "127.0.0.1:8080"})
                assert r.status_code == 401, (method, path, auth, r.status_code, r.text)
                assert reason in r.json()["error"], (method, path, r.json())
        assert client.get("/healthz").status_code == 200


def test_a_token_store_that_cannot_be_read_is_503_and_a_token_it_knows_is_served(tmp_path, monkeypatch):
    from mcm_engine.backends import Capability

    monkeypatch.setenv("MCM_AUTH_REQUIRED", "true")
    server, app = _sqlite_app(tmp_path)
    store = server.ctx.storage
    monkeypatch.setattr(store, "capabilities", {*store.capabilities, Capability.BEARER_TOKENS}, raising=False)

    def known(plaintext):
        if plaintext == "boom":
            raise ConnectionError("the database went away")
        return "sieve" if plaintext == "good" else None

    monkeypatch.setattr(store, "token_principal", known, raising=False)
    with TestClient(app, raise_server_exceptions=False) as client:
        down = client.get("/api", headers={**_bearer("boom"), "host": "127.0.0.1:8080"})
        assert (down.status_code, down.json()) == (503, {"error": "the token store could not be read: ConnectionError"})
        client.headers["host"] = "127.0.0.1:8080"
        bad = client.get("/api", headers=_bearer("other"))
        assert (bad.status_code, bad.json()) == (401, {"error": "invalid or revoked token"})
        assert client.get("/api", headers=_bearer("good")).status_code == 200


def test_serve_on_sqlite_with_no_encrypted_port_refuses_to_start_and_says_why(tmp_path):
    (tmp_path / "mcm-engine.yaml").write_text("project_name: t\ndb_path: t.db\n", encoding="utf-8")
    env = {**os.environ, "MCM_AUTH_REQUIRED": "true", "MCM_IDENTITY_DIR": str(tmp_path / "identity")}
    ran = subprocess.run(
        [sys.executable, "-m", "mcm_engine.cli", "serve", "--config", str(tmp_path / "mcm-engine.yaml"),
         "--project-root", str(tmp_path), "--port", str(free_port()), "--tls-port", "0",
         "--transport", "streamable-http"],
        cwd=str(tmp_path), env=env, capture_output=True, text=True, timeout=60)
    assert ran.returncode == 1, ran.stderr
    assert "MCM_AUTH_REQUIRED" in ran.stderr and "keeps no bearer tokens" in ran.stderr and "--tls-port" in ran.stderr
    assert "Traceback" not in ran.stderr


def test_on_sqlite_with_the_encrypted_port_a_client_is_served_and_a_token_opens_neither_listener(tmp_path):
    with Served(tmp_path, env={"MCM_AUTH_REQUIRED": "true"}) as up:
        me = Client(up, "laptop")
        assert send(me.open(), "GET", "/api")[0] == 200
        assert send(me.open(), "GET", "/api", headers=_bearer("lst_anything"))[0] == 200
        for method, path, body, extra in CALLS:
            status, said = send(_plain(up), method, path, body, {**extra, **_bearer("lst_anything")})
            assert status == 401 and "this store keeps no bearer tokens" in said["error"], (path, status, said)
            assert send(pinned(up.tls_port, _pin(up)), method, path, body, {**extra, **_bearer("lst_anything")}) == NO_CERT
        assert send(_plain(up), "GET", "/healthz")[0] == 200


@needs_postgres
def test_on_postgres_a_good_token_is_served_a_bad_one_is_401_and_neither_listener_takes_the_others_proof(
        tmp_path, monkeypatch):
    for key, value in {"MCM_BACKENDS_STORAGE": "postgres", "MCM_POSTGRES_DSN": TEST_DSN,
                       "MCM_AUTH_REQUIRED": "true"}.items():
        monkeypatch.setenv(key, value)
    with Served(tmp_path) as up:
        minted = cli(tmp_path, "mint-token", "--principal", "t-429")
        assert minted.returncode == 0, minted.stderr
        good = minted.stdout.splitlines()[0].strip()
        for method, path, body, extra in CALLS[:4]:
            assert send(_plain(up), method, path, body, {**extra, **_bearer(good)})[0] == 200, path
            assert send(_plain(up), method, path, body, {**extra, **_bearer(good + "x")}) == (
                401, {"error": "invalid or revoked token"}), path
            assert send(_plain(up), method, path, body, extra) == (401, {"error": "bearer token required"}), path
            assert send(pinned(up.tls_port, _pin(up)), method, path, body, {**extra, **_bearer(good)}) == NO_CERT, path
        assert send(_plain(up), "POST", "/v1/claims", {"claim": "x"}, _bearer(good))[0] == 201
        me = Client(up, "laptop")
        assert send(me.open(), "GET", "/api")[0] == 200
        assert send(me.open(), "GET", "/api", headers=_bearer(good + "x"))[0] == 200
