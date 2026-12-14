"""#89: a tool that is busy does not stop the server answering /healthz. Tools
run off the event loop, still one at a time."""
from __future__ import annotations

import inspect
import socket
import threading
import time
import urllib.request

import pytest

from mcm_engine.config import MCMConfig
from mcm_engine.hooks.mcp_http import call_tools
from mcm_engine.server import MCMServer
from mcm_engine.transport import build_asgi_app

SLOW_S = 1.5


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def served(tmp_path):
    import uvicorn

    server = MCMServer(MCMConfig(project_name="t", db_path=str(tmp_path / "t.db")),
                       project_root=tmp_path)
    spans: list[tuple[float, float]] = []

    @server.mcp.tool()
    def slow(seconds: float) -> str:
        """Block for a while, as a long query does."""
        start = time.monotonic()
        time.sleep(seconds)
        spans.append((start, time.monotonic()))
        return "done"

    @server.mcp.tool()
    def who() -> str:
        """Report whether the request's session is visible to the tool."""
        return "session" if server._session_key() is not None else "none"

    @server.mcp.tool()
    def boom() -> str:
        """Raise."""
        raise RuntimeError("no")

    port = _free_port()
    uv = uvicorn.Server(uvicorn.Config(
        build_asgi_app(server, transport="streamable-http"),
        host="127.0.0.1", port=port, log_level="error"))
    th = threading.Thread(target=uv.run, daemon=True)
    th.start()
    deadline = time.monotonic() + 10
    while not uv.started and time.monotonic() < deadline:
        time.sleep(0.02)
    assert uv.started
    yield server, f"http://127.0.0.1:{port}", spans
    uv.should_exit = True
    th.join(timeout=5)


def _healthz(base: str, timeout: float) -> float:
    t0 = time.monotonic()
    with urllib.request.urlopen(base + "/healthz", timeout=timeout) as r:
        assert r.status == 200
    return time.monotonic() - t0


def test_healthz_answers_while_a_tool_is_busy(served):
    _, base, spans = served
    out: list = []
    th = threading.Thread(
        target=lambda: out.append(call_tools(base + "/mcp", [("slow", {"seconds": SLOW_S})],
                                             timeout=20)))
    th.start()
    time.sleep(0.4)  # the tool is inside its sleep now
    assert not spans
    took = _healthz(base, timeout=SLOW_S)
    th.join(timeout=20)
    assert out == [["done"]]
    assert took < 0.5, f"/healthz took {took:.2f}s while a tool was running"


def test_tools_still_run_one_at_a_time(served):
    _, base, spans = served
    res = call_tools(base + "/mcp", [("slow", {"seconds": 0.4}), ("slow", {"seconds": 0.4}),
                                     ("slow", {"seconds": 0.4})], timeout=20)
    assert res == ["done"] * 3
    ordered = sorted(spans)
    assert all(a[1] <= b[0] for a, b in zip(ordered, ordered[1:])), ordered


def test_the_request_context_reaches_the_tool(served):
    _, base, _ = served
    assert call_tools(base + "/mcp", [("who", {})], timeout=20) == ["session"]


def test_a_tool_error_still_reaches_the_caller(served):
    _, base, _ = served
    out = call_tools(base + "/mcp", [("boom", {})], timeout=20)
    assert "Error executing tool boom: no" in out[0]


def test_the_plain_function_stays_callable(served):
    server, _, _ = served
    tool = server.mcp._tool_manager._tools["who"]
    assert inspect.iscoroutinefunction(tool.fn)
    assert tool.fn.__wrapped__() == "none"
    assert list(server.mcp._tool_manager._tools["slow"].parameters["properties"]) == ["seconds"]
