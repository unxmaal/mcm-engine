"""Hook processes start without the MCP SDK and call tools over plain HTTP (#266)."""
from __future__ import annotations

import http.server
import json
import os
import socket
import subprocess
import sys
import threading
import time
import urllib.error

import pytest

HEAVY = ("mcp", "pydantic", "httpx", "anyio", "mcm_engine.server", "mcm_engine.migrate")

_PROBE = (
    "import atexit, sys\n"
    f"heavy = {HEAVY!r}\n"
    "atexit.register(lambda: sys.stderr.write("
    "'LOADED=' + ','.join(m for m in heavy if m in sys.modules) + '\\n'))\n"
    "sys.argv = ['mcm-engine'] + sys.argv[1:]\n"
    "from mcm_engine.cli import main\n"
    "main()\n"
)


def _run_cli(args, event, tmp_path, **env):
    full = {k: v for k, v in os.environ.items() if not k.startswith("MCM_")}
    full.update(HOME=str(tmp_path), **env)
    p = subprocess.run(
        [sys.executable, "-c", _PROBE, *args], input=json.dumps(event),
        capture_output=True, text=True, cwd=tmp_path, env=full, timeout=60,
    )
    loaded = [l for l in p.stderr.splitlines() if l.startswith("LOADED=")]
    assert loaded, p.stderr
    return p, [m for m in loaded[-1][len("LOADED="):].split(",") if m]


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _serve(json_response: bool):
    import uvicorn
    from mcp.server.fastmcp import FastMCP

    port = _free_port()
    app = FastMCP("t", host="127.0.0.1", port=port, json_response=json_response)

    @app.tool()
    def search(query: str, scope: str = "all", limit: int = 10, detail: str = "summary") -> str:
        if scope == "negative":
            return ""
        return f"[RULE #7] Use uv for {query} (conventions)\n  Always uv.\n  Match: uv"

    @app.tool()
    def echo(text: str) -> str:
        return f"echo:{text}"

    @app.tool()
    def boom(text: str) -> str:
        raise ValueError(f"no good: {text}")

    @app.tool()
    def slow(seconds: float) -> str:
        time.sleep(seconds)
        return "late"

    server = uvicorn.Server(uvicorn.Config(
        app.streamable_http_app(), host="127.0.0.1", port=port, log_level="error"))
    th = threading.Thread(target=server.run, daemon=True)
    th.start()
    deadline = time.monotonic() + 10
    while not server.started:
        assert time.monotonic() < deadline, "test MCP server did not start"
        time.sleep(0.02)
    return server, th, f"http://127.0.0.1:{port}/mcp"


@pytest.fixture(scope="module", params=["sse", "json"])
def mcp_url(request):
    server, th, url = _serve(json_response=request.param == "json")
    yield url
    server.should_exit = True
    th.join(5)


# ---- start-up ----------------------------------------------------------------

def test_hook_allow_path_loads_no_sdk(tmp_path):
    p, loaded = _run_cli(["hook"], {"tool_name": "Read", "tool_input": {}}, tmp_path)
    assert p.returncode == 0, p.stderr
    assert loaded == []


def test_hook_lesson_lookup_loads_no_sdk(tmp_path, mcp_url):
    event = {"tool_name": "Bash", "tool_input": {"command": "pytest tests/test_alpha.py"},
             "session_id": "s266", "cwd": str(tmp_path)}
    p, loaded = _run_cli(["hook"], event, tmp_path,
                         MCM_MCP_URL=mcp_url, MCM_LESSONS_BUDGET_S="10")
    assert p.returncode == 0, p.stderr
    assert "RULE #7" in p.stdout, (p.stdout, p.stderr)
    assert loaded == []


@pytest.mark.parametrize("args", [["session-start"], ["user-prompt-submit"], ["--version"]])
def test_other_light_commands_load_no_sdk(tmp_path, args):
    p, loaded = _run_cli(args, {"prompt": "hello", "session_id": "s"}, tmp_path)
    assert p.returncode == 0, p.stderr
    assert loaded == []


def test_public_names_resolve_on_first_use(tmp_path):
    code = (
        "import sys, mcm_engine\n"
        "assert 'mcm_engine.server' not in sys.modules\n"
        "assert 'mcp' not in sys.modules\n"
        "for n in mcm_engine.__all__:\n"
        "    assert getattr(mcm_engine, n) is not None, n\n"
        "from mcm_engine import MCMServer, MCMConfig, KnowledgeDB, load_config\n"
        "from mcm_engine.server import MCMServer as S\n"
        "assert MCMServer is S\n"
        "assert sorted(mcm_engine.__all__) == sorted(set(mcm_engine.__all__) & set(dir(mcm_engine)))\n"
        "try:\n"
        "    mcm_engine.no_such_name\n"
        "except AttributeError:\n"
        "    print('ok')\n"
    )
    p = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                       cwd=tmp_path, timeout=60)
    assert p.stdout.strip() == "ok", p.stderr


