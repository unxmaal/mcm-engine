"""#455: the server counts which way clients reach it, and one setting turns the old way off."""
from __future__ import annotations

import asyncio
import json
import re
import subprocess
import sys
import time
from pathlib import Path

import pytest

from mcm_engine.backends import Capability
from mcm_engine.replay_queries import open_context
from mcm_engine.schema import CORE_VERSION

from .identity_support import Client, Served, cli, send
from .test_entries_only_193 import BACKENDS, _new_store, _raw

REPO = Path(__file__).resolve().parents[1]
LAN = ("192.0.2.10", 51000)
HERE = ("127.0.0.1", 51000)


def _oldpath():
    from mcm_engine import oldpath
    return oldpath


@pytest.fixture(params=BACKENDS)
def store(request, tmp_path):
    dsn = _new_store(request.param, tmp_path)
    c = open_context(dsn)
    c.dsn = dsn
    return c


def _rows(storage) -> dict:
    return {r.path: r for r in storage.list_link_use()}


# ---- the store ----

def test_the_schema_is_30_and_both_adapters_keep_the_counter(store):
    assert CORE_VERSION == 31
    assert Capability.LINK_USE in store.storage.capabilities
    assert store.storage.list_link_use() == []


def test_counts_add_up_and_remember_the_last_time_and_when_counting_began(store):
    s = store.storage
    s.add_link_use({"plain_remote": 2}, 1000)
    s.add_link_use({"plain_remote": 3, "paired": 1}, 1060)
    rows = _rows(s)
    assert (rows["plain_remote"].requests, rows["plain_remote"].last_seen_at, rows["plain_remote"].since) == (5, 1060, 1000)
    assert (rows["paired"].requests, rows["paired"].last_seen_at, rows["paired"].since) == (1, 1060, 1060)
    assert "plain_local" not in rows


def test_two_servers_on_one_store_agree_on_the_count(store):
    one, two = store.storage, open_context(store.dsn).storage
    one.add_link_use({"plain_remote": 4}, 1000)
    two.add_link_use({"plain_remote": 6}, 1001)
    assert _rows(one)["plain_remote"].requests == _rows(two)["plain_remote"].requests == 10


def test_a_reset_starts_every_count_again_from_now(store):
    s = store.storage
    s.add_link_use({"plain_remote": 4, "paired": 9}, 1000)
    s.reset_link_use(2000)
    rows = _rows(s)
    assert {p: (r.requests, r.last_seen_at, r.since) for p, r in rows.items()} == {
        "plain_remote": (0, None, 2000), "paired": (0, None, 2000), "plain_local": (0, None, 2000)}
    s.add_link_use({"paired": 1}, 2100)
    assert (_rows(s)["paired"].requests, _rows(s)["paired"].since) == (1, 2000)


def test_the_counter_holds_a_path_a_number_and_two_times_and_nothing_about_who_asked(store):
    store.storage.add_link_use({"plain_remote": 1}, 1000)
    rows = _raw(store.dsn, "SELECT * FROM link_use", fetch=True)
    assert [tuple(r) for r in rows] == [("plain_remote", 1, 1000, 1000)], "a path, a number and two times"


def test_counting_begins_once_and_a_later_start_does_not_move_it(store):
    s = store.storage
    s.begin_link_use(1000)
    assert {p: (r.requests, r.last_seen_at, r.since) for p, r in _rows(s).items()} == {
        "plain_remote": (0, None, 1000), "paired": (0, None, 1000), "plain_local": (0, None, 1000)}
    s.add_link_use({"paired": 2}, 1500)
    s.begin_link_use(2000)
    assert (_rows(s)["paired"].requests, _rows(s)["paired"].since, _rows(s)["plain_remote"].since) == (2, 1000, 1000)


def test_a_path_the_server_does_not_know_is_not_stored(store):
    with pytest.raises(ValueError):
        store.storage.add_link_use({"192.0.2.10": 1}, 1000)
    assert store.storage.list_link_use() == []


# ---- which path a request is on ----

