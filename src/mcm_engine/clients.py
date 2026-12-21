"""Enrolled clients (#438): the pairing string, single-use enrollment, and the gate on the TLS listener."""
from __future__ import annotations

import asyncio
import base64
import binascii
import collections
import hashlib
import hmac
import json
import logging
import re
import secrets
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from . import identity
from .admin import paired as _admin
from .backends import ClientKeyKnown, ClientRow
from .principal import reset_principal, set_principal
from .tunables import env_float

PREFIX = "mcm-pair-v1."
ENROLL_PATH = "/api/v1/enroll"
PEER = "mcm_peer_certificate"
CLIENT = "mcm_client"
TTL_MINUTES = 10
MAX_TTL_MINUTES = 24 * 60
MAX_BODY = 65536
SEEN_EVERY = 60
REVOKE_CHECK = 5.0
CUT_WAIT = 2.0
_PIN = re.compile(r"sha256:[0-9a-f]{64}")
_TOKEN = re.compile(r"[0-9a-f]{16}\.[A-Za-z0-9_-]{22,128}")
_NO_TOKEN = hashlib.sha256(b"no such pairing token").hexdigest()
_log = logging.getLogger("mcm_engine.clients")


def revoke_check() -> float:
    """Seconds between looks at the registry while replies are open: how long a revoked client's stream lasts (#442)."""
    return max(0.2, env_float("MCM_REVOKE_CHECK", REVOKE_CHECK))


class ClientError(Exception):
    """Something about a client or a pairing string is wrong; the message never repeats a secret."""


class Refused(ClientError):
    """A request the TLS listener turns away, as the status and the one-word code it answers with."""

    def __init__(self, code: str, status: int):
        super().__init__(code)
        self.code, self.status = code, status

    def body(self) -> dict:
        return {"error": self.code}


@dataclass(frozen=True)
class Pairing:
    """What a client needs to enroll: where the server is, the pin of its key, a token, and when the token ends."""
    url: str
    pin: str
    token: str
    expires: int


def pairing_string(pairing: Pairing) -> str:
    """The one encoding: the prefix, then unpadded base64url of a JSON object with keys expires, pin, token, url."""
    raw = json.dumps({"expires": pairing.expires, "pin": pairing.pin, "token": pairing.token, "url": pairing.url},
                     sort_keys=True, separators=(",", ":")).encode("utf-8")
    return PREFIX + base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def parse_pairing(text: str) -> Pairing:
    """Read a pairing string back; anything else is refused without being repeated."""
    bad = ClientError("that is not a pairing string from `mcm-engine pair` (it starts with mcm-pair-v1.)")
    text = (text or "").strip()
    if not text.startswith(PREFIX):
        raise bad
    packed = text[len(PREFIX):].rstrip("=")
    try:
        said = json.loads(base64.b64decode(packed + "=" * (-len(packed) % 4), altchars=b"-_", validate=True))
    except (ValueError, binascii.Error):
        raise bad from None
    if not isinstance(said, dict):
        raise bad
    url, pin, token, expires = (said.get(k) for k in ("url", "pin", "token", "expires"))
    if not (isinstance(url, str) and url.startswith("https://") and len(url) > len("https://")
            and isinstance(pin, str) and _PIN.fullmatch(pin)
            and isinstance(token, str) and "." in token
            and isinstance(expires, int) and not isinstance(expires, bool) and expires > 0):
        raise bad
    return Pairing(url.rstrip("/"), pin, token, expires)


def _seconds(now: Optional[datetime]) -> int:
    return int((now or datetime.now(timezone.utc)).timestamp())


def _digest(secret: str) -> str:
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


def new_pairing(storage: Any, home: Path, *, url: str, name: str = "", ttl: int = TTL_MINUTES,
                now: Optional[datetime] = None) -> str:
    """A token good once and for ttl minutes, stored as a hash, packed with the server's address and pin."""
    if not url.startswith("https://"):
        raise ClientError("a client pairs over https only: give the server's address as https://host:port")
    if not 1 <= ttl <= MAX_TTL_MINUTES:
        raise ClientError(f"a pairing token lasts between 1 and {MAX_TTL_MINUTES} minutes")
    pin = identity.pin(home)
    tid, secret = secrets.token_hex(8), secrets.token_urlsafe(32)
    at = _seconds(now)
    storage.add_pairing(tid, _digest(secret), checked_name(name) if name.strip() else "", at, at + ttl * 60)
    return pairing_string(Pairing(url.rstrip("/"), pin, f"{tid}.{secret}", at + ttl * 60))


