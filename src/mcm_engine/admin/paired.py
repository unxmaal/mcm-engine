"""The admin pages on the encrypted port, for a paired client that carries the admin mark (#475)."""
from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

from . import service

PREFIX = "/admin"
NOT_ALLOWED = "admin_not_allowed"
MAX_BODY = service.MAX_BODY
_STATIC = Path(__file__).parent / "static"
_METADATA = re.compile(r"/api/rules/([0-9]{1,18})/metadata")


def covers(path: str) -> bool:
    """Whether a path on the encrypted port belongs to the admin pages and to nothing else."""
    return path == PREFIX or path.startswith(PREFIX + "/")


def not_allowed(name: str) -> dict:
    return {"error": NOT_ALLOWED,
            "fix": f"this client is not marked for the admin pages; on the server run `mcm-engine clients admin {name}`"}


async def _send(send: Any, status: int, body: bytes, kind: str) -> None:
    await send({"type": "http.response.start", "status": status,
                "headers": [(b"content-type", kind.encode("ascii")), (b"content-length", str(len(body)).encode("ascii")),
                            *[(k.encode("ascii"), v.encode("ascii")) for k, v in service.PAGE_HEADERS.items()]]})
    await send({"type": "http.response.body", "body": body})


async def _json(send: Any, status: int, said: dict) -> None:
    await _send(send, status, json.dumps(said).encode("utf-8"), "application/json")


async def _body(receive: Any) -> bytes | None:
    raw = b""
    while True:
        message = await receive()
        if message["type"] != "http.request":
            return None
        raw += message.get("body", b"")
        if len(raw) > MAX_BODY:
            return None
        if not message.get("more_body"):
            return raw


class Pages:
    """The admin routes under PREFIX. The caller has already decided this client may see them."""

    def __init__(self, storage: Any):
        self.storage = storage
        self.pages = {"/": (_STATIC / "index.html").read_bytes(), "/graph": (_STATIC / "graph.html").read_bytes()}

    async def __call__(self, scope: dict, receive: Any, send: Any, *, actor: str) -> None:
        path, method = scope.get("path", "")[len(PREFIX):], scope.get("method", "")
        query = parse_qs((scope.get("query_string") or b"").decode("latin-1"))
        archived = service.truthy(query.get("include_archived", ["0"])[0])
        written = _METADATA.fullmatch(path)
        if path in self.pages or path in ("/api/rules", "/api/graph"):
            if method not in ("GET", "HEAD"):
                await _json(send, 405, {"error": "method_not_allowed"})
            elif path in self.pages:
                await _send(send, 200, self.pages[path] if method == "GET" else b"", "text/html; charset=utf-8")
            elif path == "/api/graph":
                await self._read(send, service.graph_payload, include_archived=archived)
            else:
                try:
                    smallest = service.parse_number("min_importance", query.get("min_importance", [""])[0], default=0)
                    most = service.parse_number("limit", query.get("limit", [""])[0])
                except service.BadParam as e:
                    await _json(send, 400, {"error": str(e)})
                    return
                await self._read(send, service.rules_payload, include_archived=archived,
                                 min_importance=smallest, limit=most)
        elif written:
            await self._write(scope, receive, send, int(written.group(1)), actor)
        else:
            await _json(send, 404, {"error": "not found"})

    async def _read(self, send: Any, payload: Any, **how: Any) -> None:
        try:
            said = await asyncio.to_thread(payload, self.storage, **how)
        except Exception as e:
            await _json(send, 500, {"error": type(e).__name__})
            return
        await _json(send, 200, said)

    async def _write(self, scope: dict, receive: Any, send: Any, rule_id: int, actor: str) -> None:
        if scope.get("method") != "POST":
            await _json(send, 405, {"error": "method_not_allowed"})
            return
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers") or []}
        refusal = service.write_refusal(headers)
        if refusal:
            await _json(send, 403, {"error": refusal})
            return
        raw = await _body(receive)
        if raw is None:
            await _json(send, 413, {"error": f"a change is at most {MAX_BODY} bytes"})
            return
        try:
            said = json.loads(raw or b"{}")
        except ValueError:
            said = None
        if not isinstance(said, dict):
            await _json(send, 400, {"error": "invalid JSON body"})
            return
        status, reply = await asyncio.to_thread(
            service.apply_metadata, self.storage, rule_id, importance=service.importance_of(said),
            scope=said.get("scope"), kind=said.get("kind"), category=said.get("category"), actor=actor)
        await _json(send, status, reply)