def _scope(client, path="/mcp", kind="http"):
    return {"type": kind, "path": path, "client": client, "method": "POST", "headers": []}


@pytest.mark.parametrize("client, path, want", [
    (LAN, "/mcp", "plain_remote"), (LAN, "/sse", "plain_remote"), (LAN, "/api/v1/call/search", "plain_remote"),
    (HERE, "/mcp", "plain_local"), (("::1", 5), "/api/v1/capabilities", "plain_local"),
    (("::ffff:127.0.0.1", 5), "/mcp", "plain_local"), (LAN, "/healthz", ""), (LAN, "/readyz", ""),
    (HERE, "/healthz", ""), (None, "/mcp", "plain_remote"), (("not an address", 1), "/mcp", "plain_remote"),
])
def test_a_plain_request_is_old_when_it_comes_from_another_machine_and_health_checks_are_not_counted(client, path, want):
    assert _oldpath().plain_path(_scope(client, path)) == want


class _Store:
    def __init__(self):
        self.calls = []

    def add_link_use(self, counts, now):
        self.calls.append((dict(counts), now))


async def _ok(scope, receive, send):
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.body", "body": b"ok"})


def _drive(app, scopes):
    sent = []

    async def go():
        async def send(m):
            sent.append(m)
        for scope in scopes:
            await app(scope, None, send)
    asyncio.run(go())
    return sent


def test_the_old_path_counts_a_request_from_another_machine_and_the_paired_link_counts_none_there():
    oldpath, kept = _oldpath(), _Store()
    tally = oldpath.Tally(kept)
    plain, paired = oldpath.Counted(_ok, tally), oldpath.Counted(_ok, tally, path=oldpath.PAIRED)
    _drive(plain, [_scope(LAN)])
    tally.flush(now=1000)
    assert kept.calls == [({"plain_remote": 1}, 1000)]
    _drive(paired, [_scope(LAN), _scope(LAN, "/api/v1/call/search")])
    tally.flush(now=1001)
    assert kept.calls[-1] == ({"paired": 2}, 1001)
    assert sum(c.get("plain_remote", 0) for c, _ in kept.calls) == 1


def test_a_request_is_served_whatever_the_counter_does():
    oldpath = _oldpath()

    class Broken:
        def add_link_use(self, counts, now):
            raise RuntimeError("store away")

    tally = oldpath.Tally(Broken())
    sent = _drive(oldpath.Counted(_ok, tally), [_scope(LAN), _scope(LAN, kind="lifespan")])
    assert [m["type"] for m in sent].count("http.response.body") == 2, "both scopes reach the app"
    tally.flush(now=1)
    assert tally.pending() == {"plain_remote": 1}, "a count the store refused is kept for the next try"


def test_nothing_is_written_when_nothing_was_counted():
    oldpath, kept = _oldpath(), _Store()
    oldpath.Tally(kept).flush(now=5)
    assert kept.calls == []


# ---- a real server ----

def _counts(tmp, env=None) -> dict:
    ran = cli(tmp, "status", "--json", env=env)
    assert ran.returncode == 0, ran.stderr
    return json.loads(ran.stdout)


def _settled(tmp, want, seconds=20) -> dict:
    deadline = time.monotonic() + seconds
    while True:
        said = _counts(tmp)
        got = {p: said["paths"][p]["requests"] for p in want}
        if got == want or time.monotonic() > deadline:
            assert got == want, said
            return said
        time.sleep(0.3)


def test_a_running_server_counts_each_path_in_its_store_and_a_health_check_on_neither(tmp_path):
    import http.client

    with Served(tmp_path) as up:
        plain = http.client.HTTPConnection("127.0.0.1", up.port, timeout=30)
        for path in ("/healthz", "/api/v1/capabilities", "/readyz", "/api/v1/capabilities"):
            plain.request("GET", path)
            plain.getresponse().read()
        plain.close()
        _settled(tmp_path, {"plain_local": 2, "paired": 0, "plain_remote": 0})
        conn = Client(up, "laptop").open()
        assert send(conn, "GET", "/api/v1/capabilities")[0] == 200
        conn.close()
        said = _settled(tmp_path, {"plain_local": 2, "paired": 1, "plain_remote": 0})
        assert said["paths"]["paired"]["last_seen_at"] >= said["paths"]["paired"]["since"] > 0


