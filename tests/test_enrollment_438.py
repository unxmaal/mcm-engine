"""#438: a client enrolls once with a single-use token and is known after by its own key."""
from __future__ import annotations

import asyncio
import base64
import collections
import dataclasses
import inspect
import json
import threading
from datetime import datetime, timedelta, timezone

import pytest

from mcm_engine import backends
from mcm_engine.backends import Capability
from mcm_engine.replay_queries import open_context
from mcm_engine.schema import CORE_VERSION

from .identity_support import new_key
from .test_entries_only_193 import BACKENDS, _new_store, _raw, _tables

T0 = datetime(2027, 1, 1, tzinfo=timezone.utc)
URL = "https://kb.example:8443"
VERSION_SQL = "SELECT version FROM _mcm_versions WHERE component = 'core'"
TOKENS_SQL = "SELECT tid, secret_hash, name, expires_at, used_at, client_id FROM pairing_tokens ORDER BY id"
KEPT_SQL = "SELECT count(*) FROM entries WHERE title = 'kept'"
CLIENTS_SQL = "SELECT id, name, spki, revoked_at FROM clients ORDER BY id"


def _mods():
    from mcm_engine import clients, identity
    return clients, identity


@pytest.fixture(params=BACKENDS)
def ctx(request, tmp_path):
    store = _new_store(request.param, tmp_path)
    c = open_context(store)
    c.store, c.backend, c.home, c.tmp = store, request.param, tmp_path / "identity", tmp_path
    _mods()[1].ensure(c.home, now=T0)
    return c


def pair(ctx, *, name="laptop", now=T0, **more) -> str:
    clients, _ = _mods()
    return clients.new_pairing(ctx.storage, ctx.home, url=URL, name=name, now=now, **more)


def join(ctx, text: str, *, key="client", now=T0, name="", csr=None, token=None):
    clients, _ = _mods()
    made = new_key(ctx.tmp, key)[1] if csr is None else csr
    return clients.enroll(ctx.storage, ctx.home, token=clients.parse_pairing(text).token if token is None else token, csr=made,
                          name=name, now=now)


def der_of(pem: str) -> bytes:
    from cryptography import x509
    from cryptography.hazmat.primitives import serialization

    return x509.load_pem_x509_certificate(pem.encode("ascii")).public_bytes(serialization.Encoding.DER)


def refused(fn) -> tuple:
    clients, _ = _mods()
    with pytest.raises(clients.Refused) as e:
        fn()
    return e.value.code, e.value.status


# ---- the pairing string ----

def test_a_pairing_string_is_one_token_with_a_version_and_three_facts(ctx):
    clients, identity = _mods()
    text = pair(ctx)
    assert text.startswith("mcm-pair-v1.") and text.count(".") == 1 and " " not in text and "\n" not in text
    got = clients.parse_pairing(text)
    assert (got.url, got.pin) == (URL, identity.pin(ctx.home))
    assert got.expires == int((T0 + timedelta(minutes=10)).timestamp())
    assert clients.pairing_string(got) == text
    body = json.loads(base64.urlsafe_b64decode(text.split(".", 1)[1] + "=="))
    assert sorted(body) == ["expires", "pin", "token", "url"], "the documented fields, and no others"


@pytest.mark.parametrize("text", [
    "", "mcm-pair-v2.e30", "mcm-pair-v1.", "mcm-pair-v1.!!!", "mcm-pair-v1.e30", "nonsense",
    "mcm-pair-v1." + base64.urlsafe_b64encode(b'["a"]').decode(),
    "mcm-pair-v1." + base64.urlsafe_b64encode(json.dumps(
        {"url": "http://kb.example", "pin": "sha256:" + "0" * 64, "token": "a.b", "expires": 1}).encode()).decode(),
    "mcm-pair-v1." + base64.urlsafe_b64encode(json.dumps(
        {"url": URL, "pin": "md5:abc", "token": "a.b", "expires": 1}).encode()).decode(),
])
def test_a_string_that_is_not_a_pairing_string_is_refused(text):
    clients, _ = _mods()
    with pytest.raises(clients.ClientError) as e:
        clients.parse_pairing(text)
    assert text[12:] == "" or text[12:] not in str(e.value), "the refusal does not repeat what it was given"


def test_the_token_is_long_random_and_kept_only_as_a_hash(ctx):
    clients, _ = _mods()
    tokens = [clients.parse_pairing(pair(ctx)).token for _ in range(3)]
    assert len(set(tokens)) == 3
    for token in tokens:
        tid, secret = token.split(".")
        assert len(base64.urlsafe_b64decode(secret + "=" * (-len(secret) % 4))) >= 16, "at least 128 bits"
    stored = json.dumps(_raw(ctx.store, TOKENS_SQL, fetch=True), default=str)
    for token in tokens:
        tid, secret = token.split(".")
        assert tid in stored and secret not in stored and token not in stored
    assert "CONTROL" not in stored and "laptop" in stored, "the scan reads the rows it thinks it reads"


# ---- enrollment ----

