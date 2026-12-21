"""The server's own key, its self-renewing certificate and the TLS listener (#433, step 3 of #422)."""
from __future__ import annotations

import asyncio
import http.client
import json
import os
import re
import socket
import ssl
import subprocess
import sys
import threading
import time
import tomllib
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from .identity_support import REPO, Client, RefusedPin, Served, digest, free_port, get, leaks, pinned, secrets_of, serial

T0 = datetime(2027, 1, 1, tzinfo=timezone.utc)
PIN = re.compile(r"sha256:[0-9a-f]{64}")


def _identity():
    from mcm_engine import identity

    return identity


def test_tests_never_reach_a_real_identity_directory(tmp_path_factory):
    identity = _identity()
    base = Path(tmp_path_factory.getbasetemp()).resolve()
    assert base in identity.directory().resolve().parents
    assert identity.directory({}) == Path.home() / ".mcm-engine" / "identity"
    assert identity.directory({"MCM_IDENTITY_DIR": "/srv/x"}) == Path("/srv/x")


def test_the_first_start_makes_a_key_and_the_second_uses_it(tmp_path):
    identity = _identity()
    first = identity.ensure(tmp_path / "id", now=T0)
    kept = digest(first.key)
    second = identity.ensure(tmp_path / "id", now=T0 + timedelta(days=1))
    assert (first.made_key, second.made_key) == (True, False)
    assert digest(second.key) == kept
    assert first.pin == second.pin and PIN.fullmatch(first.pin)
    assert identity.pin(tmp_path / "id") == first.pin


def test_a_certificate_remade_from_the_same_key_keeps_the_pin(tmp_path):
    from cryptography import x509

    identity = _identity()
    first = identity.ensure(tmp_path / "id", now=T0)
    before = x509.load_pem_x509_certificate(first.cert.read_bytes())
    early = identity.ensure(tmp_path / "id", now=T0 + timedelta(days=identity.CERT_DAYS - identity.RENEW_DAYS - 1))
    assert early.made_cert is False, "not yet inside the renewal margin"
    late = identity.ensure(tmp_path / "id", now=T0 + timedelta(days=identity.CERT_DAYS - identity.RENEW_DAYS + 1))
    after = x509.load_pem_x509_certificate(late.cert.read_bytes())
    assert late.made_cert is True and late.made_key is False
    assert after.serial_number != before.serial_number
    assert identity.pin_of(after.public_key()) == identity.pin_of(before.public_key()) == first.pin
    assert after.not_valid_after_utc > before.not_valid_after_utc


def test_a_missing_certificate_is_remade_and_a_missing_key_is_not_excused_by_one(tmp_path):
    identity = _identity()
    first = identity.ensure(tmp_path / "id", now=T0)
    first.cert.unlink()
    again = identity.ensure(tmp_path / "id", now=T0)
    assert again.made_cert and not again.made_key and again.pin == first.pin


@pytest.mark.parametrize("damage", [b"", b"not a key\n", b"-----BEGIN PRIVATE KEY-----\nAAAA\n-----END PRIVATE KEY-----\n"])
def test_a_damaged_key_stops_the_start_and_is_not_written_over(tmp_path, damage):
    identity = _identity()
    first = identity.ensure(tmp_path / "id", now=T0)
    first.key.write_bytes(damage)
    with pytest.raises(identity.IdentityError) as err:
        identity.ensure(tmp_path / "id", now=T0)
    assert str(first.key) in str(err.value)
    assert first.key.read_bytes() == damage
    assert sorted(p.name for p in (tmp_path / "id").iterdir()) == sorted([first.key.name, first.cert.name])
    with pytest.raises(identity.IdentityError):
        identity.pin(tmp_path / "id")


def test_a_key_of_another_kind_is_refused_by_name(tmp_path):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ed25519

    identity = _identity()
    first = identity.ensure(tmp_path / "id", now=T0)
    other = ed25519.Ed25519PrivateKey.generate().private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    first.key.write_bytes(other)
    with pytest.raises(identity.IdentityError) as err:
        identity.ensure(tmp_path / "id", now=T0)
    assert str(first.key) in str(err.value)
    assert first.key.read_bytes() == other