def test_counting_begins_when_the_server_starts_so_nothing_seen_has_a_date(tmp_path):
    before = int(time.time())
    with Served(tmp_path):
        said = _counts(tmp_path)
    assert all(v["requests"] == 0 and v["since"] >= before for v in said["paths"].values()), said["paths"]


def test_a_request_made_just_before_the_server_stops_is_still_counted(tmp_path):
    import http.client

    with Served(tmp_path) as up:
        plain = http.client.HTTPConnection("127.0.0.1", up.port, timeout=30)
        plain.request("GET", "/api/v1/capabilities")
        plain.getresponse().read()
        plain.close()
    assert _counts(tmp_path)["paths"]["plain_local"]["requests"] == 1, "the last counts are written at the stop"


def test_what_a_proxy_on_this_machine_passes_on_counts_as_this_machine(tmp_path):
    """6.0.0 keeps serving loopback, so a request whose connection comes from this machine is not on the old path,
    whatever address a forwarding header names."""
    import http.client

    with Served(tmp_path) as up:
        plain = http.client.HTTPConnection("127.0.0.1", up.port, timeout=30)
        plain.request("GET", "/api/v1/capabilities", headers={"X-Forwarded-For": "192.0.2.9"})
        assert plain.getresponse().status == 200
        plain.close()
        _settled(tmp_path, {"plain_local": 1, "plain_remote": 0})


def test_a_refused_client_is_not_counted_as_paired(tmp_path):
    from .identity_support import pinned
    from mcm_engine import identity

    with Served(tmp_path) as up:
        conn = pinned(up.tls_port, identity.pin(up.identity))
        assert send(conn, "GET", "/api/v1/capabilities")[0] == 401
        conn.close()
        time.sleep(_oldpath().FLUSH_EVERY + 1)
        assert _counts(tmp_path)["paths"]["paired"]["requests"] == 0


# ---- the 6.0.0 setting ----

def _version() -> str:
    return re.search(r'^version = "([^"]+)"', (REPO / "pyproject.toml").read_text(encoding="utf-8"), re.M).group(1)


def test_the_old_path_is_not_refused_by_default_before_6():
    """Fails when the default is turned on in a release that is not 6.x."""
    if _oldpath().PAIRED_ONLY_DEFAULT:
        assert int(_version().split(".")[0]) >= 6, f"MCM_PAIRED_ONLY is on by default in {_version()}"


def test_from_6_the_old_path_is_refused_by_default():
    """Fails when the release says 6.x and the default is still off."""
    if int(_version().split(".")[0]) >= 6:
        assert _oldpath().PAIRED_ONLY_DEFAULT, f"{_version()} still serves plain HTTP beyond this machine by default"


def test_the_release_named_in_the_warning_is_the_one_the_default_flips_in():
    from mcm_engine import identity

    assert identity.PLAIN_OFF_RELEASE == "6.0.0"
    assert _oldpath().PAIRED_ONLY_DEFAULT is (int(_version().split(".")[0]) >= 6)


@pytest.mark.parametrize("raw, want", [("", None), ("1", True), ("true", True), ("on", True), ("yes", True),
                                       ("0", False), ("false", False), ("off", False), ("no", False)])
def test_the_setting_is_read_one_way(raw, want):
    oldpath = _oldpath()
    assert oldpath.paired_only({"MCM_PAIRED_ONLY": raw}) is (oldpath.PAIRED_ONLY_DEFAULT if want is None else want)


def test_a_value_that_is_neither_on_nor_off_is_refused_not_guessed():
    with pytest.raises(ValueError, match="MCM_PAIRED_ONLY"):
        _oldpath().paired_only({"MCM_PAIRED_ONLY": "maybe"})


