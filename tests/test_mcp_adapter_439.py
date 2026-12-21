"""#439: `mcm-hook mcp` is the MCP server an agent talks to over stdio; it relays every call to the native API."""
from __future__ import annotations

import json
import os
import queue
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import httpx
import pytest
from starlette.testclient import TestClient

from . import identity_support
from .identity_support import REPO, Served
from .test_native_api_424 import STEPS, _app, _args, _dump, _norm, _note, _server

HOOK = REPO / "hook"
GO = shutil.which("go")
pytestmark = pytest.mark.skipif(GO is None, reason="no Go toolchain; the adapter is not exercised")

REVISIONS = ["2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25"]
NEVER_BLOCKED = "nudges:\n  nudge_escalation_threshold: 10000\n"
PLANTED = "planted-439-do-not-echo"
ACCEPT = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}


@pytest.fixture(scope="module")
def binary(tmp_path_factory):
    out = tmp_path_factory.mktemp("adapter") / ("mcm-hook.exe" if os.name == "nt" else "mcm-hook")
    built = subprocess.run([GO, "build", "-o", str(out), "."], cwd=str(HOOK), capture_output=True, text=True,
                           encoding="utf-8", env={**os.environ, "CGO_ENABLED": "0"})
    assert built.returncode == 0, built.stderr
    return out


def _scratch_env(home: Path) -> dict:
    """An environment with no settings of this machine's in it, and every place a program keeps files under home."""
    for name in ("config", "tmp", "appdata"):
        (home / name).mkdir(parents=True, exist_ok=True)
    keep = {k: v for k, v in os.environ.items() if k.upper() in ("PATH", "SYSTEMROOT", "COMSPEC", "PATHEXT", "WINDIR")}
    return {**keep, "HOME": str(home), "USERPROFILE": str(home), "XDG_CONFIG_HOME": str(home / "config"),
            "APPDATA": str(home / "appdata"), "LOCALAPPDATA": str(home / "appdata"), "TMPDIR": str(home / "tmp"),
            "TMP": str(home / "tmp"), "TEMP": str(home / "tmp")}


class Adapter:
    """`mcm-hook mcp` as an MCP host runs it: a child process, one JSON message a line each way."""

    def __init__(self, binary: Path, home: Path, env: dict, argv: tuple = ("mcp",)):
        self.home = home
        home.mkdir(parents=True, exist_ok=True)
        self.err_path = home / "stderr.log"
        self.err = self.err_path.open("wb")
        self.proc = subprocess.Popen([str(binary), *argv], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=self.err, cwd=str(home), env={**_scratch_env(home), **env}, bufsize=0)
        self.lines: "queue.Queue[bytes | None]" = queue.Queue()
        self.raw: list[bytes] = []
        self.next_id = 0
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self) -> None:
        for line in self.proc.stdout:
            self.raw.append(line)
            self.lines.put(line)
        self.lines.put(None)

    def write(self, data: bytes) -> None:
        self.proc.stdin.write(data)
        self.proc.stdin.flush()

    def send(self, message: dict) -> None:
        self.write(json.dumps(message).encode("utf-8") + b"\n")

    def read(self, timeout: float = 60) -> dict:
        line = self.lines.get(timeout=timeout)
        assert line is not None, f"the adapter closed its output:\n{self.stderr()}"
        return json.loads(line)

    def ask(self, method: str, params: dict | None = None, timeout: float = 60) -> dict:
        self.next_id += 1
        message = {"jsonrpc": "2.0", "id": self.next_id, "method": method}
        if params is not None:
            message["params"] = params
        self.send(message)
        while True:
            reply = self.read(timeout)
            if reply.get("id") == self.next_id:
                return reply

    def start(self, revision: str = "2025-06-18") -> dict:
        reply = self.ask("initialize", {"protocolVersion": revision, "capabilities": {},
                                        "clientInfo": {"name": "test-host", "version": "1"}})
        if "result" in reply:
            self.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        return reply

    def tool(self, name: str, arguments: dict, timeout: float = 120) -> dict:
        reply = self.ask("tools/call", {"name": name, "arguments": arguments}, timeout)
        assert "result" in reply, reply
        return reply["result"]

    def stderr(self) -> str:
        if not self.err.closed:
            self.err.flush()
        return self.err_path.read_text(encoding="utf-8", errors="replace")

    def close(self, timeout: float = 20) -> int:
        if self.proc.poll() is None:
            self.proc.stdin.close()
            try:
                self.proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=20)
                self.err.close()
                raise AssertionError("the adapter did not exit when its input closed")
        self.err.close()
        return self.proc.returncode


