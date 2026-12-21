"""#419, the client half: `mcm-hook ruminate` through a real server writes what `mcm-engine ruminate run --write`
writes, and stopping it anywhere loses nothing and writes nothing twice."""
from __future__ import annotations

import http.client
import json
import os
import signal
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from mcm_engine import ruminate_judge as rj
from mcm_engine.replay_queries import open_context

from .test_judge_table_458 import TABLE, Recorder
from .test_mcp_adapter_439 import GO, _plain, _scratch_env, _url, binary  # noqa: F401
from .test_ruminate_repeat_419 import AS_OF, dupes, same
from .test_ruminate_server_419 import fixture, held, says

pytestmark = pytest.mark.skipif(GO is None, reason="no Go toolchain; the client is not exercised")

REPO = Path(__file__).resolve().parents[1]
KEY = "sk-planted-419-do-not-echo"
POSIX = os.name != "nt"


class Judge(ThreadingHTTPServer):
    """A chat endpoint with fixed answers that can stop answering at the nth question."""
    daemon_threads = True

    def __init__(self, answer=says, block_at: int = 0):
        super().__init__(("127.0.0.1", 0), _JudgeHandler)
        self.answer, self.block_at = answer, block_at
        self.asked, self.replied, self.keys = [], [], []
        self.blocked, self.release, self.lock = threading.Event(), threading.Event(), threading.Lock()
        threading.Thread(target=self.serve_forever, daemon=True).start()

    @property
    def env(self) -> dict:
        return {"MCM_RUMINATE_JUDGE_URL": f"http://127.0.0.1:{self.server_port}/v1", "MCM_RUMINATE_JUDGE_MODEL": "fake"}

    def stop(self) -> None:
        self.release.set()
        self.shutdown()
        self.server_close()


class _JudgeHandler(BaseHTTPRequestHandler):
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        user = body["messages"][1]["content"]
        with self.server.lock:
            self.server.asked.append(user)
            self.server.keys.append(self.headers.get("Authorization", ""))
            n = len(self.server.asked)
        if self.server.block_at and n >= self.server.block_at:
            self.server.blocked.set()
            self.server.release.wait(60)
            return
        reply = json.dumps({"choices": [{"message": {"content": self.server.answer(user)}}]}).encode()
        self.server.replied.append(user)
        self.send_response(200)
        self.send_header("Content-Length", str(len(reply)))
        self.end_headers()
        self.wfile.write(reply)

    def log_message(self, *args):
        pass


class Proxy(ThreadingHTTPServer):
    """Stands between the client and the server, keeps every byte, and can lose one reply."""
    daemon_threads = True

    def __init__(self, port: int, lose: str = "", then=None):
        super().__init__(("127.0.0.1", 0), _ProxyHandler)
        self.to, self.lose, self.then, self.seen, self.lost = port, lose, then, [], 0
        threading.Thread(target=self.serve_forever, daemon=True).start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server_port}"

    def stop(self) -> None:
        self.shutdown()
        self.server_close()


class _ProxyHandler(BaseHTTPRequestHandler):
    def _any(self):
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        self.server.seen.append((self.path, f"{self.requestline}\n{self.headers}".encode() + raw))
        conn = http.client.HTTPConnection("127.0.0.1", self.server.to, timeout=60)
        conn.request(self.command, self.path, body=raw or None,
                     headers={k: v for k, v in self.headers.items() if k.lower() != "host"})
        reply = conn.getresponse()
        body = reply.read()
        conn.close()
        if self.server.lose and self.path.endswith(self.server.lose) and not self.server.lost:
            self.server.lost += 1
            if self.server.then:
                self.server.then()
            self.close_connection = True
            return
        self.send_response(reply.status)
        for k, v in reply.getheaders():
            if k.lower() not in ("transfer-encoding", "content-length", "connection"):
                self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = do_POST = _any

    def log_message(self, *args):
        pass


@pytest.fixture
def started():
    made = []

    def keep(thing):
        made.append(thing)
        return thing
    yield keep
    for thing in reversed(made):
        thing.stop()


def store_at(path: Path, fill=fixture) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    fill(open_context(str(path)).storage)
    return str(path)


def kept(path) -> dict:
    return held(open_context(str(path), ensure=False).storage)


