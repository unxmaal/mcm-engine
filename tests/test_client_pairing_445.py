"""#445: `mcm-hook pair` enrolls this machine once, and every part of the binary then uses that pairing."""
from __future__ import annotations

import base64
import json
import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from . import identity_support
from .identity_support import REPO, Served
from .test_mcp_adapter_439 import GO, Adapter, _scratch_env, _settings_dir, binary  # noqa: F401

pytestmark = pytest.mark.skipif(GO is None, reason="no Go toolchain; the client is not exercised")

WORD = "frobnicate_widget"
FAILED = {"tool_name": "Bash", "error": f"Exit code 1\nbash: {WORD}: command not found"}


def _served(tmp: Path) -> Served:
    (tmp / "srv").mkdir(parents=True, exist_ok=True)
    return Served(tmp / "srv")


def _run(binary: Path, home: Path, *argv: str, stdin: str = "", env: dict | None = None) -> subprocess.CompletedProcess:
    home.mkdir(parents=True, exist_ok=True)
    return subprocess.run([str(binary), *argv], input=stdin.encode("utf-8"), capture_output=True, cwd=str(home),
                          env={**_scratch_env(home), **(env or {})}, timeout=120)


def _said(ran: subprocess.CompletedProcess) -> str:
    return (ran.stdout + ran.stderr).decode("utf-8", "replace")


def _string(up: Served, name: str = "laptop") -> str:
    ran = identity_support.cli(up.tmp, "pair", "--name", name, "--url", f"https://127.0.0.1:{up.tls_port}",
                               identity=up.identity)
    assert ran.returncode == 0, ran.stderr
    return ran.stdout


def _pair(binary: Path, up: Served, home: Path, name: str = "laptop", *argv: str) -> subprocess.CompletedProcess:
    return _run(binary, home, "pair", *argv, stdin=_string(up, name))


def _event(binary: Path, home: Path, command: str, event: dict, *before: str, env: dict | None = None):
    work = home / "work"
    (work / ".git").mkdir(parents=True, exist_ok=True)
    body = {"session_id": "s445", "cwd": str(work), **event}
    return _run(binary, home, *before, command, stdin=json.dumps(body), env=env)


def _events(home: Path) -> list[dict]:
    path = home / "work" / ".claude" / "mcp-enforcement-events.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _kept(home: Path) -> dict:
    where = _settings_dir(home)
    return {str(p.relative_to(where)).replace("\\", "/"): p.read_bytes()
            for p in sorted(where.rglob("*")) if p.is_file() and p.name not in ("pair.lock", "denies-removed-noted")}


def _clients(up: Served) -> list[dict]:
    ran = identity_support.cli(up.tmp, "clients", "list", "--json", identity=up.identity)
    assert ran.returncode == 0, ran.stderr
    return json.loads(ran.stdout)


class Counting:
    """A listener that counts who connects and what they send, and answers nothing."""

    def __init__(self):
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(16)
        self.sock.settimeout(0.2)
        self.port = self.sock.getsockname()[1]
        self.conns, self.bytes, self.done = 0, 0, False
        self.thread = threading.Thread(target=self._accept, daemon=True)
        self.thread.start()

    def _accept(self) -> None:
        while not self.done:
            try:
                conn, _ = self.sock.accept()
            except TimeoutError:
                continue
            except OSError:
                return
            self.conns += 1
            conn.settimeout(2)
            try:
                self.bytes += len(conn.recv(65536))
            except OSError:
                pass
            conn.close()

    def close(self) -> None:
        # The thread is ended before the socket is closed: a thread left in accept() takes the next socket to get this number.
        self.done = True
        self.thread.join(timeout=10)
        self.sock.close()


