"""#475 review of PR #484: the stdlib admin beyond loopback, the actor, numbers, the Host header, the request body."""
from __future__ import annotations

import asyncio
import json
import select
import socket
import time
from urllib.parse import quote

import pytest

from .test_admin_link_475 import WRITE, Direct, direct  # noqa: F401

BOSS = "client:1:boss"


@pytest.fixture
def named(monkeypatch):
    monkeypatch.setenv("MCM_ALLOWED_HOSTS", "kb.example")
    monkeypatch.delenv("MCM_PUBLIC_URL", raising=False)
    monkeypatch.delenv("MCM_ACTOR", raising=False)


@pytest.fixture
def beyond(tmp_path, named):
    d = Direct(tmp_path, local=False)
    yield d
    d.close()


def _write(d, host, origin, actor=BOSS):
    return d.ask("POST", f"/api/rules/{d.rule}/metadata", {"category": "rebound", "actor": actor},
                 {**WRITE, "host": host, "origin": origin})


def test_beyond_loopback_a_rebound_name_reads_and_writes_nothing(beyond):
    evil = f"evil.example:{beyond.port}"
    status, said = _write(beyond, evil, f"http://{evil}")
    assert status == 421, said
    assert beyond.storage.find_rule_by_title("numbat rule").category != "rebound"
    for path in ("/api/rules", "/", "/graph", "/api/graph"):
        status, said = beyond.ask("GET", path, headers={"host": evil})
        assert status == 421 and "numbat" not in json.dumps(said), path


def test_beyond_loopback_the_named_host_is_served_and_the_actor_is_the_servers(beyond):
    here = f"kb.example:{beyond.port}"
    assert beyond.ask("GET", "/api/rules", headers={"host": here})[0] == 200
    status, said = _write(beyond, here, f"http://{here}")
    assert status == 200, said
    row = beyond.storage.find_rule_by_title("numbat rule")
    assert row.category == "rebound" and row.updated_by == "admin-ui"


def test_beyond_loopback_the_origin_of_a_write_must_be_the_named_host(beyond):
    here = f"kb.example:{beyond.port}"
    for origin in ("http://evil.example", f"http://evil.example:{beyond.port}", "null", f"ftp://{here}"):
        assert _write(beyond, here, origin)[0] == 403, origin
    assert beyond.storage.find_rule_by_title("numbat rule").category != "rebound"


def test_beyond_loopback_a_named_host_on_a_published_port_is_served(beyond):
    there = f"kb.example:{beyond.port + 1000}"
    assert beyond.ask("GET", "/api/rules", headers={"host": there})[0] == 200
    assert beyond.ask("GET", "/api/rules", headers={"host": "kb.example"})[0] == 200
    assert _write(beyond, there, f"http://{there}")[0] == 200


def test_beyond_loopback_a_rebound_name_on_any_port_is_refused(beyond):
    for port in (beyond.port, beyond.port + 1000, 80):
        assert beyond.ask("GET", "/api/rules", headers={"host": f"evil.example:{port}"})[0] == 421


def test_beyond_loopback_a_write_from_the_right_name_on_another_port_is_refused(beyond):
    here = f"kb.example:{beyond.port}"
    assert _write(beyond, here, f"http://kb.example:{beyond.port + 1}")[0] == 403
    assert _write(beyond, here, "http://kb.example")[0] == 403
    assert beyond.storage.find_rule_by_title("numbat rule").category != "rebound"


def test_beyond_loopback_an_entry_with_a_port_serves_that_port_only(tmp_path, monkeypatch):
    monkeypatch.setenv("MCM_ALLOWED_HOSTS", "kb.example:9000")
    monkeypatch.delenv("MCM_PUBLIC_URL", raising=False)
    d = Direct(tmp_path, local=False)
    try:
        assert d.ask("GET", "/api/rules", headers={"host": "kb.example:9000"})[0] == 200
        for other in ("kb.example:9001", "kb.example"):
            assert d.ask("GET", "/api/rules", headers={"host": other})[0] == 421, other
    finally:
        d.close()


def test_beyond_loopback_the_public_url_names_a_host_too(tmp_path, monkeypatch):
    monkeypatch.delenv("MCM_ALLOWED_HOSTS", raising=False)
    monkeypatch.setenv("MCM_PUBLIC_URL", "https://pub.example:8443")
    d = Direct(tmp_path, local=False)
    try:
        assert d.ask("GET", "/api/rules", headers={"host": "pub.example"})[0] == 200
        assert d.ask("GET", "/api/rules", headers={"host": "kb.example"})[0] == 421
    finally:
        d.close()


def test_beyond_loopback_with_no_host_named_it_does_not_start(tmp_path, monkeypatch):
    monkeypatch.delenv("MCM_ALLOWED_HOSTS", raising=False)
    monkeypatch.delenv("MCM_PUBLIC_URL", raising=False)
    with pytest.raises(ValueError) as why:
        Direct(tmp_path, local=False)
    assert "MCM_ALLOWED_HOSTS" in str(why.value) and "MCM_PUBLIC_URL" in str(why.value)