class Direct:
    """The server's own MCP endpoint over streamable HTTP, as an agent reaches it without the adapter."""

    def __init__(self, base: str):
        self.http = httpx.Client(base_url=base, timeout=120)
        self.headers = dict(ACCEPT)
        self.next_id = 0

    @staticmethod
    def _message(reply: httpx.Response):
        if "event-stream" in reply.headers.get("content-type", ""):
            for line in reply.text.splitlines():
                if line.startswith("data:"):
                    return json.loads(line[5:])
        return reply.json() if reply.text.strip() else None

    def ask(self, method: str, params: dict | None = None) -> dict:
        self.next_id += 1
        message = {"jsonrpc": "2.0", "id": self.next_id, "method": method}
        if params is not None:
            message["params"] = params
        return self._message(self.http.post("/mcp", headers=self.headers, json=message))

    def start(self, revision: str = "2025-06-18") -> dict:
        self.next_id += 1
        first = self.http.post("/mcp", headers=self.headers, json={
            "jsonrpc": "2.0", "id": self.next_id, "method": "initialize",
            "params": {"protocolVersion": revision, "capabilities": {}, "clientInfo": {"name": "test-host", "version": "1"}}})
        reply = self._message(first)
        if first.headers.get("mcp-session-id"):
            self.headers["Mcp-Session-Id"] = first.headers["mcp-session-id"]
        self.headers["MCP-Protocol-Version"] = reply["result"]["protocolVersion"]
        self.http.post("/mcp", headers=self.headers, json={"jsonrpc": "2.0", "method": "notifications/initialized"})
        return reply

    def tool(self, name: str, arguments: dict) -> dict:
        return self.ask("tools/call", {"name": name, "arguments": arguments})["result"]

    def close(self) -> None:
        self.http.close()


def _plain(tmp: Path, config: str = "", env: dict | None = None) -> Served:
    tmp.mkdir(parents=True, exist_ok=True)
    return Served(tmp, tls=False, config=config, env=env)


def _url(up: Served) -> str:
    return f"http://127.0.0.1:{up.port}"


def _maybe_object(text):
    if isinstance(text, str) and text.lstrip().startswith("{"):
        try:
            parsed = json.loads(text)
        except ValueError:
            return text
        return parsed if isinstance(parsed, dict) else text
    return text


def _shown(result: dict, root: Path) -> dict:
    """What an agent is shown for a call, with what must differ between two stores taken out. A JSON object is
    compared as a value, since the adapter passes the API's own bytes and MCP the tool's."""
    texts = [b.get("text") for b in result.get("content", [])]
    structured = result.get("structuredContent")
    if isinstance(structured, dict) and set(structured) == {"result"}:
        structured = {"result": _maybe_object(structured["result"])}
    return {"isError": bool(result.get("isError")), "kinds": [b.get("type") for b in result.get("content", [])],
            "text": [_norm(_maybe_object(t), root) for t in texts],
            "structured": None if structured is None else _norm(structured, root),
            "keys": sorted(result)}


def _both(direct: Direct, adapter: Adapter, steps):
    seen_d, seen_a = {}, {}
    for name, args in steps:
        via_mcp = direct.tool(name, _args(args, seen_d))
        via_adapter = adapter.tool(name, _args(args, seen_a))
        for seen, result in ((seen_d, via_mcp), (seen_a, via_adapter)):
            if not result.get("isError"):
                _note(seen, name, "".join(b["text"] for b in result["content"]))
        yield name, via_mcp, via_adapter