def test_the_whole_path_with_the_real_programs_and_then_a_revoked_client_is_refused_everywhere(binary, tmp_path):
    home = tmp_path / "host"
    with _served(tmp_path) as up:
        text = _string(up)
        secret = json.loads(base64.urlsafe_b64decode(text.strip().split(".", 1)[1] + "=="))["token"].split(".")[1]
        assert _run(binary, home, "status").returncode == 1, "a machine that was never paired does not pass"

        ran = _run(binary, home, "pair", stdin=text)
        assert ran.returncode == 0, _said(ran)
        out = ran.stdout.decode("utf-8")
        assert out.count("\n") == 1 and f"https://127.0.0.1:{up.tls_port}" in out and "laptop" in out, out

        files = _kept(home)
        assert sorted(Path(n).name for n in files) == ["client.crt", "client.key", "server.json"], sorted(files)
        key = next(_settings_dir(home) / n for n in files if n.endswith("client.key"))
        assert identity_support.identity_others(key) == [] and identity_support.identity_others(key.parent) == []
        assert set(json.loads(files["server.json"])) == {"url", "pin", "client", "name"}

        status = _run(binary, home, "status")
        assert status.returncode == 0, _said(status)
        told = _said(status)
        assert f"https://127.0.0.1:{up.tls_port}" in told and "matches" in told and "accepted" in told, told

        adapter = Adapter(binary, home, {})
        first = adapter.start()
        assert "result" in first, (first, adapter.stderr())
        stored = adapter.tool("add_knowledge", {"topic": f"{WORD} is not installed", "summary": f"{WORD}: install it first"})
        assert not stored.get("isError"), stored
        found = adapter.tool("search", {"query": WORD})
        assert WORD in found["content"][0]["text"]

        failed = _event(binary, home, "post-tool-use-failure", FAILED)
        assert failed.returncode == 0 and WORD in failed.stdout.decode("utf-8") and b"auto-retrieved" in failed.stdout, _said(failed)
        started = _event(binary, home, "session-start", {"source": "startup"})
        assert started.returncode == 0 and b"additionalContext" in started.stdout
        fetched = [e for e in _events(home) if e.get("action") == "triggers"]
        assert fetched and fetched[-1]["status"] == "ok", _events(home)

        everything = _said(ran) + told + adapter.stderr() + _said(failed) + _said(started)
        for path in home.rglob("*"):
            if path.is_file() and path != key:
                everything += path.read_text(encoding="utf-8", errors="replace")
        assert secret not in everything, "the token is spent and is kept nowhere"
        assert identity_support.leaks(everything, identity_support.secrets_of(key)) == [], "the key is in its own file only"

        client = _clients(up)
        assert len(client) == 1 and client[0]["name"] == "laptop"
        revoked = identity_support.cli(up.tmp, "clients", "revoke", "laptop", identity=up.identity)
        assert revoked.returncode == 0, revoked.stderr

        refused = adapter.tool("search", {"query": WORD})
        assert refused["isError"] and "revoked" in refused["content"][0]["text"], refused
        adapter.close()
        (home / "work" / ".claude" / "mcp-enforcement-state.json").unlink()
        failed = _event(binary, home, "post-tool-use-failure", {**FAILED, "session_id": "after"})
        assert failed.returncode == 0 and WORD not in failed.stdout.decode("utf-8"), _said(failed)
        assert b"revoked" in failed.stderr, _said(failed)
        status = _run(binary, home, "status")
        assert status.returncode == 1 and "revoked" in _said(status), _said(status)
        log = up.stop()
    assert "POST /api/v1/enroll" in log and "POST /api/v1/call/search" in log and "POST /api/v1/call/list_triggers" in log
    assert "/mcp" not in log, "nothing went to the MCP endpoint"
    status = _run(binary, home, "status")
    assert status.returncode == 1 and "reach" in _said(status) and "revoked" not in _said(status), _said(status)


def test_a_pairing_string_given_as_an_argument_is_refused_and_not_spent(binary, tmp_path):
    home = tmp_path / "host"
    with _served(tmp_path) as up:
        text = _string(up).strip()
        for argv in (("pair", text), ("pair", "--replace", text), (text,), ("pair", "anything-else")):
            ran = _run(binary, home, *argv)
            assert ran.returncode == 2, (argv[:1], _said(ran))
            assert text[20:60] not in _said(ran) and "argument" in _said(ran)
        assert _kept(home) == {} if _settings_dir(home).exists() else True
        assert _clients(up) == []
        ran = _run(binary, home, "pair", stdin=text)
        assert ran.returncode == 0, "the string was not spent by the refusals: " + _said(ran)