def runs_of(path) -> dict:
    out: dict = {}
    for o in open_context(str(path), ensure=False).storage.list_relation_origins():
        if not o.ended_reason:
            out[o.run_id] = out.get(o.run_id, 0) + 1
    return out


def engine(*args, env=None) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, "-m", "mcm_engine.cli", *args], capture_output=True, text=True,
                          encoding="utf-8", cwd=REPO, env={**os.environ, **(env or {})}, timeout=120)


def hook_env(home: Path, url: str, judge=None, **more) -> dict:
    return {**_scratch_env(home), "MCM_SERVER_URL": url, **(judge.env if judge else {}), **more}


def hook(binary, home: Path, url: str, *args, judge=None, **more) -> subprocess.CompletedProcess:
    home.mkdir(parents=True, exist_ok=True)
    return subprocess.run([str(binary), "ruminate", *args], capture_output=True, text=True, encoding="utf-8",
                          cwd=str(home), env=hook_env(home, url, judge, **more), timeout=120)


def start_hook(binary, home: Path, url: str, *args, judge=None, **more) -> subprocess.Popen:
    home.mkdir(parents=True, exist_ok=True)
    return subprocess.Popen([str(binary), "ruminate", *args], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                            encoding="utf-8", cwd=str(home), env=hook_env(home, url, judge, **more))


@pytest.fixture
def want(tmp_path, started):
    """What the command writes to the fixture store with the fixed judge, and how many questions it took."""
    judge = started(Judge())
    store = store_at(tmp_path / "direct" / "t.db")
    ran = engine("ruminate", "run", "--judge", "local", "--write", "--store", store, "--json", env=judge.env)
    assert ran.returncode == 0, ran.stderr
    out = kept(store)
    assert json.loads(ran.stdout)["asked"] == 5 == len(judge.asked) and {x[4] for x in out["links"]} == {"fixes", "related"}
    return out


def served(tmp_path, started, fill=fixture):
    store_at(tmp_path / "srv" / "t.db", fill)
    up = started(_plain(tmp_path / "srv"))
    up.wait()
    return up, tmp_path / "srv" / "t.db"


def test_the_client_through_a_server_writes_what_the_command_writes(binary, tmp_path, started, want):
    up, store = served(tmp_path, started)
    judge = started(Judge())
    ran = hook(binary, tmp_path / "home", _url(up), "run", "--json", "--batch", "2", judge=judge)
    assert ran.returncode == 0, ran.stderr
    doc = json.loads(ran.stdout)
    assert doc["asked"] == 5 == len(judge.asked) and doc["failed"] == 0 and doc["judge"] == "local:fake"
    assert kept(store) == want
    assert set(runs_of(store)) == {doc["run_id"]} and f"Run {doc['run_id']}, judge local:fake" in ran.stderr

    again = hook(binary, tmp_path / "home", _url(up), "run", "--json", judge=judge)
    assert again.returncode == 0 and json.loads(again.stdout)["asked"] == 0 and len(judge.asked) == 5
    assert kept(store) == want, "a second run asks only what is left, and nothing was left"

    links = hook(binary, tmp_path / "home", _url(up), "links")
    listed = engine("ruminate", "links", "--store", str(store))
    assert links.returncode == 0 and links.stdout == listed.stdout and doc["run_id"] in links.stdout
    survey = hook(binary, tmp_path / "home", _url(up), "survey")
    assert survey.returncode == 0 and survey.stdout == engine("ruminate", "survey", "--store", str(store)).stdout
    assert hook(binary, tmp_path / "home", _url(up), "recall", "--pairs", "5").returncode == 0
    undone = hook(binary, tmp_path / "home", _url(up), "undo", "--run", doc["run_id"], "--json")
    assert undone.returncode == 0 and json.loads(undone.stdout)["removed"] == len(want["links"])
    assert kept(store)["links"] == []


def test_with_no_judge_the_client_writes_what_the_command_writes(binary, tmp_path, started):
    direct = store_at(tmp_path / "direct" / "t.db")
    assert engine("ruminate", "run", "--judge", "none", "--write", "--store", direct).returncode == 0
    up, store = served(tmp_path, started)
    ran = hook(binary, tmp_path / "home", _url(up), "run", "--judge", "none")
    assert ran.returncode == 0, ran.stderr
    assert kept(store) == kept(direct) and kept(store)["links"]