def test_the_helper_that_compares_two_results_sees_a_difference(tmp_path):
    a = {"content": [{"type": "text", "text": "one"}], "structuredContent": {"result": "one"}, "isError": False}
    assert _shown(a, tmp_path) == _shown(json.loads(json.dumps(a)), tmp_path)
    for other in ({**a, "isError": True}, {**a, "content": [{"type": "text", "text": "two"}]},
                  {**a, "structuredContent": {"result": "two"}}, {k: v for k, v in a.items() if k != "structuredContent"}):
        assert _shown(a, tmp_path) != _shown(other, tmp_path)
    spaced = {"content": [{"type": "text", "text": '{"a": 1, "b": "\\u2014"}'}], "isError": False}
    tight = {"content": [{"type": "text", "text": '{"a":1,"b":"\u2014"}'}], "isError": False}
    assert _shown(spaced, tmp_path) == _shown(tight, tmp_path)


def test_every_capability_gives_the_same_result_through_the_adapter_as_through_direct_mcp(binary, tmp_path):
    with _plain(tmp_path / "a", NEVER_BLOCKED) as over_mcp, _plain(tmp_path / "b", NEVER_BLOCKED) as over_adapter:
        direct = Direct(_url(over_mcp))
        adapter = Adapter(binary, tmp_path / "host", {"MCM_SERVER_URL": _url(over_adapter)})
        direct.start()
        assert "result" in adapter.start(), adapter.stderr()
        listed = {t["name"] for t in adapter.ask("tools/list")["result"]["tools"]}
        assert listed == {n for n, _ in STEPS}, "the table of steps and the adapter's list name the same capabilities"
        asked = wrote = None
        for name, via_mcp, via_adapter in _both(direct, adapter, STEPS):
            assert not via_mcp.get("isError"), (name, via_mcp)
            assert _shown(via_adapter, over_adapter.tmp) == _shown(via_mcp, over_mcp.tmp), name
            if name == "ruminate_questions":
                asked = json.loads(via_adapter["content"][0]["text"])["questions"]
            if name == "ruminate_answers":
                wrote = json.loads(via_adapter["content"][0]["text"])
        assert asked and wrote["written"] >= 1, "the rumination steps asked a real question and wrote a real link"
        assert adapter.close() == 0
        direct.close()
    assert _dump(over_adapter.tmp / "t.db", over_adapter.tmp) == _dump(over_mcp.tmp / "t.db", over_mcp.tmp)


def test_a_session_through_the_adapter_is_nudged_and_blocked_as_one_mcp_session_is(binary, tmp_path):
    steps = [s for s in STEPS if not callable(s[1])]
    with _plain(tmp_path / "a") as over_mcp, _plain(tmp_path / "b") as over_adapter:
        direct = Direct(_url(over_mcp))
        adapter = Adapter(binary, tmp_path / "host", {"MCM_SERVER_URL": _url(over_adapter)})
        direct.start()
        adapter.start()
        errors, nudged = 0, 0
        for name, via_mcp, via_adapter in _both(direct, adapter, steps):
            assert _shown(via_adapter, over_adapter.tmp) == _shown(via_mcp, over_mcp.tmp), name
            errors += bool(via_adapter.get("isError"))
            nudged += "\n\n---\n" in via_adapter["content"][0]["text"]
        assert errors > 5 and nudged >= 1, "the run reached both a nudge and the block that follows ignoring it"
        second = Adapter(binary, tmp_path / "host2", {"MCM_SERVER_URL": _url(over_adapter)})
        second.start()
        assert not second.tool("list_rules", {}).get("isError"), "another adapter process is another session"
        second.close()
        adapter.close()
        direct.close()