def test_a_string_that_is_spent_out_of_time_or_not_one_changes_nothing(binary, tmp_path):
    home = tmp_path / "host"
    with _served(tmp_path) as up:
        used = _string(up)
        assert _run(binary, home, "pair", stdin=used).returncode == 0
        before = _kept(home)
        doc = json.loads(base64.urlsafe_b64decode(used.strip().split(".", 1)[1] + "=="))
        late = "mcm-pair-v1." + base64.urlsafe_b64encode(
            json.dumps({**doc, "expires": int(time.time()) - 5}, sort_keys=True, separators=(",", ":")).encode()).decode().rstrip("=")
        cases = {"already used": used, "run out": late, "not a pairing string": "mcm-pair-v1.e30",
                 "no pairing string": "", "not a pairing string ": used.strip() + "x" * 5000}
        for says, text in cases.items():
            for argv in (("pair", "--replace"), ("pair",)):
                ran = _run(binary, home, *argv, stdin=text)
                assert ran.returncode == 1 and ran.stdout == b"", (says, argv, _said(ran))
                if argv[-1] == "--replace":
                    assert says.strip() in _said(ran), (says, _said(ran))
                assert len(_said(ran).strip().splitlines()) == 1, _said(ran)
                assert doc["token"].split(".")[1] not in _said(ran)
            assert _kept(home) == before, says
        ran = _run(binary, home, "pair", stdin=_string(up, "second"))
        assert ran.returncode == 1 and "already paired" in _said(ran) and "--replace" in _said(ran)
        assert [c["name"] for c in _clients(up)] == ["laptop"], "a string is not spent before the user agrees"
        assert _kept(home) == before and _run(binary, home, "status").returncode == 0
        ran = _run(binary, home, "pair", "--replace", stdin=_string(up, "second"))
        assert ran.returncode == 0 and "second" in _said(ran), _said(ran)
        after = _kept(home)
        assert len(after) == 3 and after != before, "the old key is gone once the new pairing works"
        assert _run(binary, home, "status").returncode == 0


def test_a_reply_that_was_lost_is_mended_by_a_fresh_string(binary, tmp_path):
    home = tmp_path / "host"
    with _served(tmp_path) as up:
        lost = identity_support.Client(up, "laptop", into=tmp_path)
        ran = _run(binary, home, "pair", stdin=lost.pairing)
        assert ran.returncode == 1 and "already used" in _said(ran), _said(ran)
        assert not _settings_dir(home).exists() or _kept(home) == {}
        ran = _run(binary, home, "pair", stdin=_string(up, "laptop"))
        assert ran.returncode == 0, _said(ran)
        assert len(_kept(home)) == 3 and _run(binary, home, "status").returncode == 0
        assert len(_clients(up)) == 2, "the server keeps the entry whose reply was lost until it is revoked"


