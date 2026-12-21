"""#459: a server started before its database answers becomes ready by itself once it does, and says why until then."""
from __future__ import annotations

import http.client
import json
import socket
import threading
import time

import pytest

from .identity_support import Served, free_port
from .test_entries_only_193 import _dsn, _pg_exec


def _dbwait():
    from mcm_engine import dbwait

    return dbwait


class Late:
    """A store whose start fails a set number of times, then works."""

    def __init__(self, *failures):
        self.failures, self.calls = list(failures), 0

    def ensure_schema(self):
        self.calls += 1
        if self.failures:
            raise self.failures.pop(0)


def _until(check, seconds=10.0):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if check():
            return True
        time.sleep(0.02)
    return False


def test_a_store_that_starts_at_once_is_ready_and_nothing_is_left_running():
    said = []
    start = _dbwait().Start(Late(), said.append)
    start.begin()
    assert start.state == "ready" and start.why() == "" and not start.running() and said == []


def test_a_store_with_no_start_of_its_own_is_ready():
    start = _dbwait().Start(object(), lambda s: None)
    start.begin()
    assert start.state == "ready"


def test_a_database_that_does_not_answer_is_tried_again_until_it_does():
    said = []
    store = Late(ConnectionRefusedError("refused"), ConnectionRefusedError("refused"))
    start = _dbwait().Start(store, said.append, every=0.05)
    start.begin()
    assert start.state == "waiting" and start.running()
    assert "waiting for the database" in start.why() and "ConnectionRefusedError" in start.why()
    assert _until(lambda: start.state == "ready")
    assert store.calls == 3 and start.why() == ""
    assert _until(lambda: not start.running()), "the wait ends when the store has started"
    assert "waiting for the database" in said[0] and "ConnectionRefusedError" in said[0] and "every" in said[0]
    assert "the database answered" in said[-1]


def test_while_the_database_cannot_be_reached_the_pool_is_not_asked():
    """A try through the pool waits up to 30 s for a connection and does not start a new attempt of its own, so a
    try begun just before the database came up would hold the server back by that long. The wait asks the store
    whether the database can be reached first, on a connection of its own with a short limit."""

    class Pinged(Late):
        pings, down = 0, 3

        def ping(self):
            self.pings += 1
            if self.pings <= self.down:
                raise ConnectionRefusedError("refused")

    store = Pinged(ConnectionRefusedError("refused"))
    start = _dbwait().Start(store, lambda s: None, every=0.02)
    start.begin()
    assert _until(lambda: store.pings == 3)
    assert store.calls == 1 and start.state == "waiting", "the start is not tried while the ping fails"
    assert _until(lambda: start.state == "ready") and store.calls == 2 and store.pings == 4


def test_the_wait_is_not_logged_at_every_try():
    said = []
    store = Late(*[ConnectionRefusedError("refused")] * 30)
    start = _dbwait().Start(store, said.append, every=0.01)
    start.begin()
    assert _until(lambda: start.state == "ready")
    waiting = [s for s in said if "waiting for the database" in s]
    assert 1 <= len(waiting) <= 2, said


def test_a_refusal_once_the_database_answers_ends_the_wait_and_is_kept_as_the_reason():
    from mcm_engine.entries import EntriesBackfillError

    said = []
    store = Late(ConnectionRefusedError("refused"), EntriesBackfillError("the rows do not match"))
    start = _dbwait().Start(store, said.append, every=0.05)
    start.begin()
    assert _until(lambda: start.state == "refused")
    assert "the rows do not match" in start.why()
    assert _until(lambda: not start.running())
    time.sleep(0.2)
    assert store.calls == 2, "a refusal is not tried again"
    assert any("the rows do not match" in s for s in said)


def test_a_refusal_at_the_first_try_still_stops_the_server_from_starting():
    from mcm_engine.entries import EntriesBackfillError

    start = _dbwait().Start(Late(EntriesBackfillError("no")), lambda s: None)
    with pytest.raises(EntriesBackfillError):
        start.begin()