@pytest.mark.parametrize("revision", REVISIONS + ["1999-01-01"])
def test_an_agent_is_told_the_same_through_the_adapter_as_by_the_server(binary, tmp_path, revision):
    with _plain(tmp_path / "a") as up:
        direct, adapter = Direct(_url(up)), Adapter(binary, tmp_path / "host", {"MCM_SERVER_URL": _url(up)})
        d, a = direct.start(revision)["result"], adapter.start(revision)["result"]
        assert a["protocolVersion"] == d["protocolVersion"]
        assert a["instructions"] == d["instructions"] and a["instructions"]
        assert a["serverInfo"]["name"] == d["serverInfo"]["name"]
        assert "tools" in a["capabilities"]
        d_tools, a_tools = direct.ask("tools/list")["result"], adapter.ask("tools/list")["result"]
        assert a_tools == d_tools and len(a_tools["tools"]) > 40
        assert {frozenset(t) for t in a_tools["tools"]} == {
            frozenset({"name", "description", "inputSchema", "outputSchema"}), frozenset({"name", "description", "inputSchema"})}
        assert adapter.ask("ping")["result"] == {}
        for method, key in (("resources/list", "resources"), ("prompts/list", "prompts"),
                            ("resources/templates/list", "resourceTemplates")):
            assert adapter.ask(method)["result"] == direct.ask(method)["result"] == {key: []}
        adapter.close()
        direct.close()


def test_the_revisions_served_are_the_ones_the_servers_own_mcp_serves():
    import re

    from mcp.shared.version import SUPPORTED_PROTOCOL_VERSIONS

    source = (HOOK / "adapter.go").read_text(encoding="utf-8")
    listed = re.search(r"var revisions = \[\]string\{([^}]*)\}", source).group(1)
    assert re.findall(r'"([^"]+)"', listed) == sorted(SUPPORTED_PROTOCOL_VERSIONS) == REVISIONS


def _slow_api(wait: float):
    """An API whose calls answer after `wait` seconds, for what the adapter does while it waits."""
    import http.server

    arrived = threading.Event()

    class Slow(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, body: bytes, shape: str = ""):
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            if shape:
                self.send_header("Mcm-Result", shape)
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            self._send(json.dumps({"api": "v1", "capabilities": [], "instructions": "", "server": {"name": "slow"}}).encode())

        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            arrived.set()
            time.sleep(wait)
            self._send(b'{"text": "late"}', "text")

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Slow)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, arrived


def test_the_time_a_call_may_wait_is_the_setting_and_a_bad_one_is_refused(binary, tmp_path):
    server, _ = _slow_api(3)
    url = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        short = Adapter(binary, tmp_path / "short", {"MCM_SERVER_URL": url, "MCM_SERVER_TIMEOUT_S": "0.5"})
        short.start()
        late = short.tool("search", {})
        assert late["isError"] and "MCM_SERVER_TIMEOUT_S" in late["content"][0]["text"]
        short.close()
        patient = Adapter(binary, tmp_path / "long", {"MCM_SERVER_URL": url, "MCM_SERVER_TIMEOUT_S": "60"})
        patient.start()
        assert patient.tool("search", {})["content"][0]["text"] == "late", "the same call under a longer limit is answered"
        patient.close()
        for bad in ("soon", "0", "-1"):
            adapter = Adapter(binary, tmp_path / f"bad{bad}", {"MCM_SERVER_URL": url, "MCM_SERVER_TIMEOUT_S": bad})
            first = adapter.start()
            assert "error" in first and "MCM_SERVER_TIMEOUT_S" in first["error"]["message"], (bad, first)
            adapter.close()
    finally:
        server.shutdown()
        server.server_close()


def test_a_call_the_server_would_not_run_is_an_error_the_agent_can_read(binary, tmp_path):
    with _plain(tmp_path / "a") as up:
        direct, adapter = Direct(_url(up)), Adapter(binary, tmp_path / "host", {"MCM_SERVER_URL": _url(up)})
        direct.start()
        adapter.start()
        unknown = adapter.tool("no_such_tool", {})
        assert _shown(unknown, up.tmp) == _shown(direct.tool("no_such_tool", {}), up.tmp)
        assert unknown["isError"] and unknown["content"][0]["text"] == "Unknown tool: no_such_tool"
        missing = adapter.tool("search", {})
        assert missing["isError"] and direct.tool("search", {})["isError"]
        assert missing["content"][0]["text"].startswith("Error executing tool search: ") and "query" in missing["content"][0]["text"]
        wrong = adapter.tool("search", {"query": "port", "limit": PLANTED})
        assert wrong["isError"] and "limit" in wrong["content"][0]["text"] and PLANTED not in wrong["content"][0]["text"]
        typo = adapter.tool("add_knowledge", {"topic": "t", "summary": "s", "sumary": "typo"})
        assert typo["isError"] and "sumary" in typo["content"][0]["text"], "an argument nobody reads is refused by name"
        assert not direct.tool("add_knowledge", {"topic": "u", "summary": "s", "sumary": "typo"}).get("isError"), \
            "direct MCP drops it silently: the one place the adapter is stricter on purpose"
        absent = adapter.ask("tools/call", {"name": "list_rules"})
        assert not absent["result"].get("isError"), "no arguments member means no arguments"
        adapter.close()
        direct.close()