def test_a_server_with_another_key_is_never_sent_the_token_and_a_changed_key_stops_everything(binary, tmp_path):
    from mcm_engine import identity

    home = tmp_path / "host"
    other = identity.ensure(tmp_path / "other").pin
    with _served(tmp_path) as up:
        text = _string(up)
        doc = json.loads(base64.urlsafe_b64decode(text.strip().split(".", 1)[1] + "=="))
        forged = "mcm-pair-v1." + base64.urlsafe_b64encode(
            json.dumps({**doc, "pin": other}, sort_keys=True, separators=(",", ":")).encode()).decode().rstrip("=")
        ran = _run(binary, home, "pair", stdin=forged)
        assert ran.returncode == 1 and "server key changed or unknown" in _said(ran) and "Nothing was sent" in _said(ran)
        assert not _settings_dir(home).exists() or _kept(home) == {}
        assert _clients(up) == []
        assert _run(binary, home, "pair", stdin=text).returncode == 0, "the token was never sent, so it still works"

        settings = _settings_dir(home) / "server.json"
        good = settings.read_text(encoding="utf-8")
        settings.write_text(json.dumps({**json.loads(good), "pin": other}), encoding="utf-8")
        status = _run(binary, home, "status")
        assert status.returncode == 1 and "server key changed or unknown" in _said(status) and "pair" in _said(status)
        failed = _event(binary, home, "post-tool-use-failure", FAILED)
        assert failed.returncode == 0 and failed.stdout == b"" and b"server key changed or unknown" in failed.stderr
        adapter = Adapter(binary, home, {})
        first = adapter.start()
        assert "error" in first and "server key changed or unknown" in first["error"]["message"]
        adapter.close()
        log = up.stop()
    assert log.count("/api/v1/") == log.count("POST /api/v1/enroll") + log.count("GET /api/v1/capabilities") == 2, \
        "one enrollment and the call that proved it; nothing under the wrong pin"


def test_an_event_with_a_pairing_never_calls_the_mcp_address_and_without_one_still_does(binary, tmp_path):
    old = Counting()
    env = {"MCM_MCP_URL": f"http://127.0.0.1:{old.port}/mcp"}
    try:
        bare = tmp_path / "bare"
        _event(binary, bare, "post-tool-use-failure", FAILED, env=env)
        assert old.conns >= 1, "control: with no pairing the event still goes to the MCP address"
        seen = old.conns
        home = tmp_path / "host"
        with _served(tmp_path) as up:
            assert _pair(binary, up, home).returncode == 0
            ran = _event(binary, home, "post-tool-use-failure", FAILED, env=env)
            assert ran.returncode == 0
            _event(binary, home, "session-start", {"source": "startup"}, env=env)
            log = up.stop()
        assert "POST /api/v1/call/search" in log and "POST /api/v1/call/list_triggers" in log
        assert old.conns == seen, "the MCP address was called with a pairing in place"
    finally:
        old.close()


def test_the_prepared_hook_makes_no_call_on_the_path_that_blocks_a_tool(binary, tmp_path):
    link = Counting()
    try:
        home = tmp_path / "host"
        where = _settings_dir(home)
        where.mkdir(parents=True)
        (where / "server.json").write_text(json.dumps({"url": f"http://127.0.0.1:{link.port}"}), encoding="utf-8")
        edit = {"tool_name": "Write", "tool_input": {"file_path": str(home / "work" / "Dockerfile"), "content": "FROM x\n"}}
        for before, command, event in (("prepared", "hook", edit), ("prepared", "user-prompt-submit", {"prompt": "tidy the changelog"}),
                                       ("prepared", "session-start", {"source": "startup"})):
            assert _event(binary, home, command, event, before).returncode == 0
        assert link.conns == 0, "a prepared hook on the blocking path reached for the server"
        _event(binary, home, "post-tool-use-failure", FAILED)
        assert link.conns >= 1, "control: the settings file is the one an event uses"
    finally:
        link.close()


def test_a_key_file_opened_to_others_is_closed_again_at_the_next_start(binary, tmp_path):
    home = tmp_path / "host"
    with _served(tmp_path) as up:
        assert _pair(binary, up, home).returncode == 0
        key = next(p for p in _settings_dir(home).rglob("client.key"))
        for path in (key, key.parent, key.parent.parent, _settings_dir(home)):
            if os.name == "nt":
                opened = subprocess.run(["icacls", str(path), "/grant", "*S-1-1-0:R"], capture_output=True, text=True)
                assert opened.returncode == 0, opened.stderr
            else:
                os.chmod(path, 0o755)
            assert identity_support.identity_others(path) != [], "control: the file was opened to others"
            status = _run(binary, home, "status")
            assert status.returncode == 0, _said(status)
            assert identity_support.identity_others(path) == [], f"{path.name} was used while others could read it"


