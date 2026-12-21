"""#438 against a real server process: enrollment over the pinned link, then mutual TLS on every call."""
from __future__ import annotations

import http.client
import json
import sqlite3
import ssl
import subprocess
import sys
from datetime import datetime, timedelta, timezone

import pytest

from .identity_support import Client, Served, cli, csr_for, get, leaks, new_key, pinned, secrets_of, send

REFUSED = (ssl.SSLError, OSError, http.client.HTTPException)
INITIALIZE = {"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {
    "protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}}}
MCP_HEADERS = {"content-type": "application/json", "accept": "application/json, text/event-stream"}


def _pin(up) -> str:
    from mcm_engine import identity
    return identity.pin(up.identity)


def _not_served(open_conn) -> None:
    """The handshake fails, or the first read does; either way no reply came."""
    with pytest.raises(REFUSED):
        conn = open_conn()
        conn.request("GET", "/api")
        conn.getresponse().read()


def test_an_enrolled_client_is_served_and_nothing_else_is_on_the_tls_listener(tmp_path):
    with Served(tmp_path) as up:
        bare = pinned(up.tls_port, _pin(up))
        for path in ("/api", "/api/v1/capabilities", "/healthz", "/readyz", "/mcp", "/nope"):
            assert send(bare, "GET", path) == (401, {"error": "client_certificate_required"}), path
        assert send(bare, "POST", "/api/v1/call/search", {"query": "x"})[0] == 401
        assert send(bare, "POST", "/mcp", INITIALIZE, MCP_HEADERS)[0] == 401
        me = Client(up, "laptop")
        assert me.name == "laptop" and "mcm-pair-v1." in me.pairing
        conn = me.open()
        status, said = send(conn, "GET", "/api/v1/capabilities")
        assert status == 200 and any(c["name"] == "search" for c in said["capabilities"])
        assert send(conn, "POST", "/api/v1/call/search", {"query": "nothing stored"})[0] == 200
        assert send(conn, "GET", "/healthz") == (200, {"status": "ok"})
        log = up.stop()
    assert log.count('"GET /api/v1/capabilities HTTP/1.1" 200') == 1


def test_the_plain_listener_behaves_exactly_as_before(tmp_path):
    with Served(tmp_path) as up:
        Client(up, "someone")
        plain = http.client.HTTPConnection("127.0.0.1", up.port, timeout=20)
        assert send(plain, "GET", "/healthz") == (200, {"status": "ok"})
        assert send(plain, "GET", "/api") == (200, {"versions": ["v1"]})
        assert send(plain, "GET", "/api/v1/capabilities")[0] == 200
        assert send(plain, "POST", "/api/v1/call/search", {"query": "x"})[0] == 200
        assert send(plain, "POST", "/api/v1/enroll", {"token": "a.b", "csr": "x"}) == (404, {"error": "not_found"}), \
            "enrollment exists on the TLS listener only"
        assert send(plain, "GET", "/api/v1/enroll") == (404, {"error": "not_found"})
        status, said = send(plain, "POST", "/mcp", INITIALIZE, MCP_HEADERS)
        assert status == 200 and "serverInfo" in json.dumps(said)


def test_a_call_over_mutual_tls_is_recorded_as_the_enrolled_client(tmp_path):
    with Served(tmp_path) as up:
        me = Client(up, "laptop")
        status, said = send(me.open(), "POST", "/api/v1/call/add_rule", {
            "title": "Written over mutual TLS", "content": "The actor is the enrolled client.", "keywords": "tls"})
        assert status == 200, said
        up.stop()
    with sqlite3.connect(tmp_path / "t.db") as db:
        actors = {row[0] for row in db.execute("SELECT actor FROM rule_events")}
    assert actors == {f"client:{me.id}:laptop"}


def test_a_certificate_the_server_never_signed_is_not_served(tmp_path):
    from mcm_engine import identity

    with Served(tmp_path) as up:
        Client(up, "real")
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        identity.ensure(elsewhere)
        key, csr = new_key(tmp_path, "stranger")
        foreign = tmp_path / "foreign.crt"
        foreign.write_text(identity.sign_client(elsewhere, csr)[0], encoding="ascii")
        _not_served(lambda: pinned(up.tls_port, _pin(up), cert=(foreign, key)))

        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.x509.oid import NameOID

        own = serialization.load_pem_private_key(key.read_bytes(), None)
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "self")])
        now = datetime.now(timezone.utc)
        selfsigned = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(own.public_key())
                      .serial_number(x509.random_serial_number()).not_valid_before(now - timedelta(days=1))
                      .not_valid_after(now + timedelta(days=1)).sign(own, hashes.SHA256()))
        alone = tmp_path / "self.crt"
        alone.write_bytes(selfsigned.public_bytes(serialization.Encoding.PEM))
        _not_served(lambda: pinned(up.tls_port, _pin(up), cert=(alone, key)))
        log = up.stop()
    assert log.count('" 200') == 0 or "/api HTTP/1.1\" 200" not in log


