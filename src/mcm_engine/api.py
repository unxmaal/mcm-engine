"""The native API (#424): every registered capability over HTTP JSON, from the one tool registration."""
from __future__ import annotations

import contextvars
import json
import re
import threading
from collections import OrderedDict
from typing import Any, Optional

from mcp.server.fastmcp.exceptions import ToolError
from mcp.server.transport_security import TransportSecurityMiddleware
from pydantic import ValidationError
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from .principal import get_transport_principal
from .tracker import NUDGE_DIVIDER, MandatoryStopError, strip_nudge
from .tunables import env_int

VERSION = "v1"
VERSIONS = (VERSION,)
PATH = "/api{rest:path}"
SESSION_HEADER = "mcm-session"
RESULT_HEADER = "mcm-result"
SESSION_ID = re.compile(r"[A-Za-z0-9._:-]{1,128}")
SESSIONS = env_int("MCM_API_SESSIONS", 1024)
BODY_MAX = env_int("MCM_API_BODY_MAX", 8 * 1024 * 1024)
REFUSALS = (PermissionError, MandatoryStopError)
HOST_ERRORS = {421: "bad_host", 403: "bad_origin"}

_session: contextvars.ContextVar[Optional["Session"]] = contextvars.ContextVar("mcm_api_session", default=None)


class Session:
    """One client session; per-session state hangs off it and goes when it does."""
    __slots__ = ("id", "__weakref__")

    def __init__(self, sid: str = ""):
        self.id = sid


class Sessions:
    """The sessions clients have named, newest kept; the oldest is dropped past SESSIONS."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._by_id: "OrderedDict[tuple, Session]" = OrderedDict()

    def get(self, sid: str, principal: str = "") -> Session:
        if not sid:
            return Session()
        key = (principal, sid)
        with self._lock:
            session = self._by_id.pop(key, None) or Session(sid)
            self._by_id[key] = session
            while len(self._by_id) > max(1, SESSIONS):
                self._by_id.popitem(last=False)
            return session


def current_session() -> Optional[Session]:
    """The API session of the call in flight, or None outside an API call."""
    return _session.get()


def capabilities(mcp) -> list[dict]:
    """Every registered tool, as the API names it: the same objects MCP lists."""
    return [{"name": t.name, "description": t.description or "", "arguments": t.parameters, "result": t.output_schema}
            for t in mcp._tool_manager.list_tools()]


def result_of(value: Any) -> dict:
    return shaped(value)[0]


def shaped(value: Any) -> tuple[dict, str]:
    """The one rule for a reply: a JSON object stays an object, anything else is text, with a nudge kept apart.
    The second value says which, since an object may itself hold a text member."""
    if isinstance(value, dict):
        return value, "object"
    text = "" if value is None else value if isinstance(value, str) else json.dumps(value)
    if text.lstrip().startswith("{"):
        try:
            parsed = json.loads(text)
        except ValueError:
            parsed = None
        if isinstance(parsed, dict):
            return parsed, "object"
    answer = strip_nudge(text)
    if answer == text:
        return {"text": text}, "text"
    return {"text": answer, "nudge": text[len(answer) + len(NUDGE_DIVIDER):]}, "text"


def _error(status: int, error: str, **more) -> JSONResponse:
    return JSONResponse({"error": error, **more}, status_code=status)


def _bad_arguments(tool, arguments: Any) -> Optional[list]:
    """What is wrong with the arguments, by the tool's own model; names and reasons, never the values sent."""
    if not isinstance(arguments, dict):
        return [{"argument": "", "problem": "the body must be a JSON object of arguments"}]
    unknown = sorted(set(arguments) - set(tool.parameters.get("properties", {})))
    if unknown:
        return [{"argument": name, "problem": "unknown argument"} for name in unknown]
    meta = tool.fn_metadata
    try:
        meta.arg_model.model_validate(meta.pre_parse_json(arguments))
    except ValidationError as e:
        return [{"argument": ".".join(str(p) for p in err["loc"]), "problem": err["msg"]}
                for err in e.errors(include_input=False, include_url=False, include_context=False)]
    return None


async def _body(request: Request) -> Optional[bytes]:
    """The request body, or None when it is over BODY_MAX."""
    chunks, size = [], 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > BODY_MAX:
            return None
        chunks.append(chunk)
    return b"".join(chunks)


async def _call(server, sessions: Sessions, request: Request, name: str) -> JSONResponse:
    mcp = server.mcp
    tool = mcp._tool_manager.get_tool(name)
    if tool is None:
        return _error(404, "unknown_capability")
    if not request.headers.get("content-type", "").lower().startswith("application/json"):
        return _error(415, "bad_content_type")
    sid = request.headers.get(SESSION_HEADER, "")
    if sid and not SESSION_ID.fullmatch(sid):
        return _error(400, "bad_session")
    if request.url.query:
        return _error(400, "bad_request", detail="arguments go in the JSON body")
    raw = await _body(request)
    if raw is None:
        return _error(413, "too_large", limit=BODY_MAX)
    try:
        arguments = json.loads(raw) if raw.strip() else {}
    except ValueError:
        return _error(400, "bad_json")
    wrong = _bad_arguments(tool, arguments)
    if wrong:
        return _error(422, "bad_arguments", detail=wrong)
    token = _session.set(sessions.get(sid, get_transport_principal() or ""))
    try:
        result = await tool.run(arguments, context=mcp.get_context())
    except ToolError as e:
        cause = e.__cause__ or e
        return _error(403 if isinstance(cause, REFUSALS) else 500,
                      "refused" if isinstance(cause, REFUSALS) else "failed", detail=str(cause))
    finally:
        _session.reset(token)
    try:
        body, shape = shaped(result)
        return JSONResponse(body, headers={RESULT_HEADER: shape})
    except (TypeError, ValueError):
        return _error(500, "failed", detail="the capability returned a value that is not JSON")


def routes(server) -> list[Route]:
    """The API's one route; it answers everything under /api so no reply is ever another handler's page."""
    sessions = Sessions()

    async def handle(request: Request) -> JSONResponse:
        try:
            return await answer(request)
        except Exception as e:
            return _error(500, "internal", detail=type(e).__name__)

    async def answer(request: Request) -> JSONResponse:
        rest = request.path_params["rest"]
        parts = [p for p in rest.split("/") if p]
        if rest and not rest.startswith("/"):
            return _error(404, "not_found")
        settings = getattr(server.mcp.settings, "transport_security", None)
        blocked = await TransportSecurityMiddleware(settings).validate_request(request, is_post=False)
        if blocked is not None:
            return _error(blocked.status_code, HOST_ERRORS.get(blocked.status_code, "refused"))
        if not parts:
            return JSONResponse({"versions": list(VERSIONS)})
        if parts[0] not in VERSIONS:
            return _error(404, "unknown_version", versions=list(VERSIONS))
        if parts[1:] == ["capabilities"]:
            if request.method != "GET":
                return _error(405, "method_not_allowed", allow=["GET"])
            return JSONResponse({"api": VERSION, "instructions": server.mcp.instructions or "",
                                 "server": {"name": server.mcp.name}, "capabilities": capabilities(server.mcp)})
        if len(parts) == 3 and parts[1] == "call":
            if request.method != "POST":
                return _error(405, "method_not_allowed", allow=["POST"])
            return await _call(server, sessions, request, parts[2])
        return _error(404, "not_found")

    return [Route(PATH, handle, methods=["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"])]