def test_a_token_enrolls_one_client_and_returns_its_certificate(ctx):
    clients, identity = _mods()
    key_path, csr = new_key(ctx.tmp)
    got = join(ctx, pair(ctx, name="laptop"), csr=csr)
    row = got["client"]
    assert (row["name"], row["id"] > 0) == ("laptop", True)
    from cryptography import x509
    from cryptography.hazmat.primitives import serialization

    cert = x509.load_pem_x509_certificate(got["certificate"].encode("ascii"))
    mine = serialization.load_pem_private_key(key_path.read_bytes(), None).public_key()
    assert identity.pin_of(cert.public_key()) == identity.pin_of(mine)
    signer = x509.load_pem_x509_certificate((ctx.home / identity.SIGNER_CERT).read_bytes())
    cert.verify_directly_issued_by(signer)
    assert cert.not_valid_after_utc - T0 > timedelta(days=365 * 5), "long-lived: the registry is the authority"
    known = clients.check(ctx.storage, der_of(got["certificate"]), now=T0)
    assert (known.id, known.name, known.spki, known.revoked_at) == (row["id"], "laptop", identity.pin_of(mine), None)
    assert [c.name for c in ctx.storage.list_clients()] == ["laptop"]


def test_a_token_works_once(ctx):
    text = pair(ctx)
    join(ctx, text, key="a")
    assert refused(lambda: join(ctx, text, key="b")) == ("pairing_refused", 403)
    assert len(ctx.storage.list_clients()) == 1


def test_an_expired_token_is_refused_and_one_a_second_before_is_not(ctx):
    text = pair(ctx)
    late = T0 + timedelta(minutes=10)
    assert refused(lambda: join(ctx, text, key="a", now=late)) == ("pairing_refused", 403)
    assert ctx.storage.list_clients() == []
    join(ctx, text, key="b", now=late - timedelta(seconds=1))
    assert len(ctx.storage.list_clients()) == 1


def test_a_wrong_secret_under_a_real_token_id_is_refused_and_does_not_use_the_token_up(ctx):
    clients, _ = _mods()
    text = pair(ctx)
    tid, secret = clients.parse_pairing(text).token.split(".")
    forged = tid + "." + ("A" if secret[0] != "A" else "B") + secret[1:]
    assert refused(lambda: join(ctx, text, key="a", token=forged)) == ("pairing_refused", 403)
    assert refused(lambda: join(ctx, text, key="a", token="nope")) == ("pairing_refused", 403)
    assert refused(lambda: join(ctx, text, key="a", token="0" * 16 + "." + secret)) == ("pairing_refused", 403)
    assert _raw(ctx.store, TOKENS_SQL, fetch=True)[0][4] is None, "still unused"
    join(ctx, text, key="a")


def test_two_enrollments_racing_on_one_token_give_exactly_one_client(ctx):
    clients, _ = _mods()
    for round_ in range(5):
        text = pair(ctx, name=f"r{round_}")
        requests = [new_key(ctx.tmp, f"race-{round_}-{i}")[1] for i in range(6)]
        start, won, lost, other = threading.Barrier(len(requests)), [], [], []

        def go(csr):
            start.wait()
            try:
                won.append(join(ctx, text, csr=csr))
            except clients.Refused as e:
                lost.append(e.code)
            except Exception as e:  # noqa: BLE001
                other.append(repr(e))

        threads = [threading.Thread(target=go, args=(r,)) for r in requests]
        [t.start() for t in threads]
        [t.join(60) for t in threads]
        assert other == []
        assert (len(won), lost) == (1, ["pairing_refused"] * 5)
    assert len(ctx.storage.list_clients()) == 5


def test_a_key_the_registry_already_holds_cannot_enroll_again_and_the_token_is_kept(ctx):
    _, csr = new_key(ctx.tmp)
    first = join(ctx, pair(ctx), csr=csr)
    text = pair(ctx)
    assert refused(lambda: join(ctx, text, csr=csr)) == ("key_known", 409)
    assert ctx.storage.revoke_client(first["client"]["id"], int(T0.timestamp())) is True
    assert refused(lambda: join(ctx, text, csr=csr)) == ("key_known", 409), "a revoked key does not come back"
    join(ctx, text, key="fresh")
    assert [c.revoked_at is None for c in ctx.storage.list_clients()] == [False, True]


def test_the_store_itself_keeps_the_token_when_the_key_turns_out_to_be_known(ctx):
    """Two requests with one key and two tokens can both pass the first look; the store has the last word."""
    import hashlib

    clients, _ = _mods()
    first = join(ctx, pair(ctx), key="a")
    tid, secret = clients.parse_pairing(pair(ctx)).token.split(".")
    digest, at = hashlib.sha256(secret.encode()).hexdigest(), int(T0.timestamp())
    with pytest.raises(backends.ClientKeyKnown):
        ctx.storage.enroll_client(tid, digest, at, "again", first["client"]["pin"])
    assert ctx.storage.get_pairing(tid).used_at is None and len(ctx.storage.list_clients()) == 1
    assert ctx.storage.enroll_client(tid, "0" * 64, at, "x", "sha256:" + "1" * 64) is None, "wrong hash"
    made = ctx.storage.enroll_client(tid, digest, at, "", "sha256:" + "1" * 64)
    assert made.name == "laptop"
    assert ctx.storage.get_pairing(tid).used_at == at and ctx.storage.get_pairing(tid).client_id == made.id
    assert ctx.storage.enroll_client(tid, digest, at, "", "sha256:" + "2" * 64) is None, "used"