def test_the_pin_command_reads_and_never_makes_a_key(tmp_path):
    identity = _identity()
    with pytest.raises(identity.IdentityError) as err:
        identity.pin(tmp_path / "id")
    assert "first start" in str(err.value)
    assert not (tmp_path / "id").exists()


def test_replacing_the_key_is_one_deliberate_command(tmp_path):
    identity = _identity()
    first = identity.ensure(tmp_path / "id", now=T0)
    env = {**os.environ, "MCM_IDENTITY_DIR": str(tmp_path / "id")}
    cli = [sys.executable, "-m", "mcm_engine.cli", "identity"]
    shown = subprocess.run([*cli, "pin"], env=env, capture_output=True, text=True)
    assert (shown.returncode, shown.stdout.strip()) == (0, first.pin)
    asked = subprocess.run([*cli, "replace"], env=env, capture_output=True, text=True)
    assert asked.returncode == 2 and "--yes" in asked.stderr and identity.pin(tmp_path / "id") == first.pin
    done = subprocess.run([*cli, "replace", "--yes"], env=env, capture_output=True, text=True)
    new = identity.pin(tmp_path / "id")
    assert done.returncode == 0 and new != first.pin and new in done.stdout
    assert "every client" in done.stdout.lower() and "restart" in done.stdout
    none = subprocess.run([*cli, "pin"], env={**env, "MCM_IDENTITY_DIR": str(tmp_path / "none")},
                          capture_output=True, text=True)
    assert none.returncode == 1 and none.stdout == "" and "first start" in none.stderr


def test_where_a_key_will_not_survive_is_said(tmp_path):
    identity = _identity()
    assert identity.survives(tmp_path, container=False, mount=False) == ""
    assert identity.survives(tmp_path, container=True, mount=True) == ""
    lost = identity.survives(tmp_path, container=True, mount=False)
    assert str(tmp_path) in lost and "MCM_IDENTITY_DIR" in lost and "volume" in lost


def test_plain_http_beyond_this_machine_is_warned_about_with_the_release(tmp_path):
    from mcm_engine import transport

    identity = _identity()
    for local in ("127.0.0.1", "localhost", "::1"):
        assert transport.plain_warning(local) == ""
    for wide in ("0.0.0.0", "::", "192.168.1.5"):
        assert identity.PLAIN_OFF_RELEASE in transport.plain_warning(wide)


class _Live:
    """The TLS listener as serve builds it, over an app that counts what it was asked."""

    def __init__(self, tmp: Path, now: datetime = T0):
        import uvicorn

        from mcm_engine import identity, transport

        self.asked: list[str] = []

        async def app(scope, receive, send):
            if scope["type"] != "http":
                return
            self.asked.append(scope["path"])
            await send({"type": "http.response.start", "status": 200, "headers": [(b"content-length", b"2")]})
            await send({"type": "http.response.body", "body": b"ok"})

        self.ident = identity.ensure(tmp / "id", now=now)
        self.port = free_port()
        self.config = transport.tls_config(app, host="127.0.0.1", port=self.port, ident=self.ident)
        self.server = uvicorn.Server(self.config)
        self.thread = threading.Thread(target=lambda: asyncio.run(self.server.serve()), daemon=True)

    def __enter__(self) -> "_Live":
        self.thread.start()
        deadline = time.monotonic() + 30
        while not self.server.started:
            assert time.monotonic() < deadline and self.thread.is_alive()
            time.sleep(0.02)
        return self

    def __exit__(self, *exc) -> None:
        self.server.should_exit = True
        self.thread.join(timeout=30)