# ---- the plain client against a real server -----------------------------------

CALLS = [
    [("echo", {"text": "a"})],
    [("boom", {"text": "b"})],
    [("search", {"query": "x", "scope": "rules", "limit": 4, "detail": "summary"}),
     ("search", {"query": "x", "scope": "negative", "limit": 4, "detail": "summary"})],
    [("echo", {"text": str(i)}) for i in range(5)],
    [("echo", {"text": "line one\nline two \u00e9"})],
]


@pytest.mark.parametrize("calls", CALLS)
def test_plain_client_returns_what_the_sdk_returns(mcp_url, calls):
    from mcm_engine.hooks import mcp_http

    plain = mcp_http.call_tools(mcp_url, calls, timeout=10)
    sdk = mcp_http.sdk_call_tools(mcp_url, calls, timeout=10)
    assert plain == sdk
    assert len(plain) == len(calls)


def test_error_result_text_is_returned_not_raised(mcp_url):
    from mcm_engine.hooks import mcp_http

    assert "no good: z" in mcp_http.call_tools(mcp_url, [("boom", {"text": "z"})], timeout=10)[0]


def test_unknown_tool_matches_the_sdk(mcp_url):
    from mcm_engine.hooks import mcp_http

    calls = [("nope", {})]
    assert mcp_http.call_tools(mcp_url, calls, timeout=10) == \
        mcp_http.sdk_call_tools(mcp_url, calls, timeout=10)


@pytest.mark.parametrize("fn", ["call_tools", "sdk_call_tools"])
def test_both_clients_time_out(mcp_url, fn):
    from mcm_engine.hooks import mcp_http

    t0 = time.monotonic()
    with pytest.raises(TimeoutError):
        getattr(mcp_http, fn)(mcp_url, [("slow", {"seconds": 3})], timeout=0.4)
    assert time.monotonic() - t0 < 2.5


def test_timeout_covers_a_slow_second_call(mcp_url):
    from mcm_engine.hooks import mcp_http

    with pytest.raises(TimeoutError):
        mcp_http.call_tools(
            mcp_url, [("echo", {"text": "a"}), ("slow", {"seconds": 3})], timeout=0.4)


def test_mcp_http_call_tool_uses_the_plain_client(mcp_url, monkeypatch):
    from mcm_engine.hooks import mcp_enforcement as enf, mcp_http

    monkeypatch.setattr(mcp_http, "sdk_call_tools",
                        lambda *a, **k: pytest.fail("SDK client used"))
    assert enf.mcp_http_call_tool(mcp_url, "echo", {"text": "q"}, timeout=10) == "echo:q"
    assert enf._mcp_http_recall(mcp_url, "python") == ("Use uv for python", None)


def test_lessons_http_fetch_uses_the_plain_client(mcp_url, monkeypatch, tmp_path):
    from mcm_engine.hooks import lessons, mcp_http

    monkeypatch.setenv("MCM_MCP_URL", mcp_url)
    monkeypatch.setattr(mcp_http, "sdk_call_tools",
                        lambda *a, **k: pytest.fail("SDK client used"))
    rules, negatives = lessons.http_fetch("python", tmp_path, 10)
    assert "[RULE #7] Use uv for python" in rules
    assert negatives == ""


# ---- fallback ------------------------------------------------------------------

def test_protocol_failure_falls_back_to_the_sdk(monkeypatch):
    from mcm_engine.hooks import mcp_http

    def bad(*a, **k):
        raise mcp_http.McpHttpError("HTTP 406 from MCP server")

    seen = {}

    def sdk(url, calls, *, headers=None, timeout=None):
        seen.update(url=url, calls=calls, headers=headers, timeout=timeout)
        return ["from sdk"]

    monkeypatch.setattr(mcp_http, "call_tools", bad)
    monkeypatch.setattr(mcp_http, "sdk_call_tools", sdk)
    out = mcp_http.call_tools_any("http://x/mcp", [("echo", {})], headers={"A": "b"}, timeout=5)
    assert out == ["from sdk"]
    assert seen["headers"] == {"A": "b"} and 0 < seen["timeout"] <= 5