def _counting(monkeypatch):
    """Count everything costly or key-related an enrollment can reach."""
    import subprocess

    clients, identity = _mods()
    seen = collections.Counter()

    def count(owner, name):
        real = getattr(owner, name)

        def wrapped(*a, **k):
            seen[name] += 1
            return real(*a, **k)

        monkeypatch.setattr(owner, name, wrapped)

    for name in ("sign_client", "read_request", "ensure_signer", "others_can_read", "private", "_load"):
        count(identity, name)
    for name in ("run", "Popen"):
        count(subprocess, name)
    return seen


def test_a_caller_with_no_valid_token_costs_no_signature_no_key_work_and_no_process(ctx, monkeypatch):
    clients, identity = _mods()
    identity.ensure_signer(ctx.home, now=T0)
    used, expired, live = pair(ctx), pair(ctx, ttl=1), pair(ctx)
    join(ctx, used, key="first")
    tid, secret = clients.parse_pairing(live).token.split(".")
    _, csr = new_key(ctx.tmp, "asker")
    asked = []
    real = ctx.storage.get_client
    monkeypatch.setattr(ctx.storage, "get_client", lambda spki: asked.append(spki) or real(spki))
    seen = _counting(monkeypatch)
    late = T0 + timedelta(minutes=5)
    for token in ("0" * 16 + "." + secret, tid + "." + "A" * 43, clients.parse_pairing(used).token,
                  clients.parse_pairing(expired).token, "nonsense", ""):
        for _ in range(20):
            assert refused(lambda t=token: join(ctx, live, csr=csr, token=t, now=late)) == ("pairing_refused", 403)
    assert dict(seen) == {} and asked == [], "120 refusals: nothing signed, no key read, no process, no registry lookup"
    join(ctx, live, csr=csr, now=late)
    assert seen["sign_client"] == 1, "control: the counter sees the one enrollment that had a token"


def test_enrolling_does_not_recheck_who_can_read_the_signing_key(ctx, monkeypatch):
    """That check starts a process on Windows; it belongs to the server's start, once."""
    _, identity = _mods()
    identity.ensure_signer(ctx.home, now=T0)
    seen = _counting(monkeypatch)
    for i in range(3):
        join(ctx, pair(ctx), key=f"k{i}")
    assert seen["sign_client"] == 3
    assert not {"ensure_signer", "others_can_read", "private", "run", "Popen"} & set(seen), dict(seen)
    identity.ensure_signer(ctx.home, now=T0)
    assert seen["others_can_read"] >= 1, "control: the start does check, and the counter sees it"


def test_a_made_up_token_never_learns_whether_a_key_is_registered(ctx):
    _, csr = new_key(ctx.tmp, "known")
    join(ctx, pair(ctx), csr=csr)
    _, fresh = new_key(ctx.tmp, "fresh")
    live = pair(ctx)
    for token in ("0" * 16 + "." + "A" * 43, "nonsense", ""):
        answers = {refused(lambda c=c: join(ctx, live, csr=c, token=token)) for c in (csr, fresh, "not a request")}
        assert answers == {("pairing_refused", 403)}, "one answer whatever came with it"
    assert refused(lambda: join(ctx, live, csr=csr)) == ("key_known", 409), "only a real token is told the key is known"


ODD_TOKENS = ["\ud800.x", "a.\ud800", "", ".", ".x", "x.", "%.%", "a\x00b.c", "\u00e9.\u00fc", "a" * 5000, "a." * 2000,
              " ", "0" * 16 + "." + "A" * 43 + "\n", 5, 1.5, None, True, [], ["a.b"], {}, {"a": "b"}]


@pytest.mark.parametrize("odd", ODD_TOKENS, ids=[repr(o)[:24] for o in ODD_TOKENS])
def test_a_token_of_any_wrong_shape_is_the_same_refusal_as_a_wrong_token(ctx, odd):
    clients, _ = _mods()
    seen = []
    gate = clients.Gate(_inner(seen), ctx.storage, ctx.home)
    body = json.dumps({"token": odd, "csr": new_key(ctx.tmp, "odd")[1]}).encode()
    status, raw = _ask(gate, "/api/v1/enroll", method="POST", body=body,
                       headers=(("content-type", "application/json"),))
    assert (status, json.loads(raw)) == (403, {"error": "pairing_refused"})
    assert ctx.storage.list_clients() == [] and seen == []


