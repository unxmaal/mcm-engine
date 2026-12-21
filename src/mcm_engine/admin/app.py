"""Admin plane HTTP app (issue #64, Phase 3) — standard library only.

A thin ``BaseHTTPRequestHandler`` over the pure logic in ``service.py``. No web
framework dependency: the admin container stays small and the only imports are
stdlib + the shared ``mcm_engine`` storage library.

Routes:
  GET  /healthz, /readyz                  -> {"status": "ok"} liveness (DB-free)
  GET  /                                  -> the grid UI (static HTML)
  GET  /api/rules?include_archived&min_importance&limit -> rules_payload JSON
  POST /api/rules/<id>/metadata  (JSON)   -> apply_metadata
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from .. import identity
from . import service

_STATIC = Path(__file__).parent / "static"
_METADATA_RE = re.compile(r"/api/rules/([0-9]{1,18})/metadata")


def _load_static(name: str) -> str:
    return (_STATIC / name).read_text(encoding="utf-8")


def _load_index() -> str:
    return _load_static("index.html")


_truthy = service.truthy


def make_handler(storage, *, index_html: str | None = None, graph_html: str | None = None, local: bool = False,
                 allowed_hosts=(), actor: str | None = None,
                 read_timeout: float = service.READ_TIMEOUT):
    """Build a request handler class bound to ``storage``. The static pages are
    read once at construction (override in tests). A Host that is not one of
    ``allowed_hosts`` (on this machine: the local names; an entry names a port only if it says so) is refused
    with 421 (#482). Every write is attributed to ``actor``, never to the body."""
    names = tuple(service.LOCAL_NAMES if local else allowed_hosts)
    writer = actor or os.environ.get("MCM_ACTOR", "").strip() or "admin-ui"
    html = index_html if index_html is not None else _load_index()
    graph = graph_html if graph_html is not None else _load_static("graph.html")

    class Handler(BaseHTTPRequestHandler):
        # Quiet by default — the container's stdout is for real events.
        def log_message(self, *args) -> None:  # noqa: D401
            pass

        def _send(self, status: int, body: bytes, content_type: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Mcm-Listener", "admin")  # `mcm-engine status` tells this port from another program's
            for name, value in service.PAGE_HEADERS.items():
                self.send_header(name, value)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def _json(self, status: int, obj: dict) -> None:
            self._send(status, json.dumps(obj).encode("utf-8"), "application/json")

        timeout = read_timeout

        def _refused(self, write: bool = False) -> bool:
            headers = {k.lower(): v for k, v in self.headers.items()}
            why = service.host_refusal(headers, names)
            if why:
                self._json(421, {"error": why})
                return True
            why = service.write_refusal(headers) if write else ""
            if why:
                self._json(403, {"error": why})
                return True
            return False

        def _body(self) -> bytes | None:
            """The request body, or None after answering why it was refused; never longer than MAX_BODY or read_timeout."""
            self.close_connection = True
            raw = self.headers.get("Content-Length")
            if raw is None:
                self._json(411, {"error": "a change carries Content-Length"})
                return None
            try:
                length = service.parse_number("Content-Length", raw, high=service.MAX_BODY + 1)
            except service.BadParam as e:
                self._json(400, {"error": str(e)})
                return None
            if length > service.MAX_BODY:
                self._json(413, {"error": f"a change is at most {service.MAX_BODY} bytes"})
                return None
            end, body = time.monotonic() + read_timeout, b""
            try:
                while len(body) < length:
                    left = end - time.monotonic()
                    if left <= 0:
                        raise TimeoutError
                    self.connection.settimeout(left)
                    chunk = self.rfile.read1(length - len(body))
                    if not chunk:
                        raise TimeoutError
                    body += chunk
            except (TimeoutError, OSError):
                self.close_connection = True
                self._json(408, {"error": "the change did not arrive in time"})
                return None
            return body

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            if parsed.path in ("/healthz", "/readyz"):
                self._json(200, {"status": "ok"})
                return
            if self._refused():
                return
            if parsed.path in ("/", "/index.html"):
                self._send(200, html.encode("utf-8"), "text/html; charset=utf-8")
                return
            if parsed.path in ("/graph", "/graph.html"):
                self._send(200, graph.encode("utf-8"), "text/html; charset=utf-8")
                return
            if parsed.path == "/api/graph":
                q = parse_qs(parsed.query)
                include_archived = _truthy(q.get("include_archived", ["0"])[0])
                try:
                    payload = service.graph_payload(
                        storage, include_archived=include_archived)
                except Exception as e:
                    self._json(500, {"error": str(e)})
                    return
                self._json(200, payload)
                return
            if parsed.path == "/api/rules":
                q = parse_qs(parsed.query)
                include_archived = _truthy(q.get("include_archived", ["0"])[0])
                try:
                    min_importance = service.parse_number("min_importance", q.get("min_importance", [""])[0], default=0)
                    limit = service.parse_number("limit", q.get("limit", [""])[0])
                except service.BadParam as e:
                    self._json(400, {"error": str(e)})
                    return
                try:
                    payload = service.rules_payload(
                        storage,
                        include_archived=include_archived,
                        min_importance=min_importance,
                        limit=limit,
                    )
                except Exception as e:  # storage failure -> 500, don't crash the loop
                    self._json(500, {"error": str(e)})
                    return
                self._json(200, payload)
                return
            self._json(404, {"error": "not found"})

        def do_POST(self) -> None:
            parsed = urlparse(self.path)
            m = _METADATA_RE.fullmatch(parsed.path)
            if not m:
                self._json(404, {"error": "not found"})
                return
            if self._refused(write=True):
                return
            rule_id = int(m.group(1))
            raw = self._body()
            if raw is None:
                return
            try:
                body = json.loads(raw or b"{}")
            except json.JSONDecodeError:
                body = None
            if not isinstance(body, dict):
                self._json(400, {"error": "invalid JSON body"})
                return

            status, resp = service.apply_metadata(
                storage,
                rule_id,
                importance=service.importance_of(body),
                scope=body.get("scope"),
                kind=body.get("kind"),
                category=body.get("category"),
                actor=writer,
            )
            self._json(status, resp)

    return Handler


def make_server(storage, *, host: str = "127.0.0.1", port: int = 8090, local: bool | None = None,
                allowed_hosts=None, actor: str | None = None,
                read_timeout: float = service.READ_TIMEOUT) -> ThreadingHTTPServer:
    local = host in service.LOCAL_NAMES if local is None else local
    names = identity.configured_hosts(allowed_hosts or ())
    if not local and not service.allowed_names(names):
        raise ValueError(
            f"the admin UI is served beyond this machine (--host {host}) and no host name is given for it: set "
            "MCM_ALLOWED_HOSTS (comma separated names) or MCM_PUBLIC_URL to the name people open it by")
    return ThreadingHTTPServer((host, port), make_handler(
        storage, local=local, allowed_hosts=names, actor=actor, read_timeout=read_timeout))


def wait_readable(storage, say, *, every: float | None = None) -> None:
    """Return once the store can be read. A database that does not answer, or tables the server has not made yet,
    are waited for as the server waits (#459); any other failure refuses the start (``WrongStoreError``)."""
    import time

    from .. import dbwait
    from ..authority import WrongStoreError

    try:
        from psycopg.errors import UndefinedTable
        absent: tuple[type, ...] = (UndefinedTable,)
    except ImportError:
        absent = ()
    start = dbwait.Start(storage, say, every=dbwait.RETRY_S if every is None else every,
                         probe=lambda: storage.list_rules(limit=1), also=absent)
    start.begin()
    while start.state == dbwait.WAITING:
        time.sleep(0.01)
    if start.state != dbwait.READY:
        raise WrongStoreError(
            f"cannot read the store {getattr(storage, 'identity', '')}: {start.why()}; "
            f"`mcm-engine status` opens it and brings its tables up to date")


def serve(config=None, *, host: str = "0.0.0.0", port: int = 8090, project_root=None) -> None:
    """Serve the admin UI over the configured store, or refuse to start (``WrongStoreError``)."""
    from ..config import load_config
    from ..wiring import open_store

    from .. import oldpath

    refusal = oldpath.admin_refusal(host)
    if refusal:
        raise oldpath.Refused(refusal)
    if config is None:
        config = load_config(project_root=project_root)
    ctx = open_store(config, project_root, must_exist=True)
    wait_readable(ctx.storage, lambda line: print(f"mcm-engine admin: {line}", file=sys.stderr, flush=True))
    httpd = make_server(ctx.storage, host=host, port=port)
    identity = getattr(ctx.storage, "identity", "")
    print(f"mcm-engine admin UI on http://{host}:{port}  (store: {identity})", flush=True)
    if oldpath.admin_warning(host):
        print(f"WARNING: {oldpath.admin_warning(host)}", file=sys.stderr, flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