def enroll(storage: Any, home: Path, *, token: str, csr: str, name: str = "",
           now: Optional[datetime] = None) -> dict:
    """Use the token up and register the key that signed the request; reply with its certificate.
    The token is looked at first: without a live one nothing about a key is read, signed or answered."""
    no, at = Refused("pairing_refused", 403), _seconds(now)
    if not isinstance(token, str) or not _TOKEN.fullmatch(token):
        raise no
    tid, _, secret = token.partition(".")
    stored, digest = storage.get_pairing(tid), _digest(secret)
    if not hmac.compare_digest(stored.secret_hash if stored else _NO_TOKEN, digest) or stored is None:
        raise no
    if stored.used_at is not None or stored.expires_at <= at:
        raise no
    try:
        certificate, pin = identity.sign_client(home, csr, now=now)
    except identity.BadRequest:
        raise Refused("bad_csr", 400) from None
    try:
        # The store decides: its first statement uses the token up only if it is still unused and live.
        row = storage.enroll_client(tid, digest, at, name.strip(), pin)
    except ClientKeyKnown:
        raise Refused("key_known", 409) from None
    if row is None:
        raise Refused("pairing_refused", 403)
    return {"client": {"id": row.id, "name": row.name, "pin": row.spki}, "certificate": certificate,
            "not_after": at + identity.CLIENT_CERT_DAYS * 86400}


def check(storage: Any, der: Optional[bytes], *, now: Optional[datetime] = None,
          seen: Optional[dict] = None) -> ClientRow:
    """Who presented this certificate, by the pin of its key in the registry, asked on every request."""
    if not der:
        raise Refused("client_certificate_required", 401)
    try:
        pin = identity.pin_of_der(der)
    except Exception:
        raise Refused("client_certificate_required", 401) from None
    try:
        row = storage.get_client(pin)
    except Exception as e:
        _log.error("the client registry could not be read: %s", type(e).__name__)
        raise Refused("registry_unavailable", 503) from None
    if row is None:
        raise Refused("unknown_client", 403)
    if row.revoked_at is not None:
        raise Refused("revoked", 403)
    at = _seconds(now)
    if seen is not None and at - seen.get(row.id, 0) >= SEEN_EVERY:
        seen[row.id] = at
        try:
            storage.touch_client(row.id, at)
        except Exception as e:
            _log.warning("last seen was not recorded for client %s: %s", row.id, type(e).__name__)
    return row


def checked_name(name: str) -> str:
    """A client's name: not empty, and not all digits, which would read as another client's id."""
    name = (name or "").strip()
    if not name:
        raise ClientError("a client's name cannot be empty")
    if name.isdigit():
        raise ClientError(f"a client's name cannot be all digits ({name!r} would read as an id); add a letter")
    return name


def find(storage: Any, text: str, *, by_id: bool = False) -> ClientRow:
    """One client by its id or its name. A target that could mean two clients is refused, never guessed."""
    rows = storage.list_clients()
    numbered = [c for c in rows if text.isdigit() and c.id == int(text)]
    named = [] if by_id else [c for c in rows if c.name == text]
    if by_id and not numbered:
        raise ClientError(f"no client with the id {text!r}; `mcm-engine clients list` shows them")
    if len(named) > 1:
        raise ClientError(f"{len(named)} clients are named {text!r}; name one by its id, with --id")
    if numbered and named and numbered[0].id != named[0].id:
        raise ClientError(
            f"{text!r} is both the id of client {numbered[0].id} ({numbered[0].name}) and the name of client "
            f"{named[0].id}; nothing was changed. Say --id {text} for the first, or --id {named[0].id} for the second")
    if not numbered and not named:
        raise ClientError(f"no client with the id or name {text!r}; `mcm-engine clients list` shows them")
    return (numbered or named)[0]


async def _reply(send: Any, status: int, body: dict) -> None:
    raw = json.dumps(body).encode("utf-8")
    await send({"type": "http.response.start", "status": status, "headers": [
        (b"content-type", b"application/json"), (b"content-length", str(len(raw)).encode("ascii")),
        (b"cache-control", b"no-store")]})
    await send({"type": "http.response.body", "body": raw})


class _Open:
    """A reply in progress: whose it is, the task carrying it, how far it got, and why it was cut if it was."""
    __slots__ = ("client", "task", "begun", "ended", "cut")

    def __init__(self, client: int, task: Any):
        self.client, self.task, self.begun, self.ended, self.cut = client, task, False, False, None