@pytest.mark.skipif(not POSIX, reason="a signal the program can catch")
def test_stopped_by_a_signal_between_questions_and_answers_nothing_is_lost_or_answered_twice(binary, tmp_path, started, want):
    up, store = served(tmp_path, started)
    slow = started(Judge(block_at=3))
    proc = start_hook(binary, tmp_path / "home", _url(up), "run", "--json", judge=slow)
    assert slow.blocked.wait(60)
    proc.send_signal(signal.SIGTERM)
    out, err = proc.communicate(timeout=60)
    assert proc.returncode == 5, err
    first = json.loads(out)
    assert first["asked"] == 2 and first["stopped"] == "interrupted" and len(kept(store)["verdicts"]) == 2

    judge = started(Judge())
    ran = hook(binary, tmp_path / "home", _url(up), "run", "--json", judge=judge)
    assert ran.returncode == 0, ran.stderr
    assert not set(slow.replied) & set(judge.asked), "a question that was answered and stored was asked again"
    assert len(slow.replied) + len(judge.asked) == 5 and kept(store) == want
    runs = runs_of(store)
    assert set(runs) == {first["run_id"], json.loads(ran.stdout)["run_id"]} or set(runs) == {json.loads(ran.stdout)["run_id"]}
    for run in runs:
        undone = hook(binary, tmp_path / "home", _url(up), "undo", "--run", run, "--json")
        assert json.loads(undone.stdout)["removed"] == runs[run]
    assert kept(store)["links"] == []


@pytest.mark.skipif(not POSIX, reason="a kill the program cannot catch")
@pytest.mark.parametrize("block_at", [1, 3])
def test_killed_before_the_answers_were_posted_nothing_was_written_and_the_next_run_finishes(binary, tmp_path, started,
                                                                                            want, block_at):
    up, store = served(tmp_path, started)
    before = kept(store)
    slow = started(Judge(block_at=block_at))
    proc = start_hook(binary, tmp_path / "home", _url(up), "run", "--json", judge=slow)
    assert slow.blocked.wait(60)
    proc.kill()
    proc.communicate(timeout=60)
    assert kept(store) == before and len(slow.replied) == block_at - 1

    judge = started(Judge())
    ran = hook(binary, tmp_path / "home", _url(up), "run", "--json", judge=judge)
    assert ran.returncode == 0, ran.stderr
    assert json.loads(ran.stdout)["asked"] == 5 and kept(store) == want


@pytest.mark.skipif(not POSIX, reason="a kill the program cannot catch")
def test_killed_after_the_answers_were_posted_and_before_the_reply_came_nothing_is_written_twice(binary, tmp_path, started, want):
    up, store = served(tmp_path, started)
    judge = started(Judge())
    box = {}
    proxy = started(Proxy(up.port, lose="/ruminate_answers", then=lambda: box["proc"].kill()))
    box["proc"] = proc = start_hook(binary, tmp_path / "home", proxy.url, "run", "--batch", "2", judge=judge)
    out, err = proc.communicate(timeout=60)
    assert proc.returncode not in (0, 5) and proxy.lost == 1
    first = out.splitlines()[0].split()[1].rstrip(",")
    stored = kept(store)
    assert len(stored["verdicts"]) == 2 and len(judge.asked) == 2, "the server took the answers whose reply was lost"

    asked = list(judge.asked)
    ran = hook(binary, tmp_path / "home", _url(up), "run", "--json", judge=judge)
    assert ran.returncode == 0, ran.stderr
    assert not set(asked) & set(judge.asked[2:]) and len(judge.asked) == 5
    assert kept(store) == want
    runs = runs_of(store)
    assert sum(runs.values()) == len(want["links"]) and set(runs) <= {first, json.loads(ran.stdout)["run_id"]}
    if first in runs:
        undone = hook(binary, tmp_path / "home", _url(up), "undo", "--run", first, "--json")
        assert json.loads(undone.stdout)["removed"] == runs[first]


def test_a_reply_that_was_lost_is_mended_by_posting_the_same_answers_again(binary, tmp_path, started, want):
    up, store = served(tmp_path, started)
    judge = started(Judge())
    proxy = started(Proxy(up.port, lose="/ruminate_answers"))
    ran = hook(binary, tmp_path / "home", proxy.url, "run", "--json", "--batch", "2", judge=judge)
    assert ran.returncode == 0, ran.stderr
    posts = [raw.split(b"\n\n", 1)[-1] for path, raw in proxy.seen if path.endswith("/ruminate_answers")]
    assert proxy.lost == 1 and len(posts) == 4 and posts[0] == posts[1], "the first post went twice, the same"
    assert len(judge.asked) == 5 and kept(store) == want
    assert set(runs_of(store)) == {json.loads(ran.stdout)["run_id"]}


