"""#442: revoking a client ends the replies it has open, within a stated time, at one registry read a round."""
from __future__ import annotations

import asyncio
import json
import logging
import select
import time
from types import SimpleNamespace

import pytest

from mcm_engine import clients

from .identity_support import REPO, Client, Served, cli, send

EVERY = 1
ENV = {"MCM_REVOKE_CHECK": str(EVERY)}
# Not a speed claim: only a reply that is never ended reaches it, on any runner.
HUNG = 90
INITIALIZE = {"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {
    "protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}}}
MCP_HEADERS = {"content-type": "application/json", "accept": "application/json, text/event-stream"}


def stream_of(client: Client, transport: str):
    """An open event stream as this client, and the connection it is on."""
    conn = client.open()
    conn.sock.settimeout(HUNG)
    if transport == "sse":
        conn.request("GET", "/sse", headers={"accept": "text/event-stream"})
        reply = conn.getresponse()
        assert reply.status == 200 and b"endpoint" in reply.readline() + reply.readline()
        return conn, reply
    setup = client.open()
    setup.request("POST", "/mcp", body=json.dumps(INITIALIZE), headers=MCP_HEADERS)
    first = setup.getresponse()
    first.read()
    session = first.getheader("mcp-session-id")
    setup.request("POST", "/mcp", body=json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
                  headers={**MCP_HEADERS, "mcp-session-id": session})
    setup.getresponse().read()
    setup.close()
    conn.request("GET", "/mcp", headers={"accept": "text/event-stream", "mcp-session-id": session})
    reply = conn.getresponse()
    assert reply.status == 200 and reply.getheader("content-type", "").startswith("text/event-stream")
    return conn, reply


def still_open(conn, reply, seconds: float) -> bool:
    """Nothing ends the stream for this long. Load cannot fail it: a busy server ends nothing sooner."""
    end = time.monotonic() + seconds
    while (left := end - time.monotonic()) > 0:
        if (conn.sock.pending() or select.select([conn.sock], [], [], left)[0]) and not reply.readline():
            return False
    return True


@pytest.mark.parametrize("transport", ["streamable-http", "sse"])
def test_a_revoked_clients_open_stream_ends_and_another_clients_stays_open(tmp_path, transport):
    with Served(tmp_path, env=ENV, transport=transport) as up:
        gone, kept = Client(up, "gone"), Client(up, "kept")
        gone_conn, gone_reply = stream_of(gone, transport)
        kept_conn, kept_reply = stream_of(kept, transport)
        assert still_open(gone_conn, gone_reply, 3 * EVERY), "control: not revoked, so several rounds end nothing"
        assert cli(tmp_path, "clients", "revoke", "gone").returncode == 0
        rest = gone_reply.read()
        assert b"event: message" not in rest, "ended, with nothing more sent to it"
        assert gone_reply.isclosed(), "the reply ended as a whole reply, so the connection is still usable"
        assert send(gone_conn, "GET", "/api") == (403, {"error": "revoked"})
        assert still_open(kept_conn, kept_reply, 3 * EVERY), "the other client's stream was not cut"
        assert send(kept.open(), "GET", "/api")[0] == 200
        said = up.text()
        assert said.count(f"client {gone.id} is revoked: 1 open reply ended") == 1, said[-1500:]
        assert f"client {kept.id} " not in said


def test_the_round_is_one_setting_with_a_floor(monkeypatch):
    monkeypatch.delenv("MCM_REVOKE_CHECK", raising=False)
    assert clients.REVOKE_CHECK == 5 and clients.revoke_check() == 5
    for raw, want in (("0", 0.2), ("-1", 0.2), ("soon", 5), ("2.5", 2.5)):
        monkeypatch.setenv("MCM_REVOKE_CHECK", raw)
        assert clients.revoke_check() == want, "never no check, never a busy loop"
    readme = (REPO / "README.md").read_text(encoding="utf-8")
    assert "MCM_REVOKE_CHECK" in readme
    assert "does not cut off a reply" not in readme, "the README no longer says a revoked client's stream stays"


class Registry:
    """A registry that counts how often it is read, and can be told to revoke or to fail."""

    def __init__(self, ids):
        self.rows = {i: SimpleNamespace(id=i, name=f"c{i}", revoked_at=None) for i in ids}
        self.lists, self.gets, self.broken = 0, 0, False

    def get_client(self, pin):
        self.gets += 1
        return self.rows.get(int(pin))

    def list_clients(self):
        self.lists += 1
        if self.broken:
            raise RuntimeError("no registry")
        return list(self.rows.values())

    def touch_client(self, *a):
        pass


class Call:
    """One request through the gate, as the listener would make it, with what was sent back."""

    def __init__(self, gate, client: int):
        self.sent, self.client = [], client
        scope = {"type": "http", "method": "GET", "path": "/mcp", "headers": [], "state": {clients.PEER: client}}
        self.task = asyncio.ensure_future(gate(scope, self.receive, self.send))

    async def receive(self):
        await asyncio.Event().wait()

    async def send(self, message):
        self.sent.append(message)

    def ended(self) -> bool:
        return bool(self.sent) and self.sent[-1] == {"type": "http.response.body", "body": b"", "more_body": False}


def gate_for(monkeypatch, registry, app, every=0.05):
    monkeypatch.setenv("MCM_REVOKE_CHECK", str(every))
    monkeypatch.setattr(clients.identity, "pin_of_der", lambda der: str(der))
    return clients.Gate(app, registry, "unused")


async def streaming(scope, receive, send):
    await send({"type": "http.response.start", "status": 200, "headers": []})
    n = 0
    while True:
        n += 1
        await send({"type": "http.response.body", "body": b"x", "more_body": True})
        await asyncio.sleep(0.001)


async def until(what, why: str):
    end = time.monotonic() + HUNG
    while not what():
        assert time.monotonic() < end, why
        await asyncio.sleep(0.01)


@pytest.mark.gauntlet("a-wait-with-no-deadline-owner-or-end-state", site="src/mcm_engine/clients.py:Gate._rounds")
def test_a_round_is_one_registry_read_however_many_replies_and_chunks(monkeypatch):
    async def run():
        registry = Registry([1, 2, 3])
        gate = gate_for(monkeypatch, registry, streaming)
        calls = [Call(gate, i) for i in (1, 1, 1, 2, 2, 3)]
        await until(lambda: registry.lists >= 3, "the open replies were never checked")
        chunks = sum(len(c.sent) for c in calls)
        assert chunks > 6 * 20, "control: many chunks went out in those rounds"
        assert registry.gets == 6, "the registry is asked once a request, never once a chunk"
        assert registry.lists <= 4, f"{registry.lists} reads in about 3 rounds for 6 replies: one a round, not one a reply"
        registry.rows[2].revoked_at = 5
        await until(lambda: all(c.task.done() for c in calls[3:5]), "client 2's replies were not ended")
        assert all(c.ended() for c in calls[3:5]) and not any(c.task.done() for c in calls[:3] + calls[5:])
        del registry.rows[3]
        await until(lambda: calls[5].task.done(), "a client that is no longer in the registry kept its reply")
        for c in calls[:3]:
            c.task.cancel()
        await asyncio.gather(*(c.task for c in calls), return_exceptions=True)
        reads = registry.lists
        await asyncio.sleep(0.3)
        assert registry.lists == reads and gate.watching() is False, "with no reply open nothing is read and nothing runs"

    asyncio.run(run())


def test_a_reply_that_had_not_begun_is_refused_and_one_that_ended_is_left_alone(monkeypatch):
    async def thinking(scope, receive, send):
        await asyncio.Event().wait()

    async def done(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"all", "more_body": False})
        await asyncio.Event().wait()

    async def run(app):
        registry = Registry([1])
        call = Call(gate_for(monkeypatch, registry, app), 1)
        await until(lambda: registry.lists >= 1, "never checked")
        registry.rows[1].revoked_at = 5
        await until(call.task.done, "not ended")
        assert call.task.exception() is None
        return call.sent

    sent = asyncio.run(run(thinking))
    assert sent[0]["status"] == 403 and json.loads(sent[1]["body"]) == {"error": "revoked"}
    sent = asyncio.run(run(done))
    assert [m.get("body") for m in sent] == [None, b"all"], "a whole reply is not ended twice"


def test_a_registry_that_cannot_be_read_ends_the_open_replies_and_says_so(monkeypatch, caplog):
    async def run():
        registry = Registry([1])
        call = Call(gate_for(monkeypatch, registry, streaming), 1)
        await until(lambda: registry.lists >= 1, "never checked")
        assert not call.task.done()
        registry.broken = True
        await until(call.task.done, "kept open with nobody able to say the client is still enrolled")
        return call

    with caplog.at_level(logging.ERROR, logger="mcm_engine.clients"):
        call = asyncio.run(run())
    assert call.ended() and "RuntimeError" in caplog.text and "no registry" not in caplog.text


def test_a_cancel_from_outside_is_not_swallowed(monkeypatch):
    async def run():
        registry = Registry([1])
        gate = gate_for(monkeypatch, registry, streaming)
        call = Call(gate, 1)
        await until(lambda: len(call.sent) > 3, "never streamed")
        call.task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await call.task
        assert not call.ended(), "a stop is the listener's to finish, not the gate's"

    asyncio.run(run())