class Gate:
    """Around the TLS listener's app only: enrollment, or a certificate whose key the registry knows."""

    def __init__(self, app: Any, storage: Any, home: Path):
        self.app, self.storage, self.home, self._seen = app, storage, Path(home), {}
        self._open: set = set()
        self._watch: Any = None
        self._admin: Any = None

    def watching(self) -> bool:
        return self._watch is not None and not self._watch.done()

    async def _rounds(self) -> None:
        """While a reply is open: one registry read a round, whatever the number of replies, and those of
        clients no longer enrolled are ended (#442). Not knowing is treated as no."""
        while self._open:
            await asyncio.sleep(revoke_check())
            if not self._open:
                break
            why, revoked = Refused("revoked", 403), set()
            try:
                rows = await asyncio.to_thread(self.storage.list_clients)
                live = {r.id for r in rows if r.revoked_at is None}
                revoked = {r.id for r in rows} - live
            except Exception as e:
                _log.error("the client registry could not be read, so the open replies are ended: %s", type(e).__name__)
                live, why = set(), Refused("registry_unavailable", 503)
            cut: collections.Counter = collections.Counter()
            for reply in list(self._open):
                if reply.client not in live and reply.cut is None:
                    reply.cut = why
                    reply.task.cancel()
                    cut[reply.client] += 1
            for client, n in sorted(cut.items()):
                if why.code == "revoked":
                    _log.warning("client %s is %s: %s open %s ended", client,
                                 "revoked" if client in revoked else "not in the registry", n,
                                 "reply" if n == 1 else "replies")

    async def _finish(self, reply: _Open, send: Any) -> None:
        """End a cut reply as a whole reply, so the connection can carry the refusal of the next request."""
        if reply.ended:
            return
        try:
            async with asyncio.timeout(CUT_WAIT):
                if reply.begun:
                    await send({"type": "http.response.body", "body": b"", "more_body": False})
                else:
                    await _reply(send, reply.cut.status, reply.cut.body())
        except TimeoutError:
            pass

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return
        if scope["type"] != "http":
            return
        try:
            if scope.get("path") == ENROLL_PATH:
                await _reply(send, 200, await self._enroll(scope, receive))
                return
            der = (scope.get("state") or {}).get(PEER)
            row = await asyncio.to_thread(check, self.storage, der, seen=self._seen)
        except Refused as no:
            await _reply(send, no.status, no.body())
            return
        except Exception as e:
            _log.error("a request on the TLS listener was not answered: %s", type(e).__name__)
            await _reply(send, 500, {"error": "server_error"})
            return
        if _admin.covers(scope.get("path", "")):
            # Under /admin nothing reaches the rest of the server, marked or not.
            if not row.admin:
                await _reply(send, 403, _admin.not_allowed(row.name))
                return
            if self._admin is None:
                self._admin = _admin.Pages(self.storage)
            await self._admin(scope, receive, send, actor=f"client:{row.id}:{row.name}")
            return
        scope = {**scope, "state": {**scope["state"], CLIENT: row.id}}
        bound = set_principal(f"client:{row.id}:{row.name}")
        reply = _Open(row.id, asyncio.current_task())

        async def tracked(message: dict) -> None:
            if message["type"] == "http.response.start":
                reply.begun = True
            elif message["type"] == "http.response.body" and not message.get("more_body"):
                reply.ended = True
            await send(message)

        self._open.add(reply)
        if not self.watching():
            self._watch = asyncio.get_running_loop().create_task(self._rounds())
        try:
            await self.app(scope, receive, tracked)
        except asyncio.CancelledError:
            # Ours when the round cut it; a second cancel on top is the listener stopping, and is passed on.
            if reply.cut is None or reply.task.uncancel() > 0:
                raise
        finally:
            self._open.discard(reply)
            reset_principal(bound)
        if reply.cut is not None:
            await self._finish(reply, send)

    async def _enroll(self, scope: dict, receive: Any) -> dict:
        """The one call that needs no certificate, and takes no notice of one."""
        if scope.get("method") != "POST":
            raise Refused("method_not_allowed", 405)
        headers = {k.lower(): v for k, v in scope.get("headers") or []}
        if headers.get(b"content-type", b"").split(b";")[0].strip().lower() != b"application/json":
            raise Refused("bad_content_type", 415)
        raw = b""
        while True:
            message = await receive()
            if message["type"] != "http.request":
                raise Refused("bad_request", 400)
            raw += message.get("body", b"")
            if len(raw) > MAX_BODY:
                raise Refused("too_large", 413)
            if not message.get("more_body"):
                break
        try:
            said = json.loads(raw)
        except ValueError:
            raise Refused("bad_json", 400) from None
        if not (isinstance(said, dict) and set(said) == {"token", "csr"} and isinstance(said["csr"], str)):
            raise Refused("bad_request", 400)
        return await asyncio.to_thread(enroll, self.storage, self.home, token=said["token"], csr=said["csr"])