@pytest.mark.parametrize("host", ["0.0.0.0", "192.0.2.7", "::", "kb.example"])
def test_with_the_setting_on_plain_http_beyond_this_machine_is_refused_and_the_fix_is_named(host):
    said = _oldpath().plain_refusal(host, on=True)
    assert "--plain-host 127.0.0.1" in said and "MCM_PLAIN_HOST" in said and "mcm-engine status" in said
    assert _oldpath().plain_refusal(host, on=False) == ""


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost", "::1"])
def test_with_the_setting_on_plain_http_on_this_machine_is_served(host):
    assert _oldpath().plain_refusal(host, on=True) == ""


def _serve(tmp: Path, *args: str, env: dict) -> subprocess.CompletedProcess:
    import os

    (tmp / "mcm-engine.yaml").write_text("project_name: t\ndb_path: t.db\n", encoding="utf-8")
    return subprocess.run(
        [sys.executable, "-m", "mcm_engine.cli", "serve", "--config", str(tmp / "mcm-engine.yaml"), "--project-root",
         str(tmp), *args], cwd=str(tmp), env={**os.environ, "MCM_IDENTITY_DIR": str(tmp / "identity"), **env},
        capture_output=True, text=True, timeout=120)


def test_the_server_does_not_start_plain_http_beyond_this_machine_with_the_setting_on(tmp_path):
    from .identity_support import free_port

    ran = _serve(tmp_path, "--host", "0.0.0.0", "--port", str(free_port()), "--tls-port", str(free_port()),
                 env={"MCM_PAIRED_ONLY": "1"})
    assert ran.returncode == 2, ran.stderr
    assert "--plain-host 127.0.0.1" in ran.stderr and "Traceback" not in ran.stderr
    assert not (tmp_path / "identity").exists(), "nothing is made by a start that is refused"


def test_the_server_says_so_when_the_setting_is_not_a_yes_or_a_no(tmp_path):
    ran = _serve(tmp_path, env={"MCM_PAIRED_ONLY": "maybe"})
    assert ran.returncode == 2 and "MCM_PAIRED_ONLY" in ran.stderr and "Traceback" not in ran.stderr


@pytest.mark.parametrize("on", ["0", "1"])
def test_in_both_positions_this_machine_is_served_over_plain_http_and_a_paired_client_over_the_encrypted_port(tmp_path, on):
    import http.client

    with Served(tmp_path, env={"MCM_PAIRED_ONLY": on}) as up:
        plain = http.client.HTTPConnection("127.0.0.1", up.port, timeout=30)
        plain.request("GET", "/api/v1/capabilities")
        assert plain.getresponse().status == 200
        plain.close()
        conn = Client(up, "laptop").open()
        assert send(conn, "GET", "/api/v1/capabilities")[0] == 200
        conn.close()
        assert _counts(tmp_path, {"MCM_PAIRED_ONLY": on})["paired_only"] is (on == "1")


@pytest.mark.gauntlet("each-half-verified-against-its-own-spec-the-seam-against-nothing", site="env:MCM_PLAIN_HOST")
def test_the_plain_port_can_stay_on_this_machine_while_the_encrypted_port_is_bound_elsewhere(tmp_path):
    """--plain-host is the fix the refusal names: it must exist and move only the plain listener."""
    import http.client

    with Served(tmp_path, env={"MCM_PAIRED_ONLY": "1", "MCM_PLAIN_HOST": "127.0.0.1"}, host="localhost") as up:
        plain = http.client.HTTPConnection("127.0.0.1", up.port, timeout=30)
        plain.request("GET", "/healthz")
        assert plain.getresponse().status == 200
        plain.close()
        assert "beyond this machine" not in up.text()


def test_without_the_setting_a_wide_plain_listener_is_warned_about_and_the_warning_names_the_release():
    from mcm_engine import transport

    said = transport.plain_warning("0.0.0.0")
    assert "6.0.0" in said and "mcm-engine status" in said
    assert transport.plain_warning("127.0.0.1") == ""