def test_a_pinning_client_connects_and_one_with_another_pin_sends_nothing(tmp_path):
    identity = _identity()
    other = identity.ensure(tmp_path / "other", now=T0).pin
    with _Live(tmp_path) as live:
        conn = pinned(live.port, live.ident.pin)
        assert get(conn, "/right") == (200, b"ok")
        conn.close()
        with pytest.raises(RefusedPin):
            pinned(live.port, other)
        time.sleep(0.2)
        assert live.asked == ["/right"]


def test_a_renewed_certificate_is_served_without_a_restart_and_an_open_connection_lives(tmp_path):
    from mcm_engine import identity

    with _Live(tmp_path) as live:
        held = pinned(live.port, live.ident.pin)
        assert get(held, "/held-1")[0] == 200
        old = serial(held)
        assert identity.renew(live.ident, live.config.ssl, now=T0 + timedelta(days=1)) is False
        assert identity.renew(live.ident, live.config.ssl, now=T0 + timedelta(days=identity.CERT_DAYS)) is True
        fresh = pinned(live.port, live.ident.pin)
        assert serial(fresh) != old, "a new connection is given the remade certificate"
        assert get(fresh, "/fresh")[0] == 200
        assert get(held, "/held-2")[0] == 200, "the connection opened before the renewal still answers"
        assert serial(held) == old
        held.close(), fresh.close()


def test_the_listener_refuses_tls_1_2_and_plain_http(tmp_path):
    with _Live(tmp_path) as live:
        assert live.config.ssl.minimum_version == ssl.TLSVersion.TLSv1_3, "by setting, not by a cipher default"
        with pytest.raises((ssl.SSLError, ConnectionError, OSError)):
            pinned(live.port, live.ident.pin, maximum=ssl.TLSVersion.TLSv1_2)
        plain = http.client.HTTPConnection("127.0.0.1", live.port, timeout=10)
        with pytest.raises((http.client.HTTPException, ConnectionError, OSError)):
            plain.request("GET", "/plain")
            plain.getresponse()
        assert get(pinned(live.port, live.ident.pin), "/tls13") == (200, b"ok")
        time.sleep(0.2)
        assert live.asked == ["/tls13"]


def test_the_certificate_names_what_the_server_is_reached_by(tmp_path):
    from cryptography import x509

    identity = _identity()
    ident = identity.ensure(tmp_path / "id", now=T0, names=["kb.example", "192.0.2.7", "kb.example:8443", "*"])
    san = x509.load_pem_x509_certificate(ident.cert.read_bytes()).extensions.get_extension_for_class(
        x509.SubjectAlternativeName).value
    assert {"localhost", "kb.example"} <= set(san.get_values_for_type(x509.DNSName))
    assert {"127.0.0.1", "192.0.2.7"} <= {str(ip) for ip in san.get_values_for_type(x509.IPAddress)}
    same = identity.ensure(tmp_path / "id", now=T0, names=["192.0.2.7", "kb.example"])
    assert same.made_cert is False
    more = identity.ensure(tmp_path / "id", now=T0, names=["kb.example", "new.example"])
    assert more.made_cert is True and more.pin == ident.pin


def test_the_real_server_keeps_its_identity_and_serves_both_listeners(tmp_path):
    from mcm_engine import identity

    with Served(tmp_path) as up:
        pin = identity.pin(up.identity)
        assert f"key pin {pin}" in up.text()
        assert get(pinned(up.tls_port, pin), "/healthz")[0] == 401, "#438: the TLS listener serves paired clients"
        me = Client(up, "kept")
        tls = me.open()
        assert get(tls, "/healthz")[0] == 200
        status, body = get(tls, "/api")
        assert status == 200 and b"v1" in body
        plain = http.client.HTTPConnection("127.0.0.1", up.port, timeout=20)
        plain.request("GET", "/api")
        assert plain.getresponse().status == 200, "loopback plain HTTP still serves"
        first = up.stop()
    assert "will not survive" not in first and identity.PLAIN_OFF_RELEASE not in first
    with Served(tmp_path) as again:
        assert identity.pin(again.identity) == pin
        assert get(pinned(again.tls_port, pin, cert=(me.cert, me.key)), "/healthz")[0] == 200