def test_the_signer_alone_is_not_the_gate_and_an_expired_certificate_is_not_served(tmp_path):
    from mcm_engine import identity

    with Served(tmp_path) as up:
        me = Client(up, "real")
        key, csr = new_key(tmp_path, "minted")
        minted = tmp_path / "minted.crt"
        minted.write_text(identity.sign_client(up.identity, csr)[0], encoding="ascii")
        conn = pinned(up.tls_port, _pin(up), cert=(minted, key))
        assert send(conn, "GET", "/api") == (403, {"error": "unknown_client"})

        old = tmp_path / "old.crt"
        past = datetime.now(timezone.utc) - timedelta(days=identity.CLIENT_CERT_DAYS + 30)
        _, mine = new_key(tmp_path, "unused")
        from cryptography import x509
        from cryptography.hazmat.primitives import serialization

        request = (x509.CertificateSigningRequestBuilder()
                   .subject_name(x509.Name([])).sign(
                       serialization.load_pem_private_key(me.key.read_bytes(), None),
                       __import__("cryptography.hazmat.primitives.hashes", fromlist=["SHA256"]).SHA256()))
        old.write_text(identity.sign_client(
            up.identity, request.public_bytes(serialization.Encoding.PEM).decode("ascii"), now=past)[0], encoding="ascii")
        _not_served(lambda: pinned(up.tls_port, _pin(up), cert=(old, me.key)))
        assert send(me.open(), "GET", "/api")[0] == 200, "the same key with its current certificate is served"


def test_revoking_a_client_refuses_its_next_request_on_an_open_connection(tmp_path):
    with Served(tmp_path) as up:
        a, b = Client(up, "a"), Client(up, "b")
        held, other = a.open(), b.open()
        assert send(held, "GET", "/api")[0] == 200 and send(other, "GET", "/api")[0] == 200
        listed = cli(tmp_path, "clients", "list")
        assert listed.returncode == 0 and "a" in listed.stdout and "b" in listed.stdout
        ran = cli(tmp_path, "clients", "revoke", "a")
        assert ran.returncode == 0, ran.stderr
        assert send(held, "GET", "/api") == (403, {"error": "revoked"}), "same connection, next request, no restart"
        assert send(other, "GET", "/api")[0] == 200
        assert send(a.open(), "GET", "/api")[0] == 403
        assert "revoked" in cli(tmp_path, "clients", "list").stdout
        assert cli(tmp_path, "clients", "revoke", "a").returncode == 1, "already revoked is said, not repeated"
        assert cli(tmp_path, "clients", "revoke", "nobody").returncode == 1


def test_a_revoked_client_cannot_use_its_certificate_to_enroll_but_a_fresh_token_enrolls_a_new_key(tmp_path):
    from mcm_engine import clients

    with Served(tmp_path) as up:
        a = Client(up, "a")
        assert cli(tmp_path, "clients", "revoke", "a").returncode == 0
        held = a.open()
        ran = cli(tmp_path, "pair", "--name", "a2", "--url", f"https://127.0.0.1:{up.tls_port}")
        token = clients.parse_pairing(ran.stdout.strip()).token
        # A token that would enroll anyone: the only thing wrong is the key, which is the revoked one.
        assert send(held, "POST", "/api/v1/enroll", {"token": token, "csr": csr_for(a.key)}) == (409, {"error": "key_known"})
        assert send(held, "GET", "/api") == (403, {"error": "revoked"}), "presenting the certificate there changed nothing"
        listed = json.loads(cli(tmp_path, "clients", "list", "--json").stdout)
        assert [(r["name"], r["revoked_at"] is None) for r in listed] == [("a", False)], "no second client, a still revoked"
        _, csr = new_key(tmp_path, "second")
        status, said = send(held, "POST", "/api/v1/enroll", {"token": token, "csr": csr})
        assert status == 200 and said["client"]["name"] == "a2", "control: the same token was good, with another key"
        assert send(a.open(), "GET", "/api")[0] == 403, "the revoked key is still revoked"