def test_two_tokens_racing_with_one_key_give_one_client_and_leave_the_other_token_unused(ctx):
    clients, _ = _mods()
    for round_ in range(5):
        tokens = [clients.parse_pairing(pair(ctx, name=f"t{round_}-{i}")).token for i in range(2)]
        _, csr = new_key(ctx.tmp, f"shared-{round_}")
        start, won, lost, other = threading.Barrier(2), [], [], []

        def go(token):
            start.wait()
            try:
                won.append((token, join(ctx, "", csr=csr, token=token)))
            except clients.Refused as e:
                lost.append((token, e.code))
            except Exception as e:  # noqa: BLE001
                other.append(repr(e))

        threads = [threading.Thread(target=go, args=(t,)) for t in tokens]
        [t.start() for t in threads]
        [t.join(60) for t in threads]
        assert other == [] and len(won) == 1 and [code for _, code in lost] == ["key_known"]
        loser = lost[0][0]
        assert ctx.storage.get_pairing(loser.split(".")[0]).used_at is None, "the token that lost is still good"
        join(ctx, "", key=f"other-{round_}", token=loser)
    assert len(ctx.storage.list_clients()) == 10


def test_a_name_that_reads_as_an_id_is_refused_and_a_target_is_never_guessed(ctx):
    clients, _ = _mods()
    from mcm_engine.backends import ClientRow

    for name in ("2", "007", " 42 "):
        with pytest.raises(clients.ClientError, match="digits"):
            pair(ctx, name=name)
        with pytest.raises(clients.ClientError, match="digits"):
            clients.checked_name(name)
    assert clients.checked_name(" laptop-2 ") == "laptop-2"
    with pytest.raises(clients.ClientError, match="empty"):
        clients.checked_name("  ")
    join(ctx, pair(ctx, name="laptop"), key="a"), join(ctx, pair(ctx, name="server"), key="b")
    # a store written before the rule, or by hand: a third client whose name is another client's id
    ctx.storage.copy_client(ClientRow(id=3, name="2", spki="sha256:" + "3" * 64, enrolled_at=1))
    with pytest.raises(clients.ClientError, match="both") as e:
        clients.find(ctx.storage, "2")
    assert "server" in str(e.value) and "--id" in str(e.value)
    assert clients.find(ctx.storage, "2", by_id=True).name == "server"
    assert clients.find(ctx.storage, "3").name == "2" and clients.find(ctx.storage, "server").id == 2
    with pytest.raises(clients.ClientError, match="no client"):
        clients.find(ctx.storage, "9", by_id=True)
    with pytest.raises(clients.ClientError, match="no client"):
        clients.find(ctx.storage, "server", by_id=True)


def test_a_request_not_signed_by_its_own_key_or_of_another_kind_is_refused_and_keeps_the_token(ctx):
    text = pair(ctx)
    _, good = new_key(ctx.tmp, "good")
    _, rsa = new_key(ctx.tmp, "rsa", kind="rsa")
    lines = good.strip().splitlines()
    raw = bytearray(base64.b64decode("".join(lines[1:-1])))
    raw[-1] ^= 0x01  # inside the signature, so it still reads as a request
    forged = "\n".join([lines[0], base64.b64encode(bytes(raw)).decode(), lines[-1]]) + "\n"
    from cryptography import x509

    assert x509.load_pem_x509_csr(forged.encode()).is_signature_valid is False, "it parses; only the signature is off"
    for bad in (forged, rsa, "not a request", ""):
        code, status = refused(lambda bad=bad: join(ctx, text, csr=bad))
        assert (code, status) == ("bad_csr", 400)
    assert ctx.storage.list_clients() == []
    join(ctx, text, csr=good)


def test_a_refusal_never_repeats_the_token_or_the_request(ctx):
    clients, _ = _mods()
    text = pair(ctx)
    token = clients.parse_pairing(text).token
    join(ctx, text, key="a")
    with pytest.raises(clients.Refused) as e:
        join(ctx, text, key="b")
    said = json.dumps(e.value.body()) + str(e.value) + repr(e.value)
    assert token not in said and token.split(".")[1] not in said


# ---- who a certificate is ----

def test_a_certificate_from_the_signer_for_a_key_that_never_enrolled_is_refused(ctx):
    clients, identity = _mods()
    join(ctx, pair(ctx), key="real")
    _, csr = new_key(ctx.tmp, "minted")
    pem, _pin = identity.sign_client(ctx.home, csr, now=T0)
    assert refused(lambda: clients.check(ctx.storage, der_of(pem), now=T0)) == ("unknown_client", 403)


def test_no_certificate_is_refused_and_so_is_one_that_cannot_be_read(ctx):
    clients, _ = _mods()
    assert refused(lambda: clients.check(ctx.storage, None, now=T0)) == ("client_certificate_required", 401)
    assert refused(lambda: clients.check(ctx.storage, b"", now=T0)) == ("client_certificate_required", 401)
    assert refused(lambda: clients.check(ctx.storage, b"not der", now=T0)) == ("client_certificate_required", 401)


def test_revoking_one_client_refuses_it_and_leaves_the_others(ctx):
    clients, _ = _mods()
    a, b = join(ctx, pair(ctx, name="a"), key="a"), join(ctx, pair(ctx, name="b"), key="b")
    assert ctx.storage.revoke_client(a["client"]["id"], int(T0.timestamp())) is True
    assert refused(lambda: clients.check(ctx.storage, der_of(a["certificate"]), now=T0)) == ("revoked", 403)
    assert clients.check(ctx.storage, der_of(b["certificate"]), now=T0).name == "b"
    assert ctx.storage.revoke_client(a["client"]["id"], int(T0.timestamp())) is False, "already revoked"
    assert ctx.storage.revoke_client(999, int(T0.timestamp())) is False