INITIALIZE = {"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {
    "protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}}}


def test_mcp_is_served_over_tls_by_both_transports(tmp_path):
    from mcm_engine import identity

    (tmp_path / "a").mkdir(), (tmp_path / "b").mkdir()
    with Served(tmp_path / "a") as up:
        conn = Client(up).open()
        conn.request("POST", "/mcp", body=json.dumps(INITIALIZE), headers={
            "content-type": "application/json", "accept": "application/json, text/event-stream"})
        reply = conn.getresponse()
        body = reply.read().decode("utf-8")
        assert reply.status == 200 and "serverInfo" in body, body[:200]
    with Served(tmp_path / "b", transport="sse") as up:
        conn = Client(up).open()
        conn.request("GET", "/sse", headers={"accept": "text/event-stream"})
        reply = conn.getresponse()
        assert reply.status == 200 and reply.getheader("content-type", "").startswith("text/event-stream")
        assert b"endpoint" in reply.fp.readline() + reply.fp.readline()
        conn.close()


@pytest.mark.skipif(sys.platform == "win32", reason="no SIGTERM on Windows; what a stop leaves there is not checked")
def test_a_stop_signal_ends_both_listeners_cleanly(tmp_path):
    from mcm_engine import identity

    with Served(tmp_path) as up:
        assert get(pinned(up.tls_port, identity.pin(up.identity)), "/healthz")[0] == 401
        up.proc.terminate()
        assert up.proc.wait(timeout=30) == 0
        said = up.text()
    assert said.count("Finished server process") == 2 and "Application shutdown complete" in said
    for port in (up.port, up.tls_port):
        with pytest.raises(OSError):
            socket.create_connection(("127.0.0.1", port), timeout=1)


def test_no_key_material_reaches_a_log_line_or_a_reply(tmp_path):
    with Served(tmp_path) as up:
        from mcm_engine import identity

        secrets = secrets_of(up.identity / identity.KEY)
        conn = Client(up).open()
        said = [get(conn, path)[1].decode("utf-8", "replace")
                for path in ("/api", "/api/v1/capabilities", "/api/v9/x", "/healthz", "/readyz", "/api/v1/nope")]
        conn.close()
        logged = up.stop()
    assert leaks("\n".join(said) + logged, secrets) == []
    assert leaks("x " + secrets[0] + " y", secrets) == [secrets[0]], "the scan sees a planted line"
    assert leaks("a\n".join([secrets[1][:10], secrets[1][10:]]), secrets) == [], "control: a split by other text is not a hit"
    assert len(secrets[0]) >= 32


def test_a_damaged_key_stops_the_real_server_and_names_the_file(tmp_path):
    identity = _identity()
    ident = identity.ensure(tmp_path / "identity", now=datetime.now(timezone.utc))
    ident.key.write_bytes(b"not a key\n")
    up = Served(tmp_path)
    assert up.proc.wait(timeout=60) != 0
    said = up.stop()
    assert str(ident.key) in said and ident.key.read_bytes() == b"not a key\n"
    with pytest.raises(OSError):
        socket.create_connection(("127.0.0.1", up.port), timeout=1)


def test_tls_port_zero_serves_plain_only_and_makes_no_key(tmp_path):
    with Served(tmp_path, tls=False) as up:
        plain = http.client.HTTPConnection("127.0.0.1", up.port, timeout=20)
        plain.request("GET", "/healthz")
        assert plain.getresponse().status == 200
        assert not up.identity.exists()


def test_cryptography_is_a_direct_dependency_and_the_image_serves_tls():
    project = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    assert any(re.match(r"cryptography\b", dep) for dep in project["dependencies"])
    docker = (REPO / "Dockerfile").read_text(encoding="utf-8")
    assert "--tls-port ${MCM_TLS_PORT}" in docker and "MCM_IDENTITY_DIR=" in docker and "EXPOSE 8080 8443" in docker
    assert "http://127.0.0.1:${MCM_PORT}/healthz" in docker, "the image's own probe stays on loopback plain HTTP"
    ci = (REPO / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    assert "identity_smoke.sh" in ci and (REPO / ".github" / "scripts" / "identity_smoke.sh").exists()
    assert "tests/test_identity_seam_433.py" in ci, "the pinning client and the key's privacy run on all three systems"


@pytest.mark.gauntlet("a-child-that-outlives-its-owner", site="src/mcm_engine/identity.py:temp")
def test_no_copy_of_the_key_is_left_beside_it(tmp_path, monkeypatch):
    identity = _identity()
    home = tmp_path / "id"
    identity.ensure(home, now=T0)
    assert sorted(p.name for p in home.iterdir()) == [identity.CERT, identity.KEY]

    def no_links(src, dst):
        raise OSError(95, "Operation not supported")

    monkeypatch.setattr(os, "link", no_links)
    flat = tmp_path / "flat"
    made = identity.ensure(flat, now=T0)
    assert made.made_key and sorted(p.name for p in flat.iterdir()) == [identity.CERT, identity.KEY]
    assert identity.others_can_read(made.key) == []

    def dies(path):
        raise RuntimeError("died while making the key private")

    monkeypatch.setattr(identity, "private", dies)
    with pytest.raises(RuntimeError):
        identity.ensure(tmp_path / "dead" / "id", now=T0)
    assert list((tmp_path / "dead").rglob("*.key*")) == []


@pytest.mark.gauntlet("a-wait-with-no-deadline-owner-or-end-state", site="src/mcm_engine/transport.py:_serve_both")
def test_a_plain_port_that_cannot_be_had_ends_the_start_and_no_tls_listener_is_left(tmp_path):
    with socket.socket() as taken:
        taken.bind(("127.0.0.1", 0))
        taken.listen(1)
        (tmp_path / "mcm-engine.yaml").write_text("project_name: t\ndb_path: t.db\n", encoding="utf-8")
        tls_port = free_port()
        proc = subprocess.run(
            [sys.executable, "-m", "mcm_engine.cli", "serve", "--config", str(tmp_path / "mcm-engine.yaml"),
             "--project-root", str(tmp_path), "--port", str(taken.getsockname()[1]), "--tls-port", str(tls_port)],
            cwd=str(tmp_path), env={**os.environ, "MCM_IDENTITY_DIR": str(tmp_path / "identity")},
            capture_output=True, text=True, timeout=60)
    assert proc.returncode != 0, proc.stderr[-400:]
    assert "Uvicorn running on https" not in proc.stderr + proc.stdout
    with pytest.raises(OSError):
        socket.create_connection(("127.0.0.1", tls_port), timeout=1)


@pytest.mark.gauntlet("a-wait-with-no-deadline-owner-or-end-state", site="src/mcm_engine/transport.py:_renewing")
def test_the_renewal_watch_survives_a_failure_and_ends_when_its_owner_cancels_it(tmp_path, monkeypatch):
    import logging

    from mcm_engine import identity, transport

    ident = identity.ensure(tmp_path / "id", now=T0)
    calls, said = [], []

    def renew(got, context):
        calls.append(got.pin)
        if len(calls) == 1:
            raise identity.IdentityError("first look failed")
        return len(calls) == 2

    class Log(logging.Logger):
        def error(self, msg, *args):
            said.append(("error", msg % args))

        def info(self, msg, *args):
            said.append(("info", msg % args))

    monkeypatch.setattr(identity, "RENEW_CHECK", 0.01)
    monkeypatch.setattr(identity, "renew", renew)

    async def run():
        task = asyncio.create_task(transport._renewing(ident, object(), Log("t")))
        deadline = time.monotonic() + 10
        while len(calls) < 3 and time.monotonic() < deadline:
            await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return task.cancelled()

    assert asyncio.run(run()) is True
    assert len(calls) >= 3, "a failed look did not end the watch"
    assert said[0] == ("error", "the TLS certificate could not be renewed: first look failed")
    assert said[1][0] == "info" and "pin is unchanged" in said[1][1]


@pytest.mark.gauntlet("each-half-verified-against-its-own-spec-the-seam-against-nothing",
                      site="env:KUBERNETES_SERVICE_HOST")
def test_a_pod_counts_as_a_container_when_asking_whether_the_key_survives(tmp_path, monkeypatch):
    identity = _identity()
    monkeypatch.setattr(identity, "_CONTAINER_MARKS", ())
    monkeypatch.delenv("KUBERNETES_SERVICE_HOST", raising=False)
    monkeypatch.setattr(identity, "_on_a_mount", lambda path: False)
    assert identity.survives(tmp_path) == ""
    monkeypatch.setenv("KUBERNETES_SERVICE_HOST", "10.0.0.1")
    assert "will not survive" in identity.survives(tmp_path)
    monkeypatch.setattr(identity, "_on_a_mount", lambda path: True)
    assert identity.survives(tmp_path) == ""


@pytest.mark.gauntlet("each-half-verified-against-its-own-spec-the-seam-against-nothing", site="env:MCM_TLS_PORT")
def test_the_port_the_image_sets_is_the_port_serve_listens_on(tmp_path):
    docker = (REPO / "Dockerfile").read_text(encoding="utf-8")
    assert re.search(r"MCM_TLS_PORT=8443\b", docker) and "--tls-port ${MCM_TLS_PORT}" in docker
    probe = ("import sys; from mcm_engine import cli, transport\n"
             "transport.serve = lambda server, **kw: print('tls_port', kw['tls_port'])\n"
             "sys.argv = ['mcm-engine', 'serve', '--config', sys.argv[1], '--project-root', sys.argv[2]]\n"
             "cli.main()\n")
    (tmp_path / "mcm-engine.yaml").write_text("project_name: t\ndb_path: t.db\n", encoding="utf-8")
    for env, want in (({"MCM_TLS_PORT": "9443"}, "9443"), ({"MCM_TLS_PORT": "0"}, "0"), ({}, "8443")):
        base = {k: v for k, v in os.environ.items() if k != "MCM_TLS_PORT"}
        ran = subprocess.run([sys.executable, "-c", probe, str(tmp_path / "mcm-engine.yaml"), str(tmp_path)],
                             cwd=str(tmp_path), env={**base, **env}, capture_output=True, text=True, timeout=60)
        assert f"tls_port {want}" in ran.stdout, ran.stderr[-400:]


def test_a_certificate_left_from_another_key_is_not_served(tmp_path):
    from cryptography import x509

    identity = _identity()
    mine = identity.ensure(tmp_path / "id", now=T0)
    other = identity.ensure(tmp_path / "other", now=T0)
    mine.cert.write_bytes(other.cert.read_bytes())
    again = identity.ensure(tmp_path / "id", now=T0)
    shown = x509.load_pem_x509_certificate(again.cert.read_bytes())
    assert again.made_cert and identity.pin_of(shown.public_key()) == mine.pin != other.pin
    mine.cert.write_bytes(b"not a certificate")
    assert identity.ensure(tmp_path / "id", now=T0).made_cert


def test_a_key_replaced_under_a_running_listener_is_not_taken_up_quietly(tmp_path):
    from mcm_engine import identity

    with _Live(tmp_path) as live:
        new = identity.replace(live.ident.home, now=T0)
        assert new.pin != live.ident.pin
        with pytest.raises(identity.IdentityError) as err:
            identity.renew(live.ident, live.config.ssl, now=T0 + timedelta(days=identity.CERT_DAYS))
        assert "restart" in str(err.value)
        conn = pinned(live.port, live.ident.pin)
        assert get(conn, "/old-key")[0] == 200, "the listener still answers with the key it started with"
        conn.close()
        with pytest.raises(RefusedPin):
            pinned(live.port, new.pin)
