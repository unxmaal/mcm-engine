"""MCP tool calls over streamable HTTP using only the standard library (#266).

A hook process lives for one event, and importing the MCP SDK costs more than
the call it makes. This speaks the little of the protocol a tool call needs.
"""
from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.request
from typing import Optional

PROTOCOL_VERSION = "2025-03-26"
_ACCEPT = "application/json, text/event-stream"


class McpHttpError(RuntimeError):
    """The server answered, but not with a usable result."""


def _remaining(deadline: Optional[float]) -> Optional[float]:
    if deadline is None:
        return None
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError("mcp http call ran out of time")
    return left


def _read_message(resp, want_id) -> Optional[dict]:
    """The JSON-RPC message answering ``want_id`` from a JSON or SSE body."""
    ctype = (resp.headers.get("Content-Type") or "").lower()
    if "text/event-stream" not in ctype:
        raw = resp.read()
        return json.loads(raw) if raw.strip() else None
    data: list[str] = []
    for line in resp:
        text = line.decode("utf-8", "replace").rstrip("\r\n")
        if text.startswith("data:"):
            data.append(text[5:].lstrip())
            continue
        if text or not data:
            continue
        msg = json.loads("\n".join(data))
        data = []
        if isinstance(msg, dict) and msg.get("id") == want_id:
            return msg
    return None


def _post(url: str, headers: dict, payload: dict, deadline: Optional[float]):
    """POST one JSON-RPC message; returns (reply or None, response headers)."""
    req = urllib.request.Request(
        url, data=json.dumps(payload).encode("utf-8"), method="POST",
        headers={"Content-Type": "application/json", "Accept": _ACCEPT, **headers},
    )
    try:
        with urllib.request.urlopen(req, timeout=_remaining(deadline)) as resp:
            return _read_message(resp, payload.get("id")), resp.headers
    except urllib.error.HTTPError as e:
        raise McpHttpError(f"HTTP {e.code} from MCP server") from e
    except urllib.error.URLError as e:
        if isinstance(e.reason, TimeoutError):
            raise TimeoutError(str(e.reason)) from e
        raise


def _result(msg: Optional[dict]) -> dict:
    if not isinstance(msg, dict):
        raise McpHttpError("no reply to the request")
    if msg.get("error"):
        raise McpHttpError(str(msg["error"].get("message", "MCP error")))
    return msg.get("result") or {}


def _text(result: dict) -> str:
    return "\n".join(
        b.get("text", "") for b in (result.get("content") or [])
        if isinstance(b, dict) and b.get("type") == "text"
    )


def call_tools(
    url: str, calls: list[tuple[str, dict]], *,
    headers: Optional[dict] = None, timeout: Optional[float] = None,
) -> list[str]:
    """Run ``calls`` (name, arguments) in one MCP session, concurrently, and
    return each one's text content in order. Raises TimeoutError past ``timeout``."""
    deadline = None if not timeout else time.monotonic() + timeout
    base = dict(headers or {})
    init, resp_headers = _post(url, base, {
        "jsonrpc": "2.0", "id": 0, "method": "initialize",
        "params": {
            "protocolVersion": PROTOCOL_VERSION, "capabilities": {},
            "clientInfo": {"name": "mcm-engine-hook", "version": "1"},
        },
    }, deadline)
    version = _result(init).get("protocolVersion") or PROTOCOL_VERSION
    session = dict(base)
    session["MCP-Protocol-Version"] = version
    sid = resp_headers.get("Mcp-Session-Id")
    if sid:
        session["Mcp-Session-Id"] = sid
    try:
        _post(url, session, {"jsonrpc": "2.0", "method": "notifications/initialized"}, deadline)
        out: list = [None] * len(calls)

        def one(i: int) -> None:
            name, arguments = calls[i]
            try:
                msg, _ = _post(url, session, {
                    "jsonrpc": "2.0", "id": i + 1, "method": "tools/call",
                    "params": {"name": name, "arguments": arguments},
                }, deadline)
                out[i] = _text(_result(msg))
            except BaseException as e:  # noqa: BLE001
                out[i] = e

        threads = [threading.Thread(target=one, args=(i,), daemon=True) for i in range(1, len(calls))]
        for t in threads:
            t.start()
        if calls:
            one(0)
        for t in threads:
            t.join(_remaining(deadline))
            if t.is_alive():
                raise TimeoutError("mcp http call ran out of time")
        for r in out:
            if isinstance(r, BaseException):
                raise r
        return out
    finally:
        if sid:
            _close(url, session)


def _close(url: str, headers: dict) -> None:
    try:
        req = urllib.request.Request(url, method="DELETE", headers=headers)
        urllib.request.urlopen(req, timeout=0.5).close()
    except Exception:
        pass


def sdk_call_tools(
    url: str, calls: list[tuple[str, dict]], *,
    headers: Optional[dict] = None, timeout: Optional[float] = None,
) -> list[str]:
    """``call_tools`` through the MCP SDK client."""
    import asyncio

    from mcp import ClientSession
    from mcp.client.streamable_http import streamablehttp_client

    async def _run() -> list[str]:
        async with streamablehttp_client(url, headers=headers or None) as (r, w, _):
            async with ClientSession(r, w) as session:
                await session.initialize()
                results = await asyncio.gather(*[session.call_tool(n, a) for n, a in calls])
                return ["\n".join(b.text for b in (res.content or [])
                                  if getattr(b, "type", None) == "text")
                        for res in results]

    coro = _run()
    if timeout:
        coro = asyncio.wait_for(coro, timeout)
    return asyncio.run(coro)


def call_tools_any(
    url: str, calls: list[tuple[str, dict]], *,
    headers: Optional[dict] = None, timeout: Optional[float] = None,
) -> list[str]:
    """The plain client; the SDK client when the server's reply is not understood.
    A timeout or a network failure is raised as is."""
    deadline = None if not timeout else time.monotonic() + timeout
    try:
        return call_tools(url, calls, headers=headers, timeout=timeout)
    except (McpHttpError, ValueError):
        return sdk_call_tools(url, calls, headers=headers, timeout=_remaining(deadline))