def test_every_registry_write_is_seen_at_once_by_another_connection(ctx):
    """The server and the `clients` command are two processes on one store."""
    def other():
        return open_context(ctx.store).storage

    text = pair(ctx, name="first")
    assert other().get_pairing(_mods()[0].parse_pairing(text).token.split(".")[0]) is not None
    got = join(ctx, text)
    spki, at = got["client"]["pin"], int(T0.timestamp())
    assert other().get_client(spki).name == "first"
    ctx.storage.touch_client(got["client"]["id"], at)
    assert other().get_client(spki).last_seen_at == at
    ctx.storage.rename_client(got["client"]["id"], "second")
    assert other().get_client(spki).name == "second"
    assert other().revoke_client(got["client"]["id"], at) is True, "and it can write straight after"
    assert ctx.storage.get_client(spki).revoked_at == at


def test_a_registry_that_cannot_be_read_is_not_an_unknown_client(ctx):
    clients, _ = _mods()
    got = join(ctx, pair(ctx))

    class Down:
        def get_client(self, spki):
            raise RuntimeError("the store is away")

    assert refused(lambda: clients.check(Down(), der_of(got["certificate"]), now=T0)) == ("registry_unavailable", 503)


def test_a_client_can_be_renamed_and_found_by_id_or_name(ctx):
    clients, _ = _mods()
    a = join(ctx, pair(ctx, name="old"), key="a")
    join(ctx, pair(ctx, name="twin"), key="b"), join(ctx, pair(ctx, name="twin"), key="c")
    assert ctx.storage.rename_client(a["client"]["id"], "new") is True
    assert clients.find(ctx.storage, "new").id == a["client"]["id"] == clients.find(ctx.storage, str(a["client"]["id"])).id
    with pytest.raises(clients.ClientError, match="2 clients"):
        clients.find(ctx.storage, "twin")
    with pytest.raises(clients.ClientError, match="no client"):
        clients.find(ctx.storage, "old")


def test_last_seen_is_written_at_most_once_a_minute_per_client(ctx):
    clients, _ = _mods()
    got = join(ctx, pair(ctx))
    der, seen = der_of(got["certificate"]), {}
    assert ctx.storage.list_clients()[0].last_seen_at is None
    clients.check(ctx.storage, der, now=T0, seen=seen)
    first = ctx.storage.list_clients()[0].last_seen_at
    clients.check(ctx.storage, der, now=T0 + timedelta(seconds=30), seen=seen)
    assert ctx.storage.list_clients()[0].last_seen_at == first == int(T0.timestamp())
    clients.check(ctx.storage, der, now=T0 + timedelta(seconds=61), seen=seen)
    assert ctx.storage.list_clients()[0].last_seen_at == first + 61


# ---- the signing key ----

def test_the_signing_key_is_its_own_key_and_never_the_listeners(ctx):
    _, identity = _mods()
    from cryptography import x509
    from cryptography.hazmat.primitives import serialization

    ident = identity.ensure(ctx.home, now=T0)
    signer = identity.ensure_signer(ctx.home, now=T0)
    assert signer.key.name == identity.SIGNER_KEY and signer.key.parent == ctx.home
    signer_pin = identity.pin_of(serialization.load_pem_private_key(signer.key.read_bytes(), None).public_key())
    assert signer_pin != ident.pin
    served = x509.load_pem_x509_certificate(ident.cert.read_bytes())
    assert identity.pin_of(served.public_key()) == ident.pin
    with pytest.raises(Exception):
        served.verify_directly_issued_by(x509.load_pem_x509_certificate(signer.cert.read_bytes()))
    again = identity.ensure_signer(ctx.home, now=T0)
    assert (again.made_key, again.made_cert) == (False, False)
    assert identity.others_can_read(signer.key) == []


def test_a_signing_certificate_remade_from_the_same_key_still_vouches_for_old_clients(ctx):
    _, identity = _mods()
    from cryptography import x509

    got = join(ctx, pair(ctx))
    before = (ctx.home / identity.SIGNER_CERT).read_bytes()
    far = T0 + timedelta(days=identity.SIGNER_DAYS - 1)
    again = identity.ensure_signer(ctx.home, now=far)
    assert again.made_cert is True and again.made_key is False and again.cert.read_bytes() != before
    cert = x509.load_pem_x509_certificate(got["certificate"].encode("ascii"))
    cert.verify_directly_issued_by(x509.load_pem_x509_certificate(again.cert.read_bytes()))


def test_a_damaged_signing_key_is_named_and_left_alone(ctx):
    _, identity = _mods()
    signer = identity.ensure_signer(ctx.home, now=T0)
    signer.key.write_bytes(b"not a key\n")
    with pytest.raises(identity.IdentityError) as e:
        identity.ensure_signer(ctx.home, now=T0)
    assert str(signer.key) in str(e.value) and signer.key.read_bytes() == b"not a key\n"
    assert "identity replace" not in str(e.value), "the advice for the server key does not fit this one"