def test_a_restart_and_a_remade_certificate_keep_every_client(tmp_path):
    from mcm_engine import identity

    with Served(tmp_path) as up:
        me = Client(up, "laptop")
        pin = _pin(up)
        signer = (up.identity / identity.SIGNER_KEY).read_bytes()
        first = me.open()
        serial = first.sock.getpeercert(binary_form=True)
        assert send(first, "GET", "/api")[0] == 200
    (tmp_path / "identity" / identity.CERT).unlink()
    (tmp_path / "identity" / identity.SIGNER_CERT).unlink()
    with Served(tmp_path) as again:
        assert _pin(again) == pin and (again.identity / identity.SIGNER_KEY).read_bytes() == signer
        conn = pinned(again.tls_port, pin, cert=(me.cert, me.key))
        assert conn.sock.getpeercert(binary_form=True) != serial, "the server certificate was remade"
        assert send(conn, "GET", "/api")[0] == 200
        assert [line for line in cli(tmp_path, "clients", "list").stdout.splitlines() if "laptop" in line]


def test_mcp_streams_through_the_listener_for_a_client_and_for_no_one_else(tmp_path):
    with Served(tmp_path) as up:
        me = Client(up, "agent")
        conn = me.open()
        conn.request("POST", "/mcp", body=json.dumps(INITIALIZE), headers=MCP_HEADERS)
        reply = conn.getresponse()
        body = reply.read().decode("utf-8")
        session = reply.getheader("mcp-session-id")
        assert reply.status == 200 and "serverInfo" in body and session
        headers = {**MCP_HEADERS, "mcp-session-id": session}
        conn.request("POST", "/mcp", body=json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
                     headers=headers)
        conn.getresponse().read()
        conn.request("POST", "/mcp", headers=headers, body=json.dumps({
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "search", "arguments": {"query": "nothing stored"}}}))
        reply = conn.getresponse()
        assert reply.status == 200 and '"id":1' in reply.read().decode("utf-8").replace(" ", "")
        stream = me.open()
        stream.request("GET", "/mcp", headers={"accept": "text/event-stream", "mcp-session-id": session})
        opened = stream.getresponse()
        assert opened.status == 200 and opened.getheader("content-type", "").startswith("text/event-stream")
        assert send(conn, "GET", "/api")[0] == 200, "a call is answered while the stream stays open"
        stream.close()
    with Served(tmp_path / "sse-store" if (tmp_path / "sse-store").mkdir() is None else tmp_path, transport="sse") as up:
        me = Client(up, "sse")
        conn = me.open()
        conn.request("GET", "/sse", headers={"accept": "text/event-stream"})
        reply = conn.getresponse()
        assert reply.status == 200 and b"endpoint" in reply.fp.readline() + reply.fp.readline()
        conn.close()
        assert send(pinned(up.tls_port, _pin(up)), "GET", "/sse")[0] == 401


def test_no_token_key_or_pairing_string_reaches_a_log_a_reply_or_an_error(tmp_path):
    from mcm_engine import clients, identity

    with Served(tmp_path) as up:
        me = Client(up, "laptop")
        tid, secret = me.token.split(".")
        said = [json.dumps(me.reply), me.said]
        bare = pinned(up.tls_port, _pin(up))
        key, csr = new_key(tmp_path, "late")
        for body in ({"token": me.token, "csr": csr}, {"token": me.token, "csr": "junk"}, {"token": me.token},
                     me.pairing, {"token": tid + ".wrong", "csr": csr}):
            said.append(json.dumps(send(bare, "POST", "/api/v1/enroll", body)))
        conn = me.open()
        for path in ("/api", "/api/v1/capabilities", "/api/v1/nope", "/readyz"):
            said.append(json.dumps(send(conn, "GET", path)))
        for args in (("clients", "list"), ("clients", "list", "--json"), ("clients", "revoke", "nobody")):
            ran = cli(tmp_path, *args)
            said.append(ran.stdout + ran.stderr)
        secrets = [secret, me.token, me.pairing, me.pairing.split(".", 1)[1],
                   *secrets_of(up.identity / identity.KEY), *secrets_of(up.identity / identity.SIGNER_KEY),
                   *secrets_of(me.key)]
        logged = up.stop()
    stored = "".join(f.read_bytes().decode("latin-1") for f in sorted(tmp_path.glob("t.db*")))
    assert leaks("\n".join(said) + logged + stored, secrets) == []
    assert leaks("x " + secret + " y", secrets) == [secret], "the scan sees a planted token"
    assert tid in stored, "control: the scan reads the store, where the token's public half is"
    assert clients.parse_pairing(me.pairing).token == me.token