def test_the_judge_key_reaches_the_judge_and_no_one_else(binary, tmp_path, started, want):
    up, store = served(tmp_path, started)
    judge = started(Judge())
    proxy = started(Proxy(up.port))
    for source in ("environment", "file") if POSIX else ("environment",):
        (tmp_path / "key").write_text(KEY + "\n", encoding="utf-8")
        os.chmod(tmp_path / "key", 0o600)
        more = {"MCM_RUMINATE_JUDGE_KEY": KEY} if source == "environment" else {"MCM_RUMINATE_JUDGE_KEY_FILE": str(tmp_path / "key")}
        ran = hook(binary, tmp_path / "home", proxy.url, "run", judge=judge, **more)
        assert ran.returncode == 0, ran.stderr
        assert KEY not in ran.stdout + ran.stderr
    assert judge.keys[0] == f"Bearer {KEY}" and len(proxy.seen) >= 4
    assert not [path for path, raw in proxy.seen if KEY.encode() in raw]
    assert KEY not in up.text()
    refused = hook(binary, tmp_path / "home", proxy.url, "run", "--key", KEY, judge=judge)
    assert refused.returncode == 2 and KEY not in refused.stdout + refused.stderr


def test_local_with_a_judge_off_this_network_asks_the_server_for_nothing(binary, tmp_path, started):
    up, store = served(tmp_path, started)
    proxy = started(Proxy(up.port))
    env = {"MCM_RUMINATE_JUDGE_URL": "http://203.0.113.9/v1", "MCM_RUMINATE_JUDGE_MODEL": "m"}
    for command in (["run"], ["run", "--judge", "local"], ["report", "--judge", "local"]):
        ran = hook(binary, tmp_path / "home", proxy.url, *command, **env)
        assert ran.returncode == 3 and "hosted" in ran.stderr, ran.stderr
    assert proxy.seen == [], "no question, so no entry text, was fetched"


def test_a_judge_that_is_down_stops_the_run_with_its_own_code_and_the_next_run_asks_everything(binary, tmp_path, started, want):
    up, store = served(tmp_path, started)
    before = kept(store)
    dead = {"MCM_RUMINATE_JUDGE_URL": "http://127.0.0.1:9/v1", "MCM_RUMINATE_JUDGE_MODEL": "fake"}
    ran = hook(binary, tmp_path / "home", _url(up), "run", "--json", **dead)
    assert ran.returncode == 4, ran.stderr
    assert json.loads(ran.stdout)["failed"] == 3 and kept(store) == before
    judge = started(Judge())
    assert hook(binary, tmp_path / "home", _url(up), "run", judge=judge).returncode == 0
    assert len(judge.asked) == 5 and kept(store) == want


def test_the_report_through_the_client_is_the_commands_report(binary, tmp_path, started):
    direct = store_at(tmp_path / "direct" / "t.db", dupes)
    up, store = served(tmp_path, started, dupes)
    judge = started(Judge(answer=same))
    cli = engine("ruminate", "report", "--store", direct, "--judge", "local", "--as-of", AS_OF, env=judge.env)
    assert cli.returncode == 0 and "Duplicates" in cli.stdout and len(judge.asked) == 2
    ran = hook(binary, tmp_path / "home", _url(up), "report", "--judge", "local", "--as-of", AS_OF, judge=judge)
    assert ran.returncode == 0, ran.stderr
    assert ran.stdout == cli.stdout and judge.asked[2:] == judge.asked[:2]
    plain = hook(binary, tmp_path / "home", _url(up), "report", "--as-of", AS_OF)
    assert plain.stdout == engine("ruminate", "report", "--store", direct, "--as-of", AS_OF).stdout and len(judge.asked) == 4


def _go_judge(binary, home: Path, env: dict, question: dict) -> dict:
    home.mkdir(parents=True, exist_ok=True)
    ran = subprocess.run([str(binary), "x-judge"], capture_output=True, text=True, encoding="utf-8", cwd=str(home),
                         input=json.dumps({"mode": "local", "system": rj.SYSTEM, "user": json.dumps(question)}),
                         env={**_scratch_env(home), **env}, timeout=60)
    assert ran.returncode == 0, ran.stderr
    return json.loads(ran.stdout)