def test_replacing_the_server_key_leaves_the_signing_key_and_the_clients(ctx):
    clients, identity = _mods()
    got = join(ctx, pair(ctx))
    before = (ctx.home / identity.SIGNER_KEY).read_bytes()
    identity.replace(ctx.home, now=T0)
    assert (ctx.home / identity.SIGNER_KEY).read_bytes() == before
    assert clients.check(ctx.storage, der_of(got["certificate"]), now=T0).id == got["client"]["id"]


# ---- the gate, as an ASGI layer ----

def _ask(gate, path, *, peer=None, method="GET", client=("10.0.0.1", 1111), body=b"", headers=()):
    from mcm_engine import clients

    sent, inbox = [], [{"type": "http.request", "body": body, "more_body": False}]

    async def receive():
        return inbox.pop(0) if inbox else {"type": "http.disconnect"}

    async def send(message):
        sent.append(message)

    scope = {"type": "http", "method": method, "path": path, "raw_path": path.encode(), "query_string": b"",
             "headers": [(k.encode(), v.encode()) for k, v in headers], "client": client, "scheme": "https",
             "state": {} if peer is None else {clients.PEER: peer}}
    asyncio.run(gate(scope, receive, send))
    status = sent[0]["status"]
    raw = b"".join(m.get("body", b"") for m in sent[1:])
    return status, raw


def _inner(seen):
    async def app(scope, receive, send):
        from mcm_engine.principal import get_transport_principal

        seen.append((scope["path"], get_transport_principal()))
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"inner"})
    return app


def test_the_gate_serves_a_known_client_as_itself_and_nothing_else(ctx):
    clients, identity = _mods()
    from mcm_engine.principal import get_transport_principal

    got = join(ctx, pair(ctx, name="laptop"))
    der, seen = der_of(got["certificate"]), []
    gate = clients.Gate(_inner(seen), ctx.storage, ctx.home)
    assert _ask(gate, "/api/v1/capabilities", peer=der) == (200, b"inner")
    assert seen == [("/api/v1/capabilities", f"client:{got['client']['id']}:laptop")]
    assert get_transport_principal() is None, "the principal does not outlive the request"
    for path in ("/api", "/api/v1/capabilities", "/mcp", "/sse", "/healthz", "/readyz", "/v1/claims", "/"):
        status, raw = _ask(gate, path)
        assert status == 401 and json.loads(raw) == {"error": "client_certificate_required"}, path
    _, csr = new_key(ctx.tmp, "minted")
    status, raw = _ask(gate, "/api", peer=der_of(identity.sign_client(ctx.home, csr, now=T0)[0]))
    assert (status, json.loads(raw)) == (403, {"error": "unknown_client"})
    assert len(seen) == 1, "nothing but the known client reached the app"


def test_the_gate_asks_the_registry_on_every_request_so_a_revocation_bites_at_once(ctx):
    clients, _ = _mods()
    got = join(ctx, pair(ctx))
    der, seen = der_of(got["certificate"]), []
    gate = clients.Gate(_inner(seen), ctx.storage, ctx.home)
    assert _ask(gate, "/api", peer=der)[0] == 200
    ctx.storage.revoke_client(got["client"]["id"], int(T0.timestamp()))
    status, raw = _ask(gate, "/api", peer=der)
    assert (status, json.loads(raw)) == (403, {"error": "revoked"}) and len(seen) == 1


def test_a_client_whose_address_changes_is_still_itself(ctx):
    clients, _ = _mods()
    got = join(ctx, pair(ctx))
    der, seen = der_of(got["certificate"]), []
    gate = clients.Gate(_inner(seen), ctx.storage, ctx.home)
    for address in (("10.0.0.1", 1111), ("192.0.2.9", 40000), ("2001:db8::7", 5), None):
        assert _ask(gate, "/api", peer=der, client=address)[0] == 200
    assert len({who for _, who in seen}) == 1 and len(seen) == 4


def test_enrollment_through_the_gate_needs_no_certificate_and_ignores_one(ctx):
    clients, _ = _mods()
    seen = []
    gate = clients.Gate(_inner(seen), ctx.storage, ctx.home)
    old = join(ctx, pair(ctx, name="old"), key="old")
    ctx.storage.revoke_client(old["client"]["id"], 1)
    token = clients.parse_pairing(pair(ctx, name="next", now=None)).token
    _, csr = new_key(ctx.tmp, "next")
    body = json.dumps({"token": token, "csr": csr}).encode()
    json_type = (("content-type", "application/json"),)
    status, raw = _ask(gate, "/api/v1/enroll", method="POST", body=body, headers=json_type,
                       peer=der_of(old["certificate"]))
    said = json.loads(raw)
    assert status == 200 and said["client"]["name"] == "next" and "BEGIN CERTIFICATE" in said["certificate"]
    assert token not in raw.decode() and seen == [], "the reply holds no token and the app was never called"
    assert _ask(gate, "/api", peer=der_of(old["certificate"]))[0] == 403, "the revoked key stays revoked"
    assert _ask(gate, "/api", peer=der_of(said["certificate"]))[0] == 200
    again = _ask(gate, "/api/v1/enroll", method="POST", body=body, headers=json_type)
    assert (again[0], json.loads(again[1])) == (403, {"error": "pairing_refused"}), "the same request again"
    body = json.dumps({"token": token, "csr": new_key(ctx.tmp, "thief")[1]}).encode()
    again = _ask(gate, "/api/v1/enroll", method="POST", body=body, headers=json_type)
    assert (again[0], json.loads(again[1])) == (403, {"error": "pairing_refused"}), "the token again, another key"