def test_a_failure_that_is_not_the_database_being_away_is_said_once_and_not_tried_again():
    said = []
    store = Late(ValueError("a statement the database refused"))
    start = _dbwait().Start(store, said.append, every=0.01)
    start.begin()
    assert start.state == "failed" and not start.running()
    assert "ValueError" in start.why()
    time.sleep(0.1)
    assert store.calls == 1 and len(said) == 1 and "ensure_schema failed" in said[0]


def test_a_started_store_whose_database_goes_away_waits_for_it_again():
    said, answers = [], [ConnectionResetError("gone"), ConnectionResetError("gone")]

    def probe():
        if answers:
            raise answers.pop(0)

    store = Late()
    start = _dbwait().Start(store, said.append, every=0.05)
    start.begin()
    assert start.lost(ValueError("not the database"), probe) is False and start.state == "ready"
    assert start.lost(ConnectionResetError("gone"), probe) is True
    assert start.state == "waiting" and "ConnectionResetError" in start.why()
    assert start.lost(ConnectionResetError("gone"), probe) is True, "a second report starts no second wait"
    assert _until(lambda: start.state == "ready") and answers == []
    assert store.calls == 1, "the store is not started twice; the probe is asked"
    assert "the database answered" in said[-1]


@pytest.mark.gauntlet("a-wait-with-no-deadline-owner-or-end-state", site="src/mcm_engine/dbwait.py:Start._wait")
def test_stopping_ends_the_wait():
    """The wait has no deadline on purpose: the server stays alive and says why, and a restart would wait the same.
    It has an owner that can end it, and it ends by itself when the database answers or refuses (tests above)."""
    store = Late(*[ConnectionRefusedError("refused")] * 10_000)
    start = _dbwait().Start(store, lambda s: None, every=0.01)
    start.begin()
    assert start.running()
    start.stop()
    assert _until(lambda: not start.running())
    assert start.state == "waiting"


def test_the_pool_gives_up_a_run_of_failed_connections_soon_enough_to_meet_the_bound():
    """psycopg's pool doubles its wait after each failed connection for as long as reconnect_timeout allows; at its
    default of 300 s a database that came up was not used for up to two minutes more."""
    pytest.importorskip("psycopg_pool")
    from mcm_engine.adapters.postgres._pool import make_pool

    dbwait = _dbwait()
    pool = make_pool(f"postgresql://u:p@127.0.0.1:{free_port()}/x")
    try:
        assert pool.reconnect_timeout == dbwait.RECONNECT_S
        assert dbwait.RETRY_S + dbwait.PING_S + dbwait.RECONNECT_S <= dbwait.RECOVERS_WITHIN_S, \
            "a wait between tries, a ping, and at most one run of the pool's own tries"
    finally:
        pool.close()


def test_readiness_on_sqlite_is_as_it_was(tmp_path):
    with Served(tmp_path, tls=False) as up:
        status, body = _ready(up.port)
    assert status == 200 and body == {"status": "ok", "checks": {"storage": "ok", "counters": "ok", "search": "ok"}}


class Door:
    """A port in front of the real Postgres that can be shut and opened: shut, a connection is refused."""

    def __init__(self, host: str, port: int):
        self.upstream, self.port = (host, port), free_port()
        self.listener, self.pairs, self.lock = None, [], threading.Lock()

    def open(self) -> None:
        self.listener = socket.socket()
        self.listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.listener.bind(("127.0.0.1", self.port))
        self.listener.listen(32)
        threading.Thread(target=self._accept, args=(self.listener,), daemon=True).start()

    def shut(self) -> None:
        listener, self.listener = self.listener, None
        if listener is not None:
            listener.close()
        with self.lock:
            pairs, self.pairs = self.pairs, []
        for s in pairs:
            try:
                s.close()
            except OSError:
                pass

    def _accept(self, listener) -> None:
        while True:
            try:
                client, _ = listener.accept()
            except OSError:
                return
            try:
                server = socket.create_connection(self.upstream, timeout=10)
            except OSError:
                client.close()
                continue
            server.settimeout(None)
            with self.lock:
                self.pairs += [client, server]
            for a, b in ((client, server), (server, client)):
                threading.Thread(target=self._pump, args=(a, b), daemon=True).start()

    @staticmethod
    def _pump(src, dst) -> None:
        try:
            while True:
                data = src.recv(65536)
                if not data:
                    break
                dst.sendall(data)
        except OSError:
            pass
        for s in (src, dst):
            try:
                s.close()
            except OSError:
                pass