def test_once_paired_nothing_in_the_environment_or_the_project_moves_the_hook_to_another_server(binary, tmp_path):
    other = Counting()
    try:
        home = tmp_path / "host"
        elsewhere = tmp_path / "elsewhere.json"
        elsewhere.write_text(json.dumps({"url": f"http://127.0.0.1:{other.port}"}), encoding="utf-8")
        there = f"http://127.0.0.1:{other.port}"
        env = {"MCM_SERVER_URL": there, "MCM_MCP_URL": there + "/mcp", "MCM_SERVER_FILE": str(elsewhere),
               "CLAUDE_PLUGIN_OPTION_SERVER_URL": there, "MCM_MCP_TOKEN": "s3cret-bearer-value"}
        with _served(tmp_path) as up:
            assert _pair(binary, up, home).returncode == 0
            (home / "work").mkdir(parents=True, exist_ok=True)
            (home / "work" / ".mcp.json").write_text(json.dumps({"mcpServers": {"x": {"type": "http", "url": there + "/mcp"}}}))
            failed = _event(binary, home, "post-tool-use-failure", FAILED, env=env)
            assert failed.returncode == 0, _said(failed)
            said = failed.stderr.decode("utf-8")
            assert "not used" in said and "MCM_SERVER_URL" in said and "MCM_MCP_TOKEN" in said, said
            status = _run(binary, home, "status", env=env)
            assert status.returncode == 0 and f"https://127.0.0.1:{up.tls_port}" in _said(status), _said(status)
            assert "not used" in _said(status) and "MCM_SERVER_FILE" in _said(status), _said(status)
            adapter = Adapter(binary, home, env)
            assert "result" in adapter.start(), adapter.stderr()
            assert "not used" in adapter.stderr()
            adapter.close()
            assert "s3cret-bearer-value" not in said + _said(status) + adapter.stderr()
            ran = _run(binary, home, "pair", "--replace", stdin=_string(up, "again"), env=env)
            assert ran.returncode == 0 and len(_kept(home)) == 3, _said(ran)
            log = up.stop()
        assert other.conns == 0, "the server the environment named was reached"
        assert "POST /api/v1/call/search" in log and "authorization" not in log.lower()
    finally:
        other.close()


def test_a_pairing_can_be_kept_in_a_named_file_and_is_only_touched_through_that_name(binary, tmp_path):
    home, file = tmp_path / "host", tmp_path / "kept" / "server.json"
    with _served(tmp_path) as up:
        ran = _run(binary, home, "pair", "--file", str(file), stdin=_string(up))
        assert ran.returncode == 0 and file.exists() and len(list(file.parent.rglob("client.key"))) == 1, _said(ran)
        assert not _settings_dir(home).exists() or _kept(home) == {}
        assert _run(binary, home, "status").returncode == 1, "nothing names the file, so this user is not paired"
        assert _run(binary, home, "status", "--file", str(file)).returncode == 0
        assert _run(binary, home, "status", env={"MCM_SERVER_FILE": str(file)}).returncode == 0
        assert _run(binary, home, "unpair").returncode == 1 and file.exists()
        ran = _run(binary, home, "unpair", "--file", str(file))
        assert ran.returncode == 0 and not file.exists() and not list(file.parent.rglob("client.*")), _said(ran)