def _sent(seen: dict) -> tuple:
    h = seen["headers"]
    return seen["method"], seen["path"], json.loads(seen["body"]), h.get("authorization"), h.get("content-type")


def test_the_go_judge_and_the_python_judge_send_the_same_request_and_read_every_reply_the_same(binary, tmp_path):
    question = {"PROBLEM": "w1_widget crashed <on> start & \u00e9", "NOTE": "w1_widget needs \"care\"\n"}
    for row in TABLE["bodies"]:
        server = Recorder(body=row["body"].encode("utf-8"))
        try:
            env = {"MCM_RUMINATE_JUDGE_URL": server.url, "MCM_RUMINATE_JUDGE_MODEL": "m1", "MCM_RUMINATE_JUDGE_KEY": KEY,
                   "MCM_RUMINATE_JUDGE_MAX_TOKENS": "24"}
            ask, identity = rj.make_judge("local", env)
            try:
                python = rj.reading(ask(question))
            except rj.JudgeError:
                python = "failed"
            go = _go_judge(binary, tmp_path / "home", env, question)
            assert go["verdict"] == python == row["verdict"], row["body"]
            assert go["identity"] == identity
            assert len(server.seen) == 2 and _sent(server.seen[0]) == _sent(server.seen[1])
            assert _sent(server.seen[1])[2]["messages"][1]["content"] == json.dumps(question)
        finally:
            server.stop()


@pytest.mark.parametrize("extra", ['{"seed": 7, "max_tokens": 64, "chat_template_kwargs": {"enable_thinking": false}, "x": 1e2}',
                                   '{"response_format": {"type": "json_schema", "json_schema": {"name": "a", "schema": {"type": "object"}}}}',
                                   '{"seed": 12345678901234567890, "temperature": 0.25, "z": [1, "a", null, true]}'])
def test_the_go_judge_and_the_python_judge_send_the_same_request_with_a_body_and_name_the_same_model(binary, tmp_path, extra):
    question = {"PROBLEM": "w1_widget crashed <on> start & \u00e9", "NOTE": "w1_widget needs \"care\"\n"}
    server = Recorder(body=json.dumps({"model": "served-1", "choices": [{"message": {"content": "{\"answer\": \"yes\"}"}}]}).encode(),
                      headers=[("X-Served-By", "header-1")])
    try:
        for header, named in (("", "served-1"), ("x-served-by", "header-1")):
            env = {"MCM_RUMINATE_JUDGE_URL": server.url, "MCM_RUMINATE_JUDGE_MODEL": "m1", "MCM_RUMINATE_JUDGE_BODY": extra,
                   "MCM_RUMINATE_JUDGE_MODEL_HEADER": header}
            server.seen.clear()
            ask, _ = rj.make_judge("local", env)
            got = ask(question)
            go = _go_judge(binary, tmp_path / "home", env, question)
            assert rj.reading(got) == go["verdict"] == "yes" and got.model == go.get("model", "") == named
            assert len(server.seen) == 2 and _sent(server.seen[0])[2] == _sent(server.seen[1])[2]
            sent = _sent(server.seen[1])[2]
            assert sent["model"] == "m1" and len(sent["messages"]) == 2 and "stream" not in sent
            assert {k: sent[k] for k in json.loads(extra)} == json.loads(extra)
    finally:
        server.stop()


def test_the_go_judge_refuses_what_the_python_judge_refuses(binary, tmp_path):
    for url, local in [("http://203.0.113.9/v1", False), ("http://134744072/v1", False), ("http://10.1.2.3:9/v1", True),
                       ("http://user:pw@127.0.0.1/v1", False), ("http://127.0.0.1:1/v1?x=1", False)]:
        env = {"MCM_RUMINATE_JUDGE_URL": url, "MCM_RUMINATE_JUDGE_MODEL": "m1", "MCM_RUMINATE_JUDGE_TIMEOUT": "0.2"}
        try:
            rj.make_judge("local", env)
            python = True
        except rj.JudgeError:
            python = False
        go = _go_judge(binary, tmp_path / "home", env, {"A": 1})
        assert ("refused" not in go) == python == local, url