def _ready(port: int, timeout: float = 20) -> tuple[int, dict]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        conn.request("GET", "/readyz")
        reply = conn.getresponse()
        return reply.status, json.loads(reply.read())
    finally:
        conn.close()


def _call(port: int, name: str, args: dict) -> tuple[int, str]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=60)
    try:
        conn.request("POST", f"/api/v1/call/{name}", body=json.dumps(args),
                     headers={"Content-Type": "application/json", "Mcm-Session": "t459"})
        reply = conn.getresponse()
        return reply.status, reply.read().decode("utf-8", "replace")
    finally:
        conn.close()


def _ready_within(port: int, seconds: float) -> float:
    began, last = time.monotonic(), None
    while time.monotonic() - began < seconds:
        try:
            last = _ready(port, timeout=5)
            if last[0] == 200:
                return time.monotonic() - began
        except OSError as e:
            last = e
        time.sleep(0.25)
    raise AssertionError(f"not ready within {seconds} s: {last}")


def test_a_server_started_before_postgres_says_why_and_is_ready_once_postgres_answers(tmp_path):
    real = _dsn()  # skips here, before psycopg is needed
    from psycopg.conninfo import conninfo_to_dict, make_conninfo

    dbwait = _dbwait()
    _pg_exec("DROP SCHEMA public CASCADE; CREATE SCHEMA public")
    parts = conninfo_to_dict(real)
    door = Door(parts.get("host") or "127.0.0.1", int(parts.get("port") or 5432))
    behind = make_conninfo(real, host="127.0.0.1", port=door.port)
    env = {"MCM_BACKENDS_STORAGE": "postgres", "MCM_BACKENDS_COUNTERS": "postgres", "MCM_BACKENDS_SEARCH": "postgres",
           "MCM_POSTGRES_DSN": behind}
    up = Served(tmp_path, tls=False, env=env)
    try:
        up.wait(120)
        began = time.monotonic()
        status, body = _ready(up.port)
        assert time.monotonic() - began < 5, "the reason is given at once, not after a wait for a connection"
        assert status == 503 and body["status"] == "degraded"
        assert body["checks"]["storage"].startswith("waiting for the database"), body
        health = http.client.HTTPConnection("127.0.0.1", up.port, timeout=10)
        health.request("GET", "/healthz")
        assert health.getresponse().status == 200, "alive while it waits, so nothing restarts it"
        health.close()
        assert "waiting for the database" in up.text()
        assert parts["password"] not in up.text() if parts.get("password") else True

        door.open()
        took = _ready_within(up.port, dbwait.RECOVERS_WITHIN_S)
        assert _ready(up.port)[1] == {"status": "ok", "checks": {"storage": "ok", "counters": "ok", "search": "ok"}}
        assert "the database answered" in up.text(), took
        status, text = _call(up.port, "add_knowledge", {"topic": "late-459", "summary": "stored after the database came up"})
        assert status == 200, text
        status, text = _call(up.port, "search", {"query": "late-459"})
        assert status == 200 and "late-459" in text, text

        door.shut()
        assert _until(lambda: _ready(up.port, timeout=60)[0] == 503, 60), "a database that goes away is noticed"
        began = time.monotonic()
        status, body = _ready(up.port)
        assert status == 503 and body["checks"]["storage"].startswith("waiting for the database"), body
        assert time.monotonic() - began < 5, "and from then on the reason is given at once"
        door.open()
        _ready_within(up.port, dbwait.RECOVERS_WITHIN_S)
        status, text = _call(up.port, "search", {"query": "late-459"})
        assert status == 200 and "late-459" in text, text
    finally:
        door.shut()
        up.stop()