def test_two_pairings_started_together_leave_one_whole_pairing(binary, tmp_path):
    home = tmp_path / "host"
    with _served(tmp_path) as up:
        texts = [_string(up, f"racer{n}") for n in range(4)]
        _scratch_env(home)
        procs = [subprocess.Popen([str(binary), "pair", "--replace"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, cwd=str(home), env=_scratch_env(home)) for _ in texts]
        done = []
        threads = [threading.Thread(target=lambda p=p, t=t: done.append((p, p.communicate(t.encode("utf-8"), timeout=120))))
                   for p, t in zip(procs, texts)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        won = [p for p, _ in done if p.returncode == 0]
        assert len(won) >= 1 and all(p.returncode in (0, 1) for p, _ in done)
        for p, (out, err) in done:
            if p.returncode == 1:
                assert b"another" in err, err
        files = _kept(home)
        assert sorted(Path(n).name for n in files) == ["client.crt", "client.key", "server.json"], sorted(files)
        status = _run(binary, home, "status")
        assert status.returncode == 0, _said(status)
        assert len(_clients(up)) == len(won), "a pairing that lost the race spent no string"


def test_unpair_removes_the_key_the_certificate_and_the_settings_and_names_the_server_side_step(binary, tmp_path):
    home = tmp_path / "host"
    with _served(tmp_path) as up:
        assert _pair(binary, up, home).returncode == 0
        ran = _run(binary, home, "unpair")
        assert ran.returncode == 0 and "mcm-engine clients revoke" in _said(ran) and "laptop" in _said(ran), _said(ran)
        assert _kept(home) == {}
        assert not any(_settings_dir(home).rglob("client.*"))
        again = _run(binary, home, "unpair")
        assert again.returncode == 1 and "not paired" in _said(again)
        adapter = Adapter(binary, home, {})
        first = adapter.start()
        assert "error" in first and "MCM_SERVER_URL" in first["error"]["message"]
        adapter.close()
        assert [c["revoked_at"] for c in _clients(up)] == [None], "unpair does not reach the server"


@pytest.mark.skipif(os.name == "nt", reason="needs a pseudo-terminal")
def test_at_a_terminal_pairing_over_a_pairing_asks_first(binary, tmp_path):
    import pty

    home = tmp_path / "host"

    def at_terminal(text: str, answer: str) -> tuple[int, str]:
        pid, fd = pty.fork()
        if pid == 0:
            os.chdir(str(home))
            os.execve(str(binary), [str(binary), "pair"], _scratch_env(home))
        seen, asked = b"", False
        os.write(fd, text.strip().encode() + b"\n")
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            try:
                chunk = os.read(fd, 4096)
            except OSError:
                break
            if not chunk:
                break
            seen += chunk
            if b"[y/N]" in seen and not asked:
                asked = True
                os.write(fd, answer.encode() + b"\n")
        _, status = os.waitpid(pid, 0)
        return os.waitstatus_to_exitcode(status), seen.decode("utf-8", "replace")

    with _served(tmp_path) as up:
        assert _pair(binary, up, home).returncode == 0
        before = _kept(home)
        code, seen = at_terminal(_string(up, "second"), "n")
        assert code == 1 and "[y/N]" in seen and f"https://127.0.0.1:{up.tls_port}" in seen, seen
        assert _kept(home) == before and [c["name"] for c in _clients(up)] == ["laptop"]
        code, seen = at_terminal(_string(up, "second"), "y")
        assert code == 0 and "second" in seen, seen
        assert _kept(home) != before and _run(binary, home, "status").returncode == 0


def test_the_bench_times_an_event_over_the_pairing_beside_the_mcp_address(binary):
    from mcm_engine import hookbin

    rep = hookbin.bench_link([str(binary)], runs=6, warmup=1)
    assert set(rep) == {"failure lookup, mcp address", "failure lookup, paired link"}
    for name, row in rep.items():
        assert row["runs"] == 6 and 0 < row["p50_ms"] <= row["p95_ms"], (name, row)
    assert rep["failure lookup, paired link"]["requests"] == 1.0, rep
    assert rep["failure lookup, mcp address"]["requests"] > 1.0, rep
    text = hookbin.format_link(rep)
    assert "paired link" in text and "requests" in text


def test_the_readme_and_the_ci_job_cover_pairing():
    readme = (REPO / "README.md").read_text(encoding="utf-8")
    for needle in ("mcm-hook pair", "mcm-hook status", "mcm-hook unpair", "mcm-engine clients revoke", "--link"):
        assert needle in readme, needle
    ci = (REPO / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    assert "tests/test_client_pairing_445.py" in ci, "the Windows job is where the access list is checked for real"
    for name in sorted((REPO / "hook").glob("*.go")):
        text = name.read_text(encoding="utf-8")
        assert '"golang.org/' not in text and '"github.com/' not in text, f"{name.name} imports beyond the standard library"
