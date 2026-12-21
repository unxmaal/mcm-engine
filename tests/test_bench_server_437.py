"""#437: a server run inside a longer-lived process leaves no process-wide state that ends later SSE replies."""
from __future__ import annotations

import signal
import types

import anyio
import pytest
from sse_starlette import sse
from starlette.testclient import TestClient

from mcm_engine.config import MCMConfig
from mcm_engine.eval import search_bench as sb
from mcm_engine.hooks import mcp_http
from mcm_engine.server import MCMServer
from mcm_engine.transport import build_asgi_app

RUNS = 12
_INIT = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
         "params": {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}}}
_HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}


def _server(tmp_path, name="t"):
    s = MCMServer(MCMConfig(project_name="t", db_path=str(tmp_path / f"{name}.db")), project_root=tmp_path)
    s.mcp._tool_manager._tools["add_knowledge"].fn.__wrapped__(topic="widget-torque", summary="the widget wants 4 Nm")
    return s


def _initialize(tmp_path) -> int:
    with TestClient(build_asgi_app(_server(tmp_path, "later"), transport="streamable-http")) as client:
        return client.post("/mcp", headers={**_HEADERS, "Host": "127.0.0.1:8080"}, json=_INIT).status_code


@pytest.fixture
def exit_flag():
    was = sse.AppStatus.should_exit
    sse.AppStatus.should_exit = False
    yield
    sse.AppStatus.should_exit = was


@pytest.fixture
def eager_watcher(monkeypatch):
    """The SSE library looks for a stopping server every half second; here, every millisecond."""
    fast = types.SimpleNamespace(**{k: getattr(anyio, k) for k in dir(anyio) if not k.startswith("__")})
    fast.sleep = lambda seconds: anyio.sleep(min(seconds, 0.001))
    monkeypatch.setattr(sse, "anyio", fast)


def test_the_flag_alone_makes_the_ci_failure(tmp_path, exit_flag):
    sse.AppStatus.should_exit = True
    with pytest.raises(RuntimeError, match="No response returned"):
        _initialize(tmp_path)
    sse.AppStatus.should_exit = False
    assert _initialize(tmp_path) == 200


def test_the_bench_server_is_never_the_process_signal_handler(tmp_path, monkeypatch, exit_flag):
    before = signal.getsignal(signal.SIGTERM)
    seen = []
    real = mcp_http.call_tools

    def spy(*a, **kw):
        seen.append((sse._get_uvicorn_server(), signal.getsignal(signal.SIGTERM)))
        return real(*a, **kw)

    monkeypatch.setattr(mcp_http, "call_tools", spy)
    sb.run(_server(tmp_path), ["widget"], n=2, repeat=1)
    assert seen, "the bench made no lookup, so nothing was checked"
    assert [found for found, _ in seen if found is not None] == []
    assert all(handler is before for _, handler in seen)
    assert signal.getsignal(signal.SIGTERM) is before


def test_many_bench_runs_leave_later_sse_replies_alone(tmp_path, exit_flag, eager_watcher):
    flipped = 0
    for i in range(RUNS):
        sb.run(_server(tmp_path, f"b{i}"), ["widget"], n=2, repeat=1)
        flipped += sse.AppStatus.should_exit
        sse.AppStatus.should_exit = False
    assert flipped == 0, f"{flipped} of {RUNS} bench runs left the process-wide exit flag set"
    sb.run(_server(tmp_path, "last"), ["widget"], n=2, repeat=1)
    assert _initialize(tmp_path) == 200


def test_a_test_that_leaves_the_flag_set_is_the_one_that_fails(tmp_path):
    import os
    import subprocess
    import sys
    from pathlib import Path

    (tmp_path / "test_probe.py").write_text(
        "from sse_starlette import sse\n"
        "def test_leaves_it():\n    sse.AppStatus.should_exit = True\n"
        "def test_after():\n    assert sse.AppStatus.should_exit is False\n"
        "def test_innocent():\n    pass\n", encoding="utf-8")
    here = Path(__file__).parent
    done = subprocess.run(
        [sys.executable, "-m", "pytest", "-p", "conftest", "-p", "no:cacheprovider", "-q", "-rA", str(tmp_path)],
        cwd=str(tmp_path), env={**os.environ, "PYTHONPATH": str(here)}, capture_output=True, text=True, timeout=120)
    assert "ERROR test_probe.py::test_leaves_it" in done.stdout, done.stdout + done.stderr
    assert "PASSED test_probe.py::test_after" in done.stdout and "PASSED test_probe.py::test_innocent" in done.stdout
    assert "3 passed, 1 error" in done.stdout, done.stdout