def test_on_this_machine_the_actor_is_not_the_bodys(direct):
    here = f"http://127.0.0.1:{direct.port}"
    status, said = direct.ask("POST", f"/api/rules/{direct.rule}/metadata", {"importance": 2, "actor": BOSS},
                              {**WRITE, "origin": here})
    assert status == 200 and direct.storage.find_rule_by_title("numbat rule").updated_by == "admin-ui", said


def test_the_configured_actor_names_the_stdlib_admins_writes(tmp_path, monkeypatch):
    monkeypatch.setenv("MCM_ACTOR", "ops-eric")
    d = Direct(tmp_path)
    try:
        assert d.ask("POST", f"/api/rules/{d.rule}/metadata", {"importance": 2, "actor": BOSS}, WRITE)[0] == 200
        assert d.storage.find_rule_by_title("numbat rule").updated_by == "ops-eric"
    finally:
        d.close()


def test_the_paired_pages_ignore_an_actor_in_the_body(tmp_path):
    from mcm_engine.admin.paired import Pages
    from mcm_engine.backends import RuleRow
    from mcm_engine.replay_queries import open_context

    storage = open_context(str(tmp_path / "p.sqlite")).storage
    storage.insert_rule(RuleRow(id=0, title="numbat rule", keywords="k", content="body"))
    rule = storage.find_rule_by_title("numbat rule").id
    status, _ = _drive(Pages(storage), "POST", f"/api/rules/{rule}/metadata", body={"importance": 2, "actor": BOSS})
    assert status == 200 and storage.find_rule_by_title("numbat rule").updated_by == "client:7:laptop"


# --- numbers


def _drive(pages, method, path, query="", body=None):
    sent = []

    async def send(message):
        sent.append(message)

    raw = json.dumps(body).encode() if body is not None else b""

    async def receive():
        return {"type": "http.request", "body": raw, "more_body": False}

    headers = [(b"content-type", b"application/json"), (b"x-mcm-admin", b"1"), (b"host", b"127.0.0.1:1")]
    scope = {"path": "/admin" + path, "method": method, "query_string": query.encode(), "headers": headers}
    asyncio.run(pages(scope, receive, send, actor="client:7:laptop"))
    reply = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    try:
        return sent[0]["status"], json.loads(reply)
    except ValueError:
        return sent[0]["status"], {}


BAD_NUMBERS = [("limit", "\u00b2"), ("limit", "9" * 4400), ("limit", "-1"), ("limit", "1.5"), ("limit", "\u0663"),
               ("limit", " 3"), ("limit", "0x10"), ("min_importance", "\u00b2"), ("min_importance", "9" * 4400),
               ("min_importance", "-1"), ("min_importance", "abc")]


@pytest.mark.parametrize("name,value", BAD_NUMBERS)
def test_a_bad_number_in_the_query_is_a_400_naming_it_on_the_stdlib_admin(direct, name, value):
    status, said = direct.ask("GET", f"/api/rules?{name}={quote(value)}")
    assert status == 400 and name in said["error"], (status, said)


@pytest.mark.parametrize("name,value", BAD_NUMBERS)
def test_a_bad_number_in_the_query_is_a_400_naming_it_on_the_paired_pages(tmp_path, name, value):
    from mcm_engine.admin.paired import Pages
    from mcm_engine.replay_queries import open_context

    pages = Pages(open_context(str(tmp_path / "q.sqlite")).storage)
    status, said = _drive(pages, "GET", "/api/rules", f"{name}={quote(value)}")
    assert status == 400 and name in said["error"], (status, said)


def test_a_good_number_is_served_and_a_huge_one_is_clamped(direct):
    for query in ("limit=1", "limit=", "min_importance=0", "limit=99999999", "min_importance=999999999"):
        assert direct.ask("GET", f"/api/rules?{query}")[0] == 200, query


def test_a_digit_like_rule_id_in_the_path_is_not_a_rule(direct):
    for rule in ("\u0663", "\u00b2", "9" * 4400):
        assert direct.ask("POST", f"/api/rules/{quote(rule)}/metadata", {"importance": 2}, WRITE)[0] == 404, rule


# --- the Host header


HOSTS = [
    ("127.0.0.1", True), ("127.0.0.1:18490", True), ("localhost:18490", True), ("LOCALHOST:18490", True),
    ("[::1]", True), ("[::1]:18490", True), ("[::1]:18490", True),
    ("127.0.0.1:18490.evil.example", False), ("[::1].evil.example:18490", False),
    ("localhost:18490@evil.example", False), ("localhost.", False), ("localhost.:18490", False),
    ("user@localhost:18490", False), (" localhost:18490", False), ("localhost:18490 ", False), ("", False),
    ("localhost:1:2", False), ("::1", False), ("localhost:", False), ("localhost:\u0663", False),
    ("localhost:99999", False), ("localhost:0", False), ("evil.example", False), ("localhost evil.example", False),
]


