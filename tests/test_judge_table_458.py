"""#458: the judge keeps entry text and its key on the address it was given; one table holds Python and Go to it."""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from mcm_engine import ruminate_judge as rj

TABLE = json.loads((Path(__file__).resolve().parents[1] / "hook" / "testdata" / "judge.json").read_text(encoding="utf-8"))
SAID = {True: "yes", False: "no", None: "unclear"}


class Recorder(HTTPServer):
    """An endpoint that keeps every request and answers with what it was told to."""

    def __init__(self, status=200, body=b"", headers=()):
        super().__init__(("127.0.0.1", 0), _Handler)
        self.status, self.body, self.extra, self.seen = status, body, list(headers), []
        threading.Thread(target=self.serve_forever, daemon=True).start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server_port}/v1"

    def stop(self) -> None:
        self.shutdown()
        self.server_close()


class _Handler(BaseHTTPRequestHandler):
    def _any(self):
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        self.server.seen.append({"method": self.command, "path": self.path, "body": raw,
                                 "headers": {k.lower(): v for k, v in self.headers.items()}})
        self.send_response(self.server.status)
        for k, v in self.server.extra:
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(self.server.body)))
        self.end_headers()
        self.wfile.write(self.server.body)

    do_GET = do_POST = _any

    def log_message(self, *args):
        pass


@pytest.fixture
def endpoint():
    made = []

    def make(**kw) -> Recorder:
        made.append(Recorder(**kw))
        return made[-1]
    yield make
    for s in made:
        s.stop()


def env_of(url: str, **more) -> dict:
    return {"MCM_RUMINATE_JUDGE_URL": url, "MCM_RUMINATE_JUDGE_MODEL": "m1", **more}


@pytest.mark.parametrize("row", TABLE["hosts"], ids=lambda r: r["host"] or "empty")
def test_a_host_is_local_by_the_table(row):
    assert rj._is_local(row["host"], set(row["declared"])) is row["local"]


@pytest.mark.parametrize("row", TABLE["replies"], ids=lambda r: repr(r["reply"]))
def test_a_reply_reads_by_the_table(row):
    assert SAID[rj.verdict(row["reply"])] == row["verdict"]


@pytest.mark.parametrize("row", TABLE["bodies"], ids=lambda r: r["body"][:40] or "empty")
def test_an_endpoint_reply_reads_by_the_table(row, endpoint):
    server = endpoint(body=row["body"].encode("utf-8"))
    ask, _ = rj.make_judge("local", env_of(server.url))
    try:
        said = SAID[rj.verdict(ask({"A": 1}))]
    except rj.JudgeError:
        said = "failed"
    assert said == row["verdict"]


@pytest.mark.parametrize("row", TABLE["urls"], ids=lambda r: repr(r["url"]))
def test_an_address_is_read_by_the_table(row):
    try:
        got = rj._address(row["url"])
    except rj.JudgeError:
        got = (None, None)
    assert got == (row["endpoint"], row["host"])


@pytest.mark.parametrize("row", TABLE["numbers"], ids=lambda r: repr(r["text"]))
def test_a_number_setting_is_read_by_the_table(row):
    assert rj._amount(row["text"], -1.0) == (-1.0 if row["value"] is None else row["value"])


def test_the_table_has_both_answers_for_every_question():
    assert {r["host"] is None for r in TABLE["urls"]} == {True, False}
    assert {r["value"] is None for r in TABLE["numbers"]} == {True, False}
    assert {r["local"] for r in TABLE["hosts"]} == {True, False}
    assert {r["verdict"] for r in TABLE["replies"]} == {"yes", "no", "unclear"}
    assert {r["verdict"] for r in TABLE["bodies"]} == {"yes", "no", "unclear", "failed"}


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
def test_a_redirect_is_refused_and_the_second_host_sees_nothing(status, endpoint):
    other = endpoint(body=json.dumps({"choices": [{"message": {"content": "YES"}}]}).encode())
    first = endpoint(status=status, headers=[("Location", other.url.replace("127.0.0.1", "localhost") + "/x")])
    ask, _ = rj.make_judge("local", env_of(first.url, MCM_RUMINATE_JUDGE_KEY="sekrit-key"))
    with pytest.raises(rj.JudgeError) as e:
        ask({"A": 1})
    assert "sekrit-key" not in str(e.value)
    assert len(first.seen) == 1 and other.seen == []


def test_local_does_not_go_through_a_proxy_from_the_environment(endpoint, monkeypatch):
    proxy = endpoint(body=json.dumps({"choices": [{"message": {"content": "YES"}}]}).encode())
    for name in ("http_proxy", "HTTP_PROXY", "all_proxy", "ALL_PROXY"):
        monkeypatch.setenv(name, f"http://127.0.0.1:{proxy.server_port}")
    for name in ("no_proxy", "NO_PROXY"):
        monkeypatch.delenv(name, raising=False)
    ask, _ = rj.make_judge("local", env_of("http://10.255.255.1:9/v1", MCM_RUMINATE_JUDGE_TIMEOUT="0.5"))
    with pytest.raises(rj.JudgeError):
        ask({"A": 1})
    assert proxy.seen == []


def test_an_address_with_no_host_is_refused():
    for mode in ("local", "hosted"):
        with pytest.raises(rj.JudgeError):
            rj.make_judge(mode, env_of("http:///v1"))


def test_a_reply_over_the_limit_is_a_failure(endpoint):
    pad = "x" * (rj.REPLY_MAX + 1)
    server = endpoint(body=json.dumps({"choices": [{"message": {"content": "YES"}}], "pad": pad}).encode())
    ask, _ = rj.make_judge("local", env_of(server.url))
    with pytest.raises(rj.JudgeError):
        ask({"A": 1})
