"""#463: local is a rule about the address connected to, a key crosses plain http to this machine only, and a reply
that cannot be read is a failed answer. The Go judge is held to the same table (hook/testdata/judge.json)."""
from __future__ import annotations

import http.client
import json
import socket
import threading

import pytest

from mcm_engine import ruminate_judge as rj

from .test_judge_table_458 import SAID, TABLE, Recorder, endpoint, env_of  # noqa: F401

YES = json.dumps({"choices": [{"message": {"content": "YES"}}]}).encode()
KEY = "sk-planted-463-KEY"


def env_for(row: dict) -> dict:
    env = env_of(row["url"], MCM_RUMINATE_JUDGE_LOCAL_HOSTS=row["declared"])
    if row["key"]:
        env["MCM_RUMINATE_JUDGE_KEY"] = KEY
    if row["plain"]:
        env["MCM_RUMINATE_JUDGE_KEY_PLAIN_HTTP"] = "1"
    return env


@pytest.fixture
def wired(monkeypatch, endpoint):
    """A resolver that knows only what it is told and a dialer that records each address and lands on a recorder."""
    class Wires:
        names: dict = {}
        asked: list = []
        dialed: list = []
        server = endpoint(body=YES)

    def resolve(host, port):
        Wires.asked.append(host)
        if host not in Wires.names:
            raise socket.gaierror("no such host")
        return list(Wires.names[host])

    def connect(ip, port, timeout):
        Wires.dialed.append(ip)
        return socket.create_connection(("127.0.0.1", Wires.server.server_port), timeout)
    Wires.names, Wires.asked, Wires.dialed = {}, [], []
    monkeypatch.setattr(rj, "_resolve", resolve)
    monkeypatch.setattr(rj, "_connect", connect)
    return Wires


def row_id(row: dict) -> str:
    return f"{row['mode']} {row['url']} {row['why'] or 'ok'} {'key' if row['key'] else ''}{'+plain' if row['plain'] else ''} {row['declared'].strip()[:12]}"


@pytest.mark.parametrize("row", TABLE["dials"], ids=row_id)
def test_where_a_judge_is_dialled_is_by_the_table(row, wired, capsys):
    wired.names = row["resolves"]
    if row["why"]:
        with pytest.raises(rj.Refused) as e:
            rj.make_judge(row["mode"], env_for(row))
        assert e.value.why == row["why"] and KEY not in str(e.value)
        assert wired.dialed == [] and wired.server.seen == []
        return
    plan = rj.plan(row["mode"], env_for(row))
    assert (plan["dial"], plan["noted"]) == (row["dial"], row["noted"])
    ask, _ = rj.make_judge(row["mode"], env_for(row))
    said = capsys.readouterr().err
    assert ("MCM_RUMINATE_JUDGE_LOCAL_HOSTS" in said) is row["noted"] and KEY not in said
    if row["dial"] is None or row["url"].lower().startswith("https"):
        return
    assert ask({"A": 1}) == "YES"
    assert wired.dialed == row["dial"][:1]
    seen = wired.server.seen[0]
    assert seen["headers"]["host"].lower() == row["url"].split("/")[2].lower()
    assert seen["headers"].get("authorization") == (f"Bearer {KEY}" if row["key"] else None)


def test_a_name_that_was_local_when_checked_and_is_not_when_dialled_is_sent_nothing(wired):
    wired.names = {"judge.lan": ["192.168.1.7"]}
    ask, _ = rj.make_judge("local", env_of("http://judge.lan:8080/v1"))
    wired.names = {"judge.lan": ["203.0.113.9"]}
    with pytest.raises(rj.Refused) as e:
        ask({"PROBLEM": "entry text"})
    assert e.value.why == "not_local" and "203.0.113.9" in str(e.value)
    assert wired.dialed == [] and wired.server.seen == []
    wired.names = {"judge.lan": ["203.0.113.9", "192.168.1.7"]}
    assert ask({"A": 1}) == "YES" and wired.dialed == ["192.168.1.7"]


def test_a_key_is_not_sent_in_clear_to_a_name_that_moved_off_this_machine(wired):
    wired.names = {"gateway.lan": ["127.0.0.1"]}
    ask, _ = rj.make_judge("local", env_of("http://gateway.lan:4000/v1", MCM_RUMINATE_JUDGE_KEY=KEY))
    wired.names = {"gateway.lan": ["192.168.1.4"]}
    with pytest.raises(rj.Refused) as e:
        ask({"A": 1})
    assert e.value.why == "key_plain" and KEY not in str(e.value)
    assert wired.dialed == [] and wired.server.seen == []


def test_the_refusal_of_a_key_over_plain_http_names_every_way_out(wired):
    with pytest.raises(rj.Refused) as e:
        rj.make_judge("local", env_of("http://192.168.1.20:4000/v1", MCM_RUMINATE_JUDGE_KEY=KEY))
    text = str(e.value)
    assert "https" in text and "MCM_RUMINATE_JUDGE_KEY_PLAIN_HTTP" in text and "MCM_RUMINATE_JUDGE_KEY" in text and KEY not in text