@pytest.mark.parametrize("host,ok", HOSTS)
def test_the_host_header_is_read_strictly(host, ok):
    from mcm_engine.admin import service

    assert (service.host_refusal({"host": host}) == "") is ok, host


@pytest.mark.parametrize("host,ok", [("KB.Example", True), ("kb.example:8090", True), ("kb.example:8091", True),
                                     ("kb.example.", False), ("kb.example:8090@evil.example", False),
                                     ("kb.example.evil.example", False), ("evil.example", False)])
def test_a_named_host_is_matched_exactly_on_its_name(host, ok):
    from mcm_engine.admin import service

    assert (service.host_refusal({"host": host}, allowed=("kb.example",)) == "") is ok, host


# --- the request body


def _raw(port, head: bytes, then=None, wait=4.0):
    began = time.monotonic()
    s = socket.create_connection(("127.0.0.1", port), timeout=wait)
    try:
        s.sendall(head)
        if then:
            then(s)
        s.settimeout(wait)
        data = b""
        try:
            while True:
                chunk = s.recv(4096)
                if not chunk:
                    break
                data += chunk
        except (socket.timeout, ConnectionResetError):
            pass
    finally:
        s.close()
    status = int(data.split(b" ", 2)[1]) if data.startswith(b"HTTP/") else None
    return status, time.monotonic() - began


def _post(port, length=None, extra=b""):
    lines = [b"POST /api/rules/1/metadata HTTP/1.1", f"Host: 127.0.0.1:{port}".encode(),
             b"Content-Type: application/json", b"X-Mcm-Admin: 1", b"Connection: close"]
    if length is not None:
        lines.append(b"Content-Length: " + length)
    return b"\r\n".join(lines) + b"\r\n" + extra + b"\r\n"


@pytest.fixture
def quick(tmp_path):
    d = Direct(tmp_path, read_timeout=0.6)
    yield d
    d.close()


@pytest.mark.parametrize("length,status", [(None, 411), (b"-1", 400), (b"abc", 400), (b"\xc2\xb2", 400), (b"1 2", 400),
                                           (b"9" * 4400, 400), (b"65537", 413), (b"99999999", 413)])
def test_a_missing_bad_or_oversize_length_is_refused_before_any_body_is_read(quick, length, status):
    got, took = _raw(quick.port, _post(quick.port, length))
    assert got == status and took < 3.0, (got, took)


@pytest.mark.gauntlet("nothing-and-failed-return-the-same-value",
                      site="src/mcm_engine/admin/app.py:make_handler.Handler._body:except")
def test_a_body_that_never_comes_ends_within_the_bound(quick):
    got, took = _raw(quick.port, _post(quick.port, b"50"))
    assert got == 408 and took < 3.0, (got, took)


def test_a_body_dripped_slowly_ends_within_the_bound(quick):
    def drip(s):
        for _ in range(40):
            if select.select([s], [], [], 0.2)[0]:
                return
            s.sendall(b" ")

    got, took = _raw(quick.port, _post(quick.port, b"50"), drip, wait=10.0)
    assert got == 408 and took < 3.0, (got, took)


def test_headers_that_never_finish_end_within_the_bound(quick):
    got, took = _raw(quick.port, b"POST /api/rules/1/metadata HTTP/1.1\r\nHost: 127.0.0.1", wait=5.0)
    assert got is None and took < 3.0, (got, took)


@pytest.mark.gauntlet("one-default-tuned-for-one-member-applied-to-all", site="src/mcm_engine/admin/app.py:make_handler(read_timeout)")
@pytest.mark.gauntlet("one-default-tuned-for-one-member-applied-to-all", site="src/mcm_engine/admin/app.py:make_server(read_timeout)")
def test_without_a_stated_bound_the_one_in_service_is_used(direct):
    from mcm_engine.admin import service

    assert direct.httpd.RequestHandlerClass.timeout == service.READ_TIMEOUT == 10.0


def test_the_two_front_ends_share_one_body_limit():
    from mcm_engine.admin import paired, service

    assert paired.MAX_BODY == service.MAX_BODY == 65536


def test_a_body_at_the_limit_is_read(quick):
    pad = "x" * 60000
    status, said = quick.ask("POST", f"/api/rules/{quick.rule}/metadata", {"category": pad[:10], "pad": pad}, WRITE)
    assert status == 200, said


@pytest.mark.parametrize("host,ok", [("kb.example:9000", True), ("kb.example:9001", False), ("kb.example", False),
                                     ("KB.example:9000", True), ("other.example:9000", False)])
def test_an_entry_that_names_a_port_matches_that_port_only(host, ok):
    from mcm_engine.admin import service

    assert (service.host_refusal({"host": host}, allowed=("kb.example:9000",)) == "") is ok, host