def test_stdout_carries_protocol_messages_and_nothing_else(binary, tmp_path):
    with _plain(tmp_path / "a") as up:
        adapter = Adapter(binary, tmp_path / "host", {"MCM_SERVER_URL": _url(up)})
        adapter.start()
        adapter.tool("search", {"query": PLANTED})
        adapter.tool("no_such_tool", {})
        adapter.write(b"this is not json\n")
        parse = adapter.read()
        assert parse["error"]["code"] == -32700 and parse["id"] is None
        adapter.write(b"\n   \n")
        adapter.write(b'[{"jsonrpc":"2.0","id":90,"method":"ping"}]\n')
        assert adapter.read()["error"]["code"] == -32600, "a batch is not part of the revisions served"
        adapter.send({"jsonrpc": "2.0", "method": "notifications/unheard-of"})
        adapter.send({"jsonrpc": "2.0", "id": "seven", "method": "ping"})
        assert adapter.read() == {"jsonrpc": "2.0", "id": "seven", "result": {}}, "a text id comes back as it was sent"
        nope = adapter.ask("logging/setLevel", {"level": "debug"})
        assert nope["error"]["code"] == -32601 and "logging/setLevel" in nope["error"]["message"]
        assert adapter.ask("tools/call", {"arguments": {}})["error"]["code"] == -32602
        assert adapter.close() == 0
    assert adapter.raw, "something was written"
    for line in adapter.raw:
        assert line.endswith(b"\n") and line.count(b"\n") == 1
        message = json.loads(line)
        assert message["jsonrpc"] == "2.0" and ("result" in message) != ("error" in message), line[:200]
    assert "relaying to" in adapter.stderr(), "the log is where the adapter says what it is doing"
    assert PLANTED not in adapter.stderr(), "what an agent searched for is not written to the log"


def _children(pid: int) -> list[str]:
    if os.name == "nt":
        ran = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command",
                              f"(Get-CimInstance Win32_Process -Filter 'ParentProcessId={pid}').ProcessId"],
                             capture_output=True, text=True, timeout=120)
        assert ran.returncode == 0, ran.stderr
        return ran.stdout.split()
    return subprocess.run(["pgrep", "-P", str(pid)], capture_output=True, text=True).stdout.split()


def _files(home: Path) -> set:
    return {str(p.relative_to(home)) for p in home.rglob("*") if p.is_file() and p.name != "stderr.log"}


def test_the_adapter_ends_when_its_input_closes_and_leaves_nothing_behind(binary, tmp_path):
    with _plain(tmp_path / "a") as up:
        adapter = Adapter(binary, tmp_path / "host", {"MCM_SERVER_URL": _url(up)})
        adapter.start()
        adapter.tool("search", {"query": "port"})
        assert _children(os.getpid()) != [], "the check for child processes sees one"
        assert _children(adapter.proc.pid) == [], "the adapter starts no process of its own"
        assert adapter.close() == 0
        assert _files(adapter.home) == set(), "no file was left where the adapter keeps its own"
        after = Adapter(binary, tmp_path / "host2", {"MCM_SERVER_URL": _url(up)})
        assert "result" in after.start(), "the server still serves another session"
        after.close()


@pytest.mark.skipif(os.name == "nt", reason="Windows has no SIGTERM to deliver; the host ends the adapter by closing "
                                            "its input, which the test above covers there")