@pytest.mark.parametrize("method,headers,body,want", [
    ("GET", (), b"", (405, "method_not_allowed")),
    ("POST", (("content-type", "text/plain"),), b"{}", (415, "bad_content_type")),
    ("POST", (("content-type", "application/json"),), b"{", (400, "bad_json")),
    ("POST", (("content-type", "application/json"),), b"[]", (400, "bad_request")),
    ("POST", (("content-type", "application/json"),), b'{"token": "a.b", "csr": 5}', (400, "bad_request")),
    ("POST", (("content-type", "application/json"),), b'{"token": "a.b"}', (400, "bad_request")),
    ("POST", (("content-type", "application/json"),), b'{"token": "a.b", "csr": "x", "name": "mine"}', (400, "bad_request")),
    ("POST", (("content-type", "application/json"),), b'{"token":"a.b","csr":"' + b"x" * 70000 + b'"}', (413, "too_large")),
])
def test_a_malformed_enrollment_is_refused_in_json_and_says_why(ctx, method, headers, body, want):
    clients, _ = _mods()
    gate = clients.Gate(_inner([]), ctx.storage, ctx.home)
    status, raw = _ask(gate, "/api/v1/enroll", method=method, body=body, headers=headers)
    assert (status, json.loads(raw)["error"]) == want
    assert b"xxxxxxxx" not in raw, "what was sent is not sent back"


def test_the_gate_refuses_a_websocket_and_fails_closed_when_the_state_is_missing(ctx):
    clients, _ = _mods()
    seen, sent = [], []
    gate = clients.Gate(_inner(seen), ctx.storage, ctx.home)

    async def send(message):
        sent.append(message)

    async def receive():
        return {"type": "websocket.connect"}

    asyncio.run(gate({"type": "websocket", "path": "/x", "state": {}}, receive, send))
    assert sent == [{"type": "websocket.close", "code": 1008}] and seen == []
    sent.clear()
    asyncio.run(gate({"type": "http", "method": "GET", "path": "/api", "headers": []}, receive, send))
    assert sent[0]["status"] == 401 and seen == [], "a scope with no state at all is a client with no certificate"


# ---- the store ----

def test_both_adapters_declare_the_capability_and_the_row():
    from mcm_engine.adapters.postgres.storage import PostgresStorage
    from mcm_engine.adapters.sqlite.storage import SqliteStorage

    assert Capability.CLIENT_REGISTRY.value == "client_registry"
    names = ("add_pairing", "get_pairing", "enroll_client", "get_client", "list_clients", "revoke_client",
             "rename_client", "touch_client", "copy_client")
    for adapter in (SqliteStorage, PostgresStorage):
        assert Capability.CLIENT_REGISTRY in adapter.capabilities
        assert all(callable(getattr(adapter, n)) for n in names)
    assert all(hasattr(backends.StorageBackend, n) for n in names)
    assert [f.name for f in dataclasses.fields(backends.ClientRow)] == [
        "id", "name", "spki", "enrolled_at", "last_seen_at", "revoked_at", "admin"]


@pytest.mark.parametrize("backend", BACKENDS)
def test_a_store_of_schema_28_gains_the_registry_and_loses_nothing(backend, tmp_path):
    from mcm_engine.backends import KnowledgeRow

    store = _new_store(backend, tmp_path)
    s = open_context(store).storage
    kept = s.insert_knowledge(KnowledgeRow(id=0, topic="kept", summary="through the migration"))
    del s
    _raw(store, "DROP TABLE IF EXISTS pairing_tokens")
    _raw(store, "DROP TABLE IF EXISTS clients")
    _raw(store, "UPDATE _mcm_versions SET version = 28 WHERE component = 'core'")
    assert not {"clients", "pairing_tokens"} & _tables(store)

    s = open_context(store).storage
    assert _raw(store, VERSION_SQL, fetch=True)[0][0] == CORE_VERSION >= 29
    assert {"clients", "pairing_tokens"} <= _tables(store)
    assert kept and _raw(store, KEPT_SQL, fetch=True)[0][0] == 1 and s.list_clients() == []
    s = open_context(store).storage
    assert _raw(store, VERSION_SQL, fetch=True)[0][0] == CORE_VERSION, "a second start changes nothing"