def test_no_command_takes_a_token_or_a_pairing_string_as_an_argument(tmp_path):
    for args in (["pair", "--token", "x"], ["pair", "mcm-pair-v1.e30"], ["clients", "enroll", "x"],
                 ["clients", "list", "--token", "x"]):
        ran = subprocess.run([sys.executable, "-m", "mcm_engine.cli", *args], capture_output=True, text=True,
                             timeout=120, cwd=str(tmp_path))
        assert ran.returncode == 2 and "usage" in ran.stderr.lower(), args


@pytest.mark.gauntlet("each-half-verified-against-its-own-spec-the-seam-against-nothing", site="env:MCM_PUBLIC_URL")
def test_pair_prints_only_the_string_on_stdout_and_says_how_long_it_lasts(tmp_path):
    from mcm_engine import clients, identity

    with Served(tmp_path) as up:
        ran = cli(tmp_path, "pair", "--name", "laptop", "--ttl", "3", "--url", f"https://127.0.0.1:{up.tls_port}")
        assert ran.returncode == 0, ran.stderr
        lines = ran.stdout.splitlines()
        assert len(lines) == 1 and lines[0].startswith("mcm-pair-v1.")
        got = clients.parse_pairing(lines[0])
        assert got.pin == identity.pin(up.identity) and got.url == f"https://127.0.0.1:{up.tls_port}"
        assert "3 minutes" in ran.stderr and "once" in ran.stderr and lines[0] not in ran.stderr
        guessed = cli(tmp_path, "pair", env={"MCM_TLS_PORT": "9443"})
        assert clients.parse_pairing(guessed.stdout.strip()).url.endswith(":9443") and "--url" in guessed.stderr
        named = cli(tmp_path, "pair", env={"MCM_PUBLIC_URL": "https://kb.example:1"})
        assert clients.parse_pairing(named.stdout.strip()).url == "https://kb.example:1"
        assert cli(tmp_path, "pair", "--url", "http://kb.example").returncode == 2, "a plain address is not paired to"
    nokey = tmp_path / "nokey"
    nokey.mkdir()
    ran = cli(tmp_path, "pair", identity=nokey)
    assert ran.returncode == 1 and ran.stdout == "" and "first start" in ran.stderr


def test_clients_can_be_renamed_and_listed_as_json(tmp_path):
    with Served(tmp_path) as up:
        me = Client(up, "old")
        number = cli(tmp_path, "clients", "rename", "old", "7")
        assert number.returncode == 1 and "digits" in number.stderr, "a name that reads as an id is refused"
        named = cli(tmp_path, "pair", "--name", "42", "--url", f"https://127.0.0.1:{up.tls_port}")
        assert named.returncode == 2 and named.stdout == "" and "digits" in named.stderr
        assert cli(tmp_path, "clients", "rename", "old", "new").returncode == 0
        rows = json.loads(cli(tmp_path, "clients", "list", "--json").stdout)
        assert [(r["id"], r["name"], r["revoked_at"]) for r in rows] == [(me.id, "new", None)]
        assert rows[0]["spki"].startswith("sha256:") and rows[0]["last_seen_at"] is None
        assert send(me.open(), "GET", "/api")[0] == 200
        assert json.loads(cli(tmp_path, "clients", "list", "--json").stdout)[0]["last_seen_at"] is not None


def test_with_bearer_tokens_required_a_verified_client_needs_none_and_the_plain_side_still_does(tmp_path):
    with Served(tmp_path, env={"MCM_AUTH_REQUIRED": "true"}) as up:
        me = Client(up, "laptop")
        assert send(me.open(), "GET", "/api")[0] == 200
        assert send(pinned(up.tls_port, _pin(up)), "GET", "/api") == (401, {"error": "client_certificate_required"})
        plain = http.client.HTTPConnection("127.0.0.1", up.port, timeout=20)
        assert send(plain, "GET", "/api") == (401, {"error": "bearer token required"})
        assert send(plain, "GET", "/healthz")[0] == 200