def test_the_second_address_is_tried_when_the_first_does_not_answer(wired, monkeypatch):
    wired.names = {"two.lan": ["10.0.0.1", "10.0.0.2"]}
    real = rj._connect

    def connect(ip, port, timeout):
        if ip == "10.0.0.1":
            wired.dialed.append(ip)
            raise ConnectionRefusedError("down")
        return real(ip, port, timeout)
    monkeypatch.setattr(rj, "_connect", connect)
    ask, _ = rj.make_judge("local", env_of("http://two.lan/v1"))
    assert ask({"A": 1}) == "YES" and wired.dialed == ["10.0.0.1", "10.0.0.2"]


def test_the_real_resolver_and_dialer_reach_a_judge_on_this_machine(endpoint):
    server = endpoint(body=YES)
    ask, _ = rj.make_judge("local", env_of(f"http://localhost:{server.server_port}/v1", MCM_RUMINATE_JUDGE_KEY=KEY))
    assert ask({"A": 1}) == "YES" and server.seen[0]["headers"]["authorization"] == f"Bearer {KEY}"


@pytest.mark.parametrize("body", [
    b'{"choices":[{"message":{"content":"YES"}}],"x":' + b"[" * 5000 + b"]" * 5000 + b"}",
    b"[" * 200000,
    b'{"choices":' + b"[" * 200000,
    b'{"choices":[{"message":{"content":"YES"}}],"x":' + b'{"a":' * 20000 + b"1" + b"}" * 20000 + b"}",
], ids=["deep list", "open lists", "open in choices", "deep object"])
def test_a_deeply_nested_reply_is_a_failed_answer_not_a_crash(body, endpoint):
    server = endpoint(body=body)
    ask, _ = rj.make_judge("local", env_of(server.url))
    with pytest.raises(rj.JudgeError):
        ask({"A": 1})


class _Raw(threading.Thread):
    """A listener that answers every connection with the same bytes, whatever was asked."""

    def __init__(self, reply: bytes):
        super().__init__(daemon=True)
        self.reply, self.sock = reply, socket.create_server(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]
        self.start()

    def run(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            with conn:
                conn.settimeout(5)
                try:
                    conn.recv(65536)
                    conn.sendall(self.reply)
                except OSError:
                    pass


@pytest.mark.parametrize("reply", [
    b"NOT HTTP AT ALL\r\n\r\n",
    b"HTTP/1.1 200 OK\r\nContent-Length: 500\r\n\r\n{\"choices\"",
    b"HTTP/1.1 200 OK\r\n" + b"X: " + b"a" * 70000 + b"\r\n\r\n",
    b"HTTP/1.1 200 OK\r\n" + b"".join(b"H%d: 1\r\n" % i for i in range(300)) + b"\r\n{}",
    b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\nzz\r\n",
    b"",
], ids=["no status line", "short body", "long header", "many headers", "bad chunk", "nothing"])
def test_a_reply_that_is_not_http_is_a_failed_answer_not_a_crash(reply):
    server = _Raw(reply)
    try:
        ask, _ = rj.make_judge("local", env_of(f"http://127.0.0.1:{server.port}/v1", MCM_RUMINATE_JUDGE_TIMEOUT="5"))
        with pytest.raises(rj.JudgeError):
            ask({"A": 1})
    finally:
        server.sock.close()


def test_every_error_the_http_client_can_raise_is_a_failure(monkeypatch, endpoint):
    server = endpoint(body=YES)
    ask, _ = rj.make_judge("local", env_of(server.url))

    def broken(*a, **k):
        raise http.client.IncompleteRead(b"")
    monkeypatch.setattr(rj, "_connect", broken)
    with pytest.raises(rj.JudgeError):
        ask({"A": 1})


@pytest.mark.gauntlet("nothing-and-failed-return-the-same-value", site="src/mcm_engine/ruminate_judge.py:_candidates:except")
@pytest.mark.gauntlet("nothing-and-failed-return-the-same-value", site="src/mcm_engine/ruminate_judge.py:_route:none-message")
@pytest.mark.parametrize("answer", [OSError("resolver down"), UnicodeError("label too long"), [], ["junk"]],
                         ids=["resolver failed", "name cannot be encoded", "no addresses", "no address that is one"])
def test_a_lookup_that_failed_and_one_that_found_nothing_both_refuse_and_neither_is_dialled(answer, wired, monkeypatch):
    def resolve(host, port):
        if isinstance(answer, Exception):
            raise answer
        return answer
    monkeypatch.setattr(rj, "_resolve", resolve)
    for mode, key in (("local", ""), ("local", KEY), ("hosted", KEY)):
        with pytest.raises(rj.Refused) as e:
            rj.make_judge(mode, env_of("http://judge.lan/v1", MCM_RUMINATE_JUDGE_KEY=key))
        assert e.value.why == "unresolved" and "no address" in str(e.value)
    assert wired.dialed == [] and wired.server.seen == []