@pytest.mark.parametrize("backend", BACKENDS)
def test_a_build_of_schema_28_still_starts_and_serves_on_the_new_store(backend, tmp_path, monkeypatch):
    from mcm_engine import schema
    from mcm_engine.backends import KnowledgeRow

    store = _new_store(backend, tmp_path)
    c = open_context(store)
    c.store, c.home, c.tmp = store, tmp_path / "identity", tmp_path
    _mods()[1].ensure(c.home, now=T0)
    join(c, pair(c))
    del c
    monkeypatch.setattr(schema, "CORE_VERSION", 28)
    if backend == "postgres":
        from mcm_engine.adapters.postgres import storage as pg
        monkeypatch.setattr(pg, "CORE_VERSION", 28)
    old = open_context(store).storage
    assert _raw(store, VERSION_SQL, fetch=True)[0][0] == CORE_VERSION
    new = old.insert_knowledge(KnowledgeRow(id=0, topic="later", summary="written by 28"))
    assert new and _raw(store, KEPT_SQL.replace("kept", "later"), fetch=True)[0][0] == 1
    assert len(_raw(store, CLIENTS_SQL, fetch=True)) == 1, "the registry is still there for the newer build"


def test_a_store_with_no_clients_yet_refuses_nothing_on_the_plain_side(ctx):
    assert ctx.storage.list_clients() == [] and ctx.storage.get_client("sha256:" + "0" * 64) is None
    assert ctx.storage.get_pairing("0" * 16) is None


def test_a_copied_store_keeps_its_clients_and_their_revocations(ctx, tmp_path):
    from mcm_engine.migrate import migrate, open_storage

    a, b = join(ctx, pair(ctx, name="a"), key="a"), join(ctx, pair(ctx, name="b"), key="b")
    ctx.storage.revoke_client(a["client"]["id"], 77)
    dest = open_storage(f"sqlite:///{tmp_path / 'copy.sqlite'}")
    migrate(ctx.storage, dest)
    got = {c.name: (c.spki, c.revoked_at) for c in dest.list_clients()}
    want = {c.name: (c.spki, c.revoked_at) for c in ctx.storage.list_clients()}
    assert got == want and got["a"][1] == 77 and got["b"][1] is None
    assert _raw(str(tmp_path / "copy.sqlite"), "SELECT count(*) FROM pairing_tokens", fetch=True)[0][0] == 0, \
        "tokens are not carried: an unused one would be a live credential in the copy"


def test_a_store_with_no_registry_gets_no_encrypted_port_and_is_told(tmp_path, monkeypatch, capfd):
    import types

    import uvicorn

    from mcm_engine import transport

    ran = []
    monkeypatch.setattr(transport, "_configure_transport_security", lambda *a, **k: None)
    monkeypatch.setattr(transport, "build_asgi_app", lambda *a, **k: object())
    monkeypatch.setattr(uvicorn.Server, "run", lambda self, *a, **k: ran.append(self.config.port))

    async def opened(*a, **k):
        raise AssertionError("the encrypted port was opened")

    monkeypatch.setattr(transport, "_serve_both", opened)
    server = types.SimpleNamespace(ctx=types.SimpleNamespace(storage=types.SimpleNamespace(capabilities=frozenset())))
    transport.serve(server, port=18080, tls_port=18443, identity_dir=tmp_path / "id")
    said = capfd.readouterr().err
    assert ran == [18080] and not (tmp_path / "id").exists(), "plain only, and no key was made"
    assert "no client registry" in said and "encrypted port is not opened" in said


def test_ci_runs_the_last_release_on_a_store_this_checkout_migrated():
    from .identity_support import REPO

    ci = (REPO / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    script = (REPO / ".github" / "scripts" / "older_image_smoke.sh").read_text(encoding="utf-8")
    assert "older_image_smoke.sh ghcr.io/unxmaal/mcm-engine:" in ci
    assert "SELECT count(*) FROM clients" in script and "add_knowledge" in script and "/readyz" in script


# ---- what the listener leans on in uvicorn ----

def test_uvicorn_still_hands_a_protocols_app_state_to_the_request():
    import uvicorn
    from uvicorn.protocols.http import h11_impl

    from mcm_engine import transport

    why = (f"uvicorn {uvicorn.__version__}: mcm_engine.transport.peer_protocol() subclasses "
           "uvicorn.protocols.http.h11_impl.H11Protocol and puts the client's certificate in its `app_state`, "
           "which uvicorn copies into each request's scope['state']. If that moved, every client on the TLS "
           "listener is refused (401) until the hand-over is rewritten.")
    assert "app_state" in inspect.signature(h11_impl.H11Protocol.__init__).parameters, why
    source = inspect.getsource(h11_impl.H11Protocol)
    assert '"state": self.app_state.copy()' in source, why
    assert "def connection_made" in source, why
    proto = transport.peer_protocol()
    assert issubclass(proto, h11_impl.H11Protocol) and proto is transport.peer_protocol(), why
    assert set(vars(proto)) - {"__module__", "__qualname__", "__doc__", "__firstlineno__",
                               "__static_attributes__"} == {
        "connection_made", "shutdown", "on_response_complete", "_drop_if_closing"}, "the subclass changes three methods"
    stop = ("the subclass drops a closed connection at a stop (#446) from uvicorn's `shutdown` and "
            "`on_response_complete`; if they moved, an idle TLS client costs the whole grace period again")
    assert "def shutdown(self)" in source and "def on_response_complete(self)" in source, stop
    assert "self.transport.close()" in inspect.getsource(h11_impl.H11Protocol.shutdown), stop