def test_the_adapter_ends_on_sigterm_with_a_call_still_out(binary, tmp_path):
    server, arrived = _slow_api(600)
    try:
        adapter = Adapter(binary, tmp_path / "host", {"MCM_SERVER_URL": f"http://127.0.0.1:{server.server_address[1]}"})
        adapter.start()
        adapter.send({"jsonrpc": "2.0", "id": 50, "method": "tools/call", "params": {"name": "search", "arguments": {}}})
        assert arrived.wait(20), "the call reached the server"
        adapter.proc.send_signal(signal.SIGTERM)
        adapter.proc.wait(timeout=20)
        assert _children(adapter.proc.pid) == [] and _files(adapter.home) == set()
    finally:
        server.shutdown()
        server.server_close()


def test_a_server_with_another_key_is_refused_before_anything_is_sent(binary, tmp_path):
    from mcm_engine import identity

    other = identity.ensure(tmp_path / "other").pin
    (tmp_path / "a").mkdir()
    with Served(tmp_path / "a") as up:
        url, pin = f"https://127.0.0.1:{up.tls_port}", identity.pin(up.identity)
        right = Adapter(binary, tmp_path / "right", {"MCM_SERVER_URL": url, "MCM_SERVER_PIN": pin})
        first = right.start()
        # #438: the pin gets the adapter to the server; it is not a paired client yet, and is told so.
        assert "refused this client (HTTP 401: client_certificate_required)" in first["error"]["message"], first
        right.close()
        for name, env in (("wrong", {"MCM_SERVER_URL": url, "MCM_SERVER_PIN": other}), ("nopin", {"MCM_SERVER_URL": url})):
            adapter = Adapter(binary, tmp_path / name, env)
            first = adapter.start()
            assert "error" in first, (name, first)
            said = first["error"]["message"]
            if name == "wrong":
                assert "server key changed or unknown" in said and "pair" in said
            called = adapter.ask("tools/call", {"name": "search", "arguments": {"query": "wrong-pin-probe"}})
            assert called["result"]["isError"], "a call after a refused start is refused too, not retried in the clear"
            adapter.close()
        log = up.stop()
    assert log.count("GET /api/v1/capabilities") >= 1, "the request under the right pin arrived"
    assert "wrong-pin-probe" not in log and "POST /api/v1/call" not in log
    assert log.count("GET /api/v1/capabilities") == log.count("/api/v1/capabilities"), "nothing arrived in another form"


@pytest.mark.parametrize("env, says", [
    ({"MCM_SERVER_URL": "http://192.0.2.7:8080"}, "this machine"),
    ({"MCM_SERVER_URL": "http://example.invalid:8080"}, "this machine"),
    ({"MCM_SERVER_URL": "ftp://127.0.0.1:8080"}, "http"),
    ({"MCM_SERVER_URL": "https://127.0.0.1:8443", "MCM_SERVER_PIN": "sha256:abc"}, "MCM_SERVER_PIN"),
    ({"MCM_SERVER_URL": "http://127.0.0.1:8080", "MCM_SERVER_PIN": "sha256:" + "a" * 64}, "https"),
    ({"MCM_SERVER_URL": "https://user:pw@127.0.0.1:8443"}, "user"),
    ({}, "MCM_SERVER_URL"),
])
def test_a_setting_the_adapter_cannot_use_is_refused_by_name_and_nothing_is_sent(binary, tmp_path, env, says):
    adapter = Adapter(binary, tmp_path / "host", env)
    first = adapter.start()
    assert "error" in first and says in first["error"]["message"], first
    assert "pw@" not in first["error"]["message"] + adapter.stderr(), "a password in the address is not repeated"
    called = adapter.ask("tools/call", {"name": "search", "arguments": {"query": "x"}})
    assert called["result"]["isError"] and says in called["result"]["content"][0]["text"]
    assert adapter.ask("ping")["result"] == {}, "the adapter still answers, so the host can show the reason"
    assert adapter.close() == 0


def _settings_dir(home: Path) -> Path:
    if sys.platform == "darwin":
        return home / "Library" / "Application Support" / "mcm-hook"
    if os.name == "nt":
        return home / "appdata" / "mcm-hook"
    return home / "config" / "mcm-hook"


