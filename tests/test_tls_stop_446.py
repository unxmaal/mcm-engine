"""#446: told to stop, serve exits by itself whatever its clients are doing, and says what it cut (#454)."""
from __future__ import annotations

import asyncio
import http.client
import json
import socket
import subprocess
import sys
import time

import pytest

from .identity_support import REPO, Client, Served, send

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="no SIGTERM on Windows; a stop there is not checked")

GRACE = 3
ENV = {"MCM_STOP_GRACE": str(GRACE)}
INITIALIZE = {"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {
    "protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}}}
MCP_HEADERS = {"content-type": "application/json", "accept": "application/json, text/event-stream"}
# Not a speed claim: long enough that only a server that hangs reaches it, on any runner (#454).
HUNG = 90
CUT = "timeout graceful shutdown exceeded"


def stopped(up: Served, *, after=None, code_wanted=(0,)) -> str:
    """SIGTERM, then the process ends by itself with exit code 0. Never killed here unless it hangs."""
    up.proc.terminate()
    if after is not None:
        after()
    try:
        code = up.proc.wait(timeout=HUNG)
    except subprocess.TimeoutExpired:
        said = up.text()
        up.proc.kill()
        pytest.fail(f"serve was still running {HUNG}s after SIGTERM with MCM_STOP_GRACE={GRACE}:\n{said[-1500:]}")
    said = up.text()
    assert code in code_wanted, (code, said[-1500:])
    return said


def saw(up: Served, text: str, seconds: float = HUNG) -> None:
    end = time.monotonic() + seconds
    while text not in up.text():
        assert time.monotonic() < end, f"{text!r} never logged:\n{up.text()[-800:]}"
        time.sleep(0.05)


def connect(up: Served, name: str, listener: str):
    if listener == "tls":
        conn = Client(up, name).open()
    else:
        conn = http.client.HTTPConnection("127.0.0.1", up.port, timeout=HUNG)
        conn.connect()
    conn.sock.settimeout(HUNG)
    return conn


def begun(conn, length: int) -> None:
    """Send a request's head and wait for the server to ask for the body: it is being handled, not waiting unread."""
    conn.putrequest("POST", "/api/v1/call/search")
    conn.putheader("content-type", "application/json")
    conn.putheader("content-length", str(length))
    conn.putheader("expect", "100-continue")
    conn.endheaders()
    asked = b""
    while not asked.endswith(b"\r\n\r\n"):
        more = conn.sock.recv(1)
        assert more, f"the server closed the connection before asking for the body: {asked!r}"
        asked += more
    assert asked.startswith(b"HTTP/1.1 100 "), asked


def test_an_idle_tls_client_that_never_hangs_up_does_not_hold_the_stop(tmp_path):
    up = Served(tmp_path, env=ENV).wait()
    held = [Client(up, "idle").open(), http.client.HTTPConnection("127.0.0.1", up.port, timeout=20)]
    assert send(held[0], "GET", "/api")[0] == 200 and send(held[1], "GET", "/api")[0] == 200
    said = stopped(up)
    assert said.count("Finished server process") == 2, "both listeners ended, in their own words"
    assert held, "the connections were open the whole time"


def test_control_an_idle_plain_client_never_held_the_stop(tmp_path):
    up = Served(tmp_path, tls=False, env=ENV).wait()
    held = http.client.HTTPConnection("127.0.0.1", up.port, timeout=20)
    assert send(held, "GET", "/api")[0] == 200
    # With one listener uvicorn's own handler runs: it stops cleanly, then ends on the signal, as before #446.
    assert stopped(up, code_wanted=(0, -15)).count("Finished server process") == 1 and held


@pytest.mark.parametrize("listener", ["tls", "plain"])
def test_a_request_in_flight_when_the_stop_arrives_is_answered_first(tmp_path, listener):
    up = Served(tmp_path, env=ENV).wait()
    conn = connect(up, "busy", listener)
    body = json.dumps({"query": "nothing stored"}).encode()
    begun(conn, len(body))
    got = []

    def finish():
        saw(up, "Shutting down")
        conn.send(body)
        reply = conn.getresponse()
        got.append((reply.status, reply.read()))

    said = stopped(up, after=finish)
    assert got and got[0][0] == 200 and b"error" not in got[0][1][:20], got
    assert CUT not in said and said.count("Finished server process") == 2, "answered, so nothing was cut"


def test_a_request_that_never_finishes_is_cut_at_the_grace_period(tmp_path):
    up = Served(tmp_path, env=ENV).wait()
    held = [connect(up, "stuck", "tls"), connect(up, "stuck", "plain")]
    for conn in held:
        begun(conn, 500)
        conn.send(b'{"query":')
    said = stopped(up)
    assert said.count("Finished server process") == 2 and held
    assert said.count(f"Cancel 1 running task(s), {CUT}") == 2, "each listener says the one request it cut"


def _asked_and_answered(read: str) -> bytes:
    """One listener in this process, stopped with a request the loop has not read, or has read."""
    import uvicorn

    from mcm_engine import transport

    async def app(scope, receive, send):
        await receive()
        await send({"type": "http.response.start", "status": 200, "headers": [(b"content-length", b"2")]})
        await send({"type": "http.response.body", "body": b"ok"})

    async def run() -> bytes:
        listening = socket.socket()
        listening.bind(("127.0.0.1", 0))
        config = uvicorn.Config(app, http=transport.peer_protocol(), lifespan="off", log_level="warning",
                                timeout_graceful_shutdown=HUNG)
        server = uvicorn.Server(config)
        config.load()
        server.lifespan = config.lifespan_class(config)
        await server.startup(sockets=[listening])
        client = socket.create_connection(listening.getsockname())
        client.settimeout(HUNG)
        loop = asyncio.get_running_loop()
        try:
            end = time.monotonic() + HUNG
            while not server.server_state.connections:
                assert time.monotonic() < end, "the listener never took the connection"
                await asyncio.sleep(0.01)
            head = b"POST / HTTP/1.1\r\nhost: x\r\ncontent-length: 2\r\n"
            if read == "unread":
                client.sendall(head + b"\r\n{")
            else:
                client.sendall(head + b"expect: 100-continue\r\n\r\n")
                asked = await loop.run_in_executor(None, client.recv, 100)
                assert asked.startswith(b"HTTP/1.1 100 "), asked
            stop = asyncio.create_task(server.shutdown(sockets=[listening]))
            await asyncio.sleep(0)
            if read == "begun":
                client.sendall(b"{}")

            def answer() -> bytes:
                try:
                    return client.recv(100)
                except ConnectionResetError:
                    return b""

            got = await loop.run_in_executor(None, answer)
            await stop
            return got
        finally:
            client.close()

    return asyncio.run(run())


def test_a_stop_answers_a_request_only_if_the_server_had_begun_it():
    # Why the tests above wait for 100 Continue: bytes still unread in the socket are not a request yet (#454).
    assert _asked_and_answered("begun").startswith(b"HTTP/1.1 200 ")
    assert _asked_and_answered("unread") == b"", "closed with no answer: the client must send it again"


def test_an_open_mcp_stream_does_not_hold_the_stop(tmp_path):
    (tmp_path / "http").mkdir(), (tmp_path / "sse").mkdir()
    up = Served(tmp_path / "http", env=ENV).wait()
    conn = Client(up, "agent").open()
    conn.request("POST", "/mcp", body=json.dumps(INITIALIZE), headers=MCP_HEADERS)
    reply = conn.getresponse()
    reply.read()
    session = reply.getheader("mcp-session-id")
    conn.request("POST", "/mcp", body=json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
                 headers={**MCP_HEADERS, "mcp-session-id": session})
    conn.getresponse().read()
    stream = Client(up, "listener").open()
    stream.request("GET", "/mcp", headers={"accept": "text/event-stream", "mcp-session-id": session})
    opened = stream.getresponse()
    assert opened.status == 200 and opened.getheader("content-type", "").startswith("text/event-stream")
    assert stopped(up).count("Finished server process") == 2 and stream

    up = Served(tmp_path / "sse", env=ENV, transport="sse").wait()
    streams = [Client(up, "sse").open(), http.client.HTTPConnection("127.0.0.1", up.port, timeout=20)]
    for stream in streams:
        stream.request("GET", "/sse", headers={"accept": "text/event-stream"})
        reply = stream.getresponse()
        assert reply.status == 200 and b"endpoint" in reply.fp.readline() + reply.fp.readline()
    assert stopped(up).count("Finished server process") == 2 and streams


def test_the_grace_period_is_one_setting_split_between_the_listeners(tmp_path, monkeypatch):
    from datetime import datetime, timezone

    import uvicorn

    from mcm_engine import identity, transport

    monkeypatch.delenv("MCM_STOP_GRACE", raising=False)
    assert transport.STOP_GRACE == 8, "under Docker's 10 seconds before it kills"
    ident = identity.ensure(tmp_path / "id", now=datetime.now(timezone.utc))
    config = transport.tls_config(lambda *a: None, host="127.0.0.1", port=0, ident=ident)
    assert config.timeout_graceful_shutdown == transport.STOP_GRACE / 2
    ran = []
    monkeypatch.setattr(transport, "_configure_transport_security", lambda *a, **k: None)
    monkeypatch.setattr(transport, "build_asgi_app", lambda *a, **k: object())
    monkeypatch.setattr(uvicorn.Server, "run", lambda self, *a, **k: ran.append(self.config.timeout_graceful_shutdown))
    transport.serve(object(), port=18080, tls_port=0)
    assert ran == [transport.STOP_GRACE], "with one listener it has the whole period"
    for raw, want in (("0", 0.2), ("-3", 0.2), ("soon", 8), ("2.5", 2.5)):
        monkeypatch.setenv("MCM_STOP_GRACE", raw)
        assert transport.stop_grace() == want, "never no bound at all, never a wait of nothing"
    readme = (REPO / "README.md").read_text(encoding="utf-8")
    assert "MCM_STOP_GRACE" in readme and "docker stop" in readme


def test_an_idle_tls_client_does_not_cost_the_whole_grace_period(tmp_path):
    up = Served(tmp_path, env={"MCM_STOP_GRACE": "8"}).wait()
    held = Client(up, "idle").open()
    assert send(held, "GET", "/api")[0] == 200
    said = stopped(up)
    # Dropped after CLOSE_WAIT, so the stop never ran to its bound: the server says so when it does.
    assert CUT not in said and held, f"an idle connection has nothing to lose, yet the stop ran to its bound:\n{said[-800:]}"
    assert said.count("Finished server process") == 2