@pytest.mark.parametrize("exc", [TimeoutError("t"), urllib.error.URLError("refused"),
                                 ConnectionRefusedError("refused")])
def test_timeouts_and_network_failures_do_not_fall_back(monkeypatch, exc):
    from mcm_engine.hooks import mcp_http

    def bad(*a, **k):
        raise exc

    monkeypatch.setattr(mcp_http, "call_tools", bad)
    monkeypatch.setattr(mcp_http, "sdk_call_tools",
                        lambda *a, **k: pytest.fail("fell back to the SDK"))
    with pytest.raises(type(exc)):
        mcp_http.call_tools_any("http://x/mcp", [("echo", {})], timeout=5)


def test_refused_connection_raises_quickly():
    from mcm_engine.hooks import mcp_http

    with pytest.raises(OSError):
        mcp_http.call_tools(f"http://127.0.0.1:{_free_port()}/mcp", [("echo", {})], timeout=5)


# ---- wire behaviour against a recording stub ------------------------------------

class _Stub(http.server.BaseHTTPRequestHandler):
    seen: list = []
    reply_tool: dict = {}
    status = 200

    def log_message(self, *a):
        pass

    def _send(self, code, body=b"", headers=()):
        self.send_response(code)
        for k, v in headers:
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_DELETE(self):
        type(self).seen.append(("DELETE", dict(self.headers), None))
        self._send(200)

    def do_POST(self):
        msg = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        type(self).seen.append(("POST", dict(self.headers), msg))
        if type(self).status != 200:
            return self._send(type(self).status)
        if msg.get("method") == "initialize":
            body = {"jsonrpc": "2.0", "id": msg["id"],
                    "result": {"protocolVersion": "2025-03-26", "capabilities": {}}}
            return self._send(200, json.dumps(body).encode(),
                              [("Content-Type", "application/json"), ("Mcp-Session-Id", "sid-1")])
        if "id" not in msg:
            return self._send(202)
        body = {"jsonrpc": "2.0", "id": msg["id"], **type(self).reply_tool}
        self._send(200, json.dumps(body).encode(), [("Content-Type", "application/json")])


@pytest.fixture
def stub():
    _Stub.seen = []
    _Stub.status = 200
    _Stub.reply_tool = {"result": {"content": [{"type": "text", "text": "hi"}]}}
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Stub)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    yield f"http://127.0.0.1:{srv.server_address[1]}/mcp"
    srv.shutdown()
    srv.server_close()


def test_headers_and_session_id_go_on_every_request(stub):
    from mcm_engine.hooks import mcp_http

    out = mcp_http.call_tools(stub, [("echo", {"text": "a"})],
                              headers={"Authorization": "Bearer tok"}, timeout=5)
    assert out == ["hi"]
    seen = _Stub.seen
    assert [m for m, _, _ in seen] == ["POST", "POST", "POST", "DELETE"]
    assert all(h.get("Authorization") == "Bearer tok" for _, h, _ in seen)
    assert all(h.get("Mcp-Session-Id") == "sid-1" for _, h, _ in seen[1:])
    assert seen[2][2]["params"] == {"name": "echo", "arguments": {"text": "a"}}


def test_jsonrpc_error_and_http_error_are_protocol_failures(stub):
    from mcm_engine.hooks import mcp_http

    _Stub.reply_tool = {"error": {"code": -32000, "message": "nope"}}
    with pytest.raises(mcp_http.McpHttpError, match="nope"):
        mcp_http.call_tools(stub, [("echo", {})], timeout=5)
    _Stub.status = 406
    with pytest.raises(mcp_http.McpHttpError, match="406"):
        mcp_http.call_tools(stub, [("echo", {})], timeout=5)


def test_session_is_closed_when_a_call_fails(stub):
    from mcm_engine.hooks import mcp_http

    _Stub.reply_tool = {"error": {"code": -32000, "message": "nope"}}
    with pytest.raises(mcp_http.McpHttpError):
        mcp_http.call_tools(stub, [("echo", {})], timeout=5)
    assert _Stub.seen[-1][0] == "DELETE"


@pytest.mark.gauntlet("a-closed-table-fronting-an-open-set", site="src/mcm_engine/__init__.py:_LAZY")
def test_lazy_table_is_exactly_the_public_names():
    import importlib

    import mcm_engine

    assert set(mcm_engine._LAZY) == set(mcm_engine.__all__)
    for name, mod in mcm_engine._LAZY.items():
        assert hasattr(importlib.import_module(f"mcm_engine.{mod}"), name), name