def test_the_server_is_named_by_a_settings_file_or_by_the_environment(binary, tmp_path):
    with _plain(tmp_path / "a") as up:
        home = tmp_path / "host"
        _scratch_env(home)
        where = _settings_dir(home)
        where.mkdir(parents=True)
        (where / "server.json").write_text(json.dumps({"url": _url(up)}), encoding="utf-8")
        adapter = Adapter(binary, home, {})
        assert "result" in adapter.start(), adapter.stderr()
        adapter.close()

        named = tmp_path / "named.json"
        named.write_text(json.dumps({"url": _url(up)}), encoding="utf-8")
        (where / "server.json").write_text(json.dumps({"url": "http://127.0.0.1:9"}), encoding="utf-8")
        adapter = Adapter(binary, home, {"MCM_SERVER_FILE": str(named)})
        assert "result" in adapter.start(), "MCM_SERVER_FILE names the file to read"
        adapter.close()
        adapter = Adapter(binary, home, {"MCM_SERVER_URL": _url(up)})
        assert "result" in adapter.start(), "MCM_SERVER_URL is used before any file"
        adapter.close()

        for body, says in (('{"url": "%s", "token": "x"}' % _url(up), "token"), ("{not json", "server.json"),
                           ('["%s"]' % _url(up), "server.json"), ('{"pin": "sha256:%s"}' % ("a" * 64), "url")):
            (where / "server.json").write_text(body, encoding="utf-8")
            adapter = Adapter(binary, home, {})
            first = adapter.start()
            assert "error" in first and says in first["error"]["message"], (body, first)
            adapter.close()
        # #445: while this user's own file cannot be read as settings, nothing else is tried.
        adapter = Adapter(binary, home, {"MCM_SERVER_URL": _url(up)})
        first = adapter.start()
        assert "error" in first and "No server is called" in first["error"]["message"], first
        adapter.close()
        (where / "server.json").unlink()
        adapter = Adapter(binary, home, {"MCM_SERVER_FILE": str(tmp_path / "absent.json")})
        first = adapter.start()
        said = first["error"]["message"]
        assert "absent.json" in said and "MCM_SERVER_FILE" in said, "a file that was named and is not there"
        adapter.close()


def test_a_server_that_stops_is_an_error_per_call_and_is_used_again_when_it_returns(binary, tmp_path, monkeypatch):
    up = _plain(tmp_path / "a").wait()
    adapter = Adapter(binary, tmp_path / "host", {"MCM_SERVER_URL": _url(up), "MCM_SERVER_TIMEOUT_S": "20"})
    try:
        adapter.start()
        assert "port-zero" in adapter.tool("add_knowledge", {"topic": "port-zero", "summary": "Tests bind port zero."})["content"][0]["text"]
        up.stop()
        for _ in range(2):
            down = adapter.tool("search", {"query": "port"})
            assert down["isError"] and "cannot reach" in down["content"][0]["text"] and _url(up) in down["content"][0]["text"]
        listed = adapter.ask("tools/list")
        assert "error" in listed and "cannot reach" in listed["error"]["message"]
        monkeypatch.setattr(identity_support, "free_port", lambda: up.port)
        again = _plain(tmp_path / "a").wait()
        try:
            back = adapter.tool("search", {"query": "port"})
            assert not back.get("isError") and "port-zero" in back["content"][0]["text"], back
            assert len(adapter.ask("tools/list")["result"]["tools"]) > 40
        finally:
            again.stop()
    finally:
        adapter.close()


def test_large_results_and_arguments_cross_unchanged_and_a_body_over_the_limit_is_refused(binary, tmp_path):
    big = "".join(f"line {i:07d} of a long note\n" for i in range(60_000))
    assert len(big) > 1_500_000
    with _plain(tmp_path / "a", env={"MCM_API_BODY_MAX": "4000000"}) as up:
        adapter = Adapter(binary, tmp_path / "host", {"MCM_SERVER_URL": _url(up)})
        adapter.start()
        stored = adapter.tool("add_rule", {"title": "A long rule", "keywords": "long", "content": big})
        assert not stored.get("isError"), stored["content"][0]["text"][:300]
        read = adapter.tool("get_entry", {"entity_type": "rule", "entry_id": 1})
        text = read["content"][0]["text"]
        assert len(text) > 1_048_576 and big.strip() in text, "more than a mebibyte came back whole"
        assert read["structuredContent"] == {"result": text}
        over = adapter.tool("add_rule", {"title": "Too long", "keywords": "long", "content": big * 3})
        assert over["isError"] and "4000000" in over["content"][0]["text"]
        assert "Too long" not in adapter.tool("list_rules", {})["content"][0]["text"], "nothing of it was stored"
        adapter.close()


def test_an_mcp_host_config_that_runs_the_command_works_end_to_end(binary, tmp_path):
    """Scripted with the minimal host above. Not automated: the same entry loaded by Claude Code itself."""
    with _plain(tmp_path / "a") as up:
        project = tmp_path / "project"
        project.mkdir()
        (project / ".mcp.json").write_text(json.dumps({"mcpServers": {"mcm-engine": {
            "command": str(binary), "args": ["mcp"], "env": {"MCM_SERVER_URL": _url(up)}}}}), encoding="utf-8")
        entry = json.loads((project / ".mcp.json").read_text(encoding="utf-8"))["mcpServers"]["mcm-engine"]
        adapter = Adapter(Path(entry["command"]), tmp_path / "host", entry["env"], argv=tuple(entry["args"]))
        assert adapter.start()["result"]["serverInfo"]["name"]
        assert "search" in {t["name"] for t in adapter.ask("tools/list")["result"]["tools"]}
        assert not adapter.tool("session_start", {"workspace": "e2e"}).get("isError")
        assert adapter.close() == 0


def test_the_other_commands_still_read_their_whole_input_and_say_nothing(binary, tmp_path):
    ran = subprocess.run([str(binary), "version"], input=b"", capture_output=True, timeout=30,
                         env=_scratch_env(tmp_path / "h"))
    assert ran.returncode == 0 and ran.stdout.startswith(b"mcm-hook ")
    ran = subprocess.run([str(binary), "no-such-command"], input=b"{}", capture_output=True, timeout=30,
                         env=_scratch_env(tmp_path / "h"))
    assert (ran.returncode, ran.stdout, ran.stderr) == (0, b"", b"")


def test_the_api_tells_the_adapter_what_mcp_tells_an_agent(tmp_path):
    import asyncio

    server, _ = _server(tmp_path)
    client = TestClient(_app(server), base_url="http://127.0.0.1:8080")
    body = client.get("/api/v1/capabilities").json()
    tools = {t.name: t for t in asyncio.run(server.mcp.list_tools())}
    assert body["instructions"] == server.mcp.instructions and body["instructions"]
    assert body["server"] == {"name": server.mcp.name}
    for cap in body["capabilities"]:
        assert cap["result"] == tools[cap["name"]].outputSchema, cap["name"]
    wrapped = {"properties": {"result": {"title": "Result", "type": "string"}}, "required": ["result"], "type": "object"}
    odd = [c["name"] for c in body["capabilities"]
           if c["result"] is not None and {k: v for k, v in c["result"].items() if k != "title"} != wrapped]
    assert odd == [], "a capability whose result is neither undeclared nor one string needs the adapter taught its shape"
    assert {c["name"] for c in body["capabilities"] if c["result"] is None}, "the undeclared kind is exercised too"


def test_a_reply_says_whether_it_is_text_or_an_object(tmp_path):
    server, _ = _server(tmp_path)

    @server.mcp.tool()
    def only_text_439() -> str:
        return json.dumps({"text": "an object that happens to hold one text member"})

    client = TestClient(_app(server), base_url="http://127.0.0.1:8080")
    plain = client.post("/api/v1/call/list_rules", json={})
    assert plain.headers["mcm-result"] == "text" and set(plain.json()) == {"text"}
    survey = client.post("/api/v1/call/ruminate_survey", json={})
    assert survey.headers["mcm-result"] == "object" and "entries" in survey.json()
    odd = client.post("/api/v1/call/only_text_439", json={})
    assert odd.headers["mcm-result"] == "object" and set(odd.json()) == {"text"}
    assert "mcm-result" not in client.post("/api/v1/call/no_such", json={}).headers
