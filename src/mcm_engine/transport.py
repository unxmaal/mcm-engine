"""HTTP/SSE transport for mcm-engine (MCM2-20).

The default ``mcm-engine run`` uses stdio for Claude Code's
spawn-engine flow. The daemon deployment serves over HTTP/SSE, which
lets a single long-lived engine answer many short-lived agents.

This module wires FastMCP's SSE app behind a Starlette router that
adds operational endpoints:
  - GET /healthz — liveness probe; never depends on adapter health
  - GET /readyz  — readiness probe; pings every wired adapter

Token-auth additive surface:
  - POST /v1/claims — REST shim the sieve POSTs to after the regex
    pass clears. Wraps storage.insert_knowledge with the Claim-shaped
    fields (subject_keys, governance_tags, scope, status, provenance).
  - Bearer-token middleware applied to every route except /healthz
    and /readyz when MCM_AUTH_REQUIRED=true.
"""
from __future__ import annotations

import json
import time
from typing import Any

from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Mount, Route

from . import api as _api
from . import clients as _clients
from . import identity as _identity
from . import oldpath as _oldpath
from . import tokens as _tokens
from .backends import Capability as _Capability
from .principal import reset_principal as _reset_principal
from .principal import set_principal as _set_principal
from .tunables import env_float as _env_float

STOP_GRACE = 8.0
CLOSE_WAIT = 0.5


def stop_grace() -> float:
    """Seconds a stop may take in all (#446); with two listeners each gets half, since one ends after the other."""
    return max(0.2, _env_float("MCM_STOP_GRACE", STOP_GRACE))


def _liveness(_request: Request) -> JSONResponse:
    return JSONResponse({"status": "ok"})


def _make_readyz(server: Any):
    """Build the /readyz handler against a wired MCMServer.

    Liveness is cheap; readiness probes every adapter so an operator
    can tell whether storage / counters / search are responsive without
    SSH-ing into the box.
    """
    def readyz(_request: Request) -> JSONResponse:
        checks: dict[str, str] = {}
        overall_ok = True
        start = getattr(server, "db_start", None)
        if start is not None and start.state == "waiting":
            # Said at once: each check below would wait its turn for a connection that is not there.
            return JSONResponse({"status": "degraded", "checks": {"storage": start.why()}}, status_code=503)

        # Storage — a count is the cheapest read every backend
        # supports.
        try:
            server.ctx.storage.count_relations()
            checks["storage"] = "ok"
        except Exception as e:
            if start is not None and start.lost(e, server.ctx.storage.count_relations):
                return JSONResponse({"status": "degraded", "checks": {"storage": start.why()}}, status_code=503)
            checks["storage"] = f"error: {type(e).__name__}"
            overall_ok = False

        # Counters — ``flush`` returns None; any exception means the
        # counter store is unreachable.
        try:
            server.ctx.counters.flush()
            checks["counters"] = "ok"
        except Exception as e:
            checks["counters"] = f"error: {type(e).__name__}"
            overall_ok = False

        # Search — an empty-query search either returns [] or raises;
        # we accept either as "responsive."
        try:
            server.ctx.search.search_entries("", limit=1)
            checks["search"] = "ok"
        except Exception as e:
            checks["search"] = f"error: {type(e).__name__}"
            overall_ok = False

        if not overall_ok and start is not None and start.why():
            checks["start"] = start.why()
        status = 200 if overall_ok else 503
        return JSONResponse(
            {"status": "ok" if overall_ok else "degraded", "checks": checks},
            status_code=status,
        )

    return readyz


# ---------------------------------------------------------------------------
# Token-auth additive surface: bearer-token middleware + /v1/claims shim.
# ---------------------------------------------------------------------------

# Paths the middleware lets through without auth. Health probes must
# stay reachable to Kubernetes liveness/readiness checks regardless
# of token configuration.
_UNAUTHENTICATED_PATHS: frozenset[str] = frozenset(_oldpath.QUIET)


NO_TOKENS = "this store keeps no bearer tokens: pair a client and use the encrypted port"


def keeps_tokens(storage: Any) -> bool:
    return _Capability.BEARER_TOKENS in getattr(storage, "capabilities", ())


class StartRefused(RuntimeError):
    """serve() was asked for a set-up in which no request could ever be allowed."""


class BearerTokenMiddleware(BaseHTTPMiddleware):
    """Validate Authorization: Bearer <token> against the tokens table.

    Engaged only when MCM_AUTH_REQUIRED=true (see tokens.auth_required).
    Sets ``request.state.principal`` on success so downstream routes
    (e.g. /v1/claims, future kb_recall) can attribute writes.
    """

    def __init__(self, app, *, server: Any):
        super().__init__(app)
        self._server = server

    async def dispatch(self, request: Request, call_next):
        if not _tokens.auth_required():
            return await call_next(request)
        if request.url.path in _UNAUTHENTICATED_PATHS:
            return await call_next(request)
        if (request.scope.get("state") or {}).get(_clients.CLIENT) is not None:
            return await call_next(request)  # the TLS listener's gate already knows this client (#438)

        header = request.headers.get("authorization", "")
        if not header.lower().startswith("bearer "):
            return JSONResponse(
                {"error": "bearer token required"}, status_code=401
            )
        plaintext = header.split(" ", 1)[1].strip()
        storage = self._server.ctx.storage
        if not keeps_tokens(storage):
            return JSONResponse({"error": NO_TOKENS}, status_code=401)
        try:
            principal = storage.token_principal(plaintext)
        except Exception as e:
            return JSONResponse(
                {"error": f"the token store could not be read: {type(e).__name__}"},
                status_code=503,
            )
        if principal is None:
            return JSONResponse(
                {"error": "invalid or revoked token"}, status_code=401
            )
        request.state.principal = principal
        # Bind for rule-provenance actor resolution (issue #10) so tool
        # handlers can attribute writes without the request object.
        token = _set_principal(principal)
        try:
            return await call_next(request)
        finally:
            _reset_principal(token)


def _make_claims_endpoint(server: Any):
    """POST /v1/claims — sieve forwards accepted pushes here.

    Body schema (additive on top of mcm-engine's KnowledgeRow):
        {
          "claim":            "...",            # required
          "subject_keys":     ["..."],          # optional
          "governance_tags":  ["..."],          # optional
          "scope":            "...",            # optional
          "status":           "active",         # optional
          "provenance":       [{...}, ...],     # optional
          "topic":            "...",            # optional, defaults to "" (auto-derived)
          "kind":             "finding",        # optional, defaults to "finding"
          "project":          "...",            # optional
          "tags":             "csv,here",       # optional, mcm-engine native
        }

    Returns 201 with {"id": <new_id>} on accept, 400 on schema error,
    401 if bearer auth is on and missing/invalid.
    """
    async def claims(request: Request) -> JSONResponse:
        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"error": "invalid JSON"}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"error": "body must be a JSON object"}, status_code=400)

        claim = body.get("claim")
        if not isinstance(claim, str) or not claim.strip():
            return JSONResponse(
                {"error": "claim is required and must be a non-empty string"},
                status_code=400,
            )

        # Map Claim fields onto mcm-engine's existing knowledge row.
        # The sieve has already accepted; this layer's job is the
        # native insert plus the additive Claim columns.
        topic = body.get("topic") or claim[:80]
        kind = body.get("kind") or "finding"
        summary = claim
        detail = body.get("detail") or None
        tags = body.get("tags") or None
        project = body.get("project") or None

        subject_keys = body.get("subject_keys") or []
        governance_tags = body.get("governance_tags") or []
        scope = body.get("scope") or None
        status = body.get("status") or "active"
        provenance = body.get("provenance") or []

        if not isinstance(subject_keys, list) or not all(isinstance(x, str) for x in subject_keys):
            return JSONResponse({"error": "subject_keys must be a list of strings"}, status_code=400)
        if not isinstance(governance_tags, list) or not all(isinstance(x, str) for x in governance_tags):
            return JSONResponse({"error": "governance_tags must be a list of strings"}, status_code=400)
        if not isinstance(provenance, list):
            return JSONResponse({"error": "provenance must be a list"}, status_code=400)

        storage = server.ctx.storage
        principal = getattr(request.state, "principal", None) or "anonymous"

        try:
            # One storage call on every backend (#251): the row and its entries
            # mirror commit together, or neither does.
            from .backends import KnowledgeRow
            new_id = storage.insert_knowledge(KnowledgeRow(
                id=0, topic=topic, summary=summary, kind=kind, detail=detail,
                tags=tags, project=project, status=status,
                subject_keys=subject_keys, governance_tags=governance_tags,
                scope=scope, provenance=provenance,
            ))
        except Exception as e:
            return JSONResponse(
                {"error": f"insert failed: {type(e).__name__}: {e}"},
                status_code=500,
            )

        return JSONResponse(
            {"id": new_id, "principal": principal},
            status_code=201,
        )

    return claims


def build_asgi_app(server: Any, *, transport: str = "sse") -> Starlette:
    """Build the public ASGI app: FastMCP transport + /healthz + /readyz.

    ``transport`` selects the FastMCP transport sub-app. Valid values:
      - "sse"             — Server-Sent Events under /sse
      - "streamable-http" — newer MCP HTTP transport under /mcp

    Either way the SSE/HTTP app is mounted at the root and our
    operational routes live alongside it.
    """
    if transport == "sse":
        mcp_app = server.mcp.sse_app()
    elif transport == "streamable-http":
        mcp_app = server.mcp.streamable_http_app()
    else:
        raise ValueError(
            f"unknown transport {transport!r}; expected 'sse' or 'streamable-http'"
        )

    routes = [
        Route("/healthz", _liveness),
        Route("/readyz", _make_readyz(server)),
        Route("/v1/claims", _make_claims_endpoint(server), methods=["POST"]),
        *_api.routes(server),
        Mount("/", app=mcp_app),
    ]

    middleware = [
        Middleware(BearerTokenMiddleware, server=server),
    ]

    inner_lifespan = getattr(mcp_app, "lifespan", None) or getattr(
        getattr(mcp_app, "router", None), "lifespan_context", None
    )

    return Starlette(routes=routes, middleware=middleware, lifespan=inner_lifespan)


_LOCALHOST_HOST_PATTERNS = ["127.0.0.1:*", "localhost:*", "[::1]:*"]
_LOCALHOST_ORIGIN_PATTERNS = [
    "http://127.0.0.1:*",
    "http://localhost:*",
    "http://[::1]:*",
]
_WILDCARD_BINDS = frozenset({"0.0.0.0", "::", ""})


def _host_pattern(value: str) -> str | None:
    """Normalize an allowed-host entry to a form the MCP transport-security
    matcher understands. A bare host becomes ``host:*`` (port wildcard); an
    entry that already carries an explicit port or ``:*`` is left alone."""
    h = value.strip()
    if not h:
        return None
    # Bracketed IPv6, e.g. "[::1]" or "[::1]:8080".
    if h.startswith("["):
        return h if "]:" in h else f"{h}:*"
    if ":" in h:
        tail = h.rsplit(":", 1)[1]
        if tail == "*" or tail.isdigit():
            return h
    return f"{h}:*"


def _local_ipv4s() -> list[str]:
    """Best-effort enumeration of this host's LAN IPv4 addresses. Used when
    binding to a wildcard address so the reachable interface IPs are allowed
    without the operator having to name them (survives DHCP churn)."""
    import socket

    ips: set[str] = set()
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ips.add(info[4][0])
    except Exception:
        pass
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("192.0.2.1", 9))  # TEST-NET-1: no packets sent, just routes
            ips.add(s.getsockname()[0])
        finally:
            s.close()
    except Exception:
        pass
    return sorted(i for i in ips if not i.startswith("127."))


def _configure_transport_security(
    server: Any,
    *,
    host: str,
    allowed_hosts: list[str] | None = None,
    enable: bool = True,
) -> None:
    """Align FastMCP's DNS-rebinding allow-list with the address uvicorn
    actually binds to.

    FastMCP auto-enables DNS-rebinding protection with a localhost-only
    allow-list whenever its internal ``host`` is localhost — which it always
    is here, because ``MCMServer`` builds ``FastMCP`` without a host while
    uvicorn binds wherever ``serve`` is told. The result is that every LAN
    request (Host: <lan-ip>:<port>) is rejected with ``421 Invalid Host
    header``. This re-derives the allow-list from the real bind host.
    """
    from mcp.server.transport_security import TransportSecuritySettings

    mcp = getattr(server, "mcp", None)
    settings = getattr(mcp, "settings", None)
    if settings is None:
        return

    if not enable:
        settings.transport_security = TransportSecuritySettings(
            enable_dns_rebinding_protection=False
        )
        return

    hosts = list(_LOCALHOST_HOST_PATTERNS)
    origins = list(_LOCALHOST_ORIGIN_PATTERNS)

    extra: list[str] = list(allowed_hosts or [])
    if host in _WILDCARD_BINDS:
        # Bound to every interface: allow this machine's LAN IPs so it is
        # reachable by address, not just by loopback.
        extra.extend(_local_ipv4s())
    elif host not in _identity.LOCAL_NAMES:
        # Bound to one concrete non-loopback address: allow exactly that.
        extra.append(host)

    for entry in extra:
        pat = _host_pattern(entry)
        if not pat:
            continue
        if pat not in hosts:
            hosts.append(pat)
            origins.append(f"http://{pat}")
        # Also register the BARE host (no port) for exact match. The MCP
        # matcher (`TransportSecurityMiddleware._validate_host`) accepts a
        # Host only by exact string match OR `base:<port>`; a `host:*`
        # pattern never matches a *port-less* Host header. Behind a reverse
        # proxy / ingress on 443 or 80 the forwarded Host carries no port
        # (e.g. `Host: svc.internal`), so the `host:*` pattern alone 421s
        # every such request. Adding the bare host makes the exact-match
        # branch succeed. (issue #92)
        if pat.endswith(":*"):
            bare = pat[:-2]
            if bare and bare not in hosts:
                hosts.append(bare)
                origins.append(f"https://{bare}")
                origins.append(f"http://{bare}")

    settings.transport_security = TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=hosts,
        allowed_origins=origins,
    )


def plain_warning(host: str) -> str:
    """What to say at start when plain HTTP is offered beyond this machine (#433)."""
    if host in _identity.LOCAL_NAMES:
        return ""
    return (f"plain HTTP is listening on {host}, beyond this machine: what clients send there is not encrypted. "
            f"It stays for now so that existing clients keep working, and from {_identity.PLAIN_OFF_RELEASE} "
            "plain HTTP is served on loopback only. `mcm-engine status` says which clients still use it "
            "and what to do next.")


_PEER_PROTOCOL: Any = None


def peer_protocol() -> Any:
    """uvicorn's HTTP/1.1 protocol, plus one step: the certificate the client presented goes into the
    connection's app_state, which uvicorn copies into every request's scope["state"] (#438)."""
    global _PEER_PROTOCOL
    if _PEER_PROTOCOL is None:
        from uvicorn.protocols.http.h11_impl import H11Protocol

        class PeerProtocol(H11Protocol):
            def connection_made(self, transport: Any) -> None:
                super().connection_made(transport)
                tls = transport.get_extra_info("ssl_object")
                der = tls.getpeercert(binary_form=True) if tls is not None else None
                self.app_state = {**self.app_state, _clients.PEER: der}

            # At a stop, a closed TLS connection is dropped after CLOSE_WAIT if the client has not answered (#446).
            def shutdown(self) -> None:
                self._stopping = True
                super().shutdown()
                self._drop_if_closing()

            def on_response_complete(self) -> None:
                super().on_response_complete()
                if getattr(self, "_stopping", False):
                    self._drop_if_closing()

            def _drop_if_closing(self) -> None:
                if self.transport is not None and self.transport.is_closing():
                    self.loop.call_later(CLOSE_WAIT, self.transport.abort)

        _PEER_PROTOCOL = PeerProtocol
    return _PEER_PROTOCOL


def tls_config(app: Any, *, host: str, port: int, ident: Any, signer: Any = None,
               grace: float | None = None) -> Any:
    """The TLS listener's settings: the server's own key and certificate, TLS 1.3 only (#433). With a signer,
    a client may present a certificate that signer issued; who it is is the gate's question (#438)."""
    import ssl

    import uvicorn

    mutual: dict = {}
    if signer is not None:
        mutual = dict(ssl_ca_certs=str(signer.cert), ssl_cert_reqs=ssl.CERT_OPTIONAL, http=peer_protocol(),
                      proxy_headers=False, ws="none")
    # A TLS connection is not closed until the client answers the close; one that never does waits out this.
    config = uvicorn.Config(app, host=host, port=port, log_level="info", lifespan="off",
                            timeout_graceful_shutdown=stop_grace() / 2 if grace is None else grace,
                            ssl_keyfile=str(ident.key), ssl_certfile=str(ident.cert), **mutual)
    config.load()
    config.ssl.minimum_version = ssl.TLSVersion.TLSv1_3
    return config


async def _renewing(ident: Any, context: Any, log: Any) -> None:
    import asyncio

    while True:
        await asyncio.sleep(_identity.RENEW_CHECK)
        try:
            if _identity.renew(ident, context):
                log.info("the TLS certificate was remade from the same key; the key pin is unchanged")
        except (_identity.IdentityError, OSError) as e:
            log.error("the TLS certificate could not be renewed: %s", e)


def quiet_server(config: Any) -> Any:
    """A uvicorn server that takes no signal handler: for a second listener, or a server inside a longer process."""
    import contextlib

    import uvicorn

    class Quiet(uvicorn.Server):
        @contextlib.contextmanager
        def capture_signals(self):
            yield

    return Quiet(config)


async def _serve_both(plain: Any, tls: Any, ident: Any, log: Any) -> None:
    """Plain HTTP owns the app's lifespan; the TLS listener starts after it and stops before it."""
    import asyncio

    first = asyncio.create_task(plain.serve())
    while not plain.started and not first.done():
        await asyncio.sleep(0.02)
    if first.done():
        return first.result()
    second = asyncio.create_task(tls.serve())
    renewal = asyncio.create_task(_renewing(ident, tls.config.ssl, log))
    try:
        await asyncio.wait({first, second}, return_when=asyncio.FIRST_COMPLETED)
    finally:
        renewal.cancel()
        tls.should_exit = True
        await asyncio.gather(second, return_exceptions=True)
        plain.should_exit = True
        await asyncio.gather(first, return_exceptions=True)
    for task in (second, first):
        if not task.cancelled() and task.exception() is not None:
            raise task.exception()


def serve(
    server: Any,
    *,
    host: str = "127.0.0.1",
    port: int = 8080,
    transport: str = "sse",
    allowed_hosts: list[str] | None = None,
    dns_rebinding_protection: bool = True,
    tls_port: int = 0,
    identity_dir: Any = None,
    plain_host: str = "",
) -> None:
    """Run the engine over HTTP, and over TLS on tls_port when one is given. Blocks until told to stop.
    plain_host is where plain HTTP binds when that is not host (#455)."""
    import asyncio
    import logging
    import signal

    import uvicorn

    plain_host = plain_host or host
    refusal = _oldpath.plain_refusal(plain_host)
    if refusal:
        raise _oldpath.Refused(refusal)
    _configure_transport_security(
        server,
        host=host,
        allowed_hosts=allowed_hosts,
        enable=dns_rebinding_protection,
    )
    app = build_asgi_app(server, transport=transport)
    log = logging.getLogger("uvicorn.error")
    if getattr(server, "db_start", None) is not None:
        server.db_said.append(log.warning)
        if server.db_start.why():
            log.warning(server.db_start.why())
    storage = getattr(getattr(server, "ctx", None), "storage", None)
    counts = _Capability.LINK_USE in getattr(storage, "capabilities", ())
    tally = _oldpath.Tally(storage) if counts else None
    plain_app = app
    if counts:
        from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

        try:
            storage.begin_link_use(int(time.time()))
        except Exception as e:
            log.warning("could not note when counting of requests per path began: %s", type(e).__name__)
        # Counted sees the connection's own address; the app still sees what a local proxy forwards, as before.
        plain_app = _oldpath.Counted(ProxyHeadersMiddleware(app, trusted_hosts="127.0.0.1"), tally)
    plain_config = uvicorn.Config(plain_app, host=plain_host, port=port, log_level="info", proxy_headers=not counts)
    warning = plain_warning(plain_host)
    if warning:
        log.warning(warning)
    if tls_port and _Capability.CLIENT_REGISTRY not in getattr(server.ctx.storage, "capabilities", ()):
        log.error("this store keeps no client registry, so no client could be paired: the encrypted port is not opened")
        tls_port = 0
    if _tokens.auth_required() and not tls_port and not keeps_tokens(server.ctx.storage):
        raise StartRefused(
            "MCM_AUTH_REQUIRED is set, but this store keeps no bearer tokens and no encrypted port is open, "
            "so no request could be allowed. Give --tls-port and pair a client, use the postgres store "
            "(mcm-engine mint-token), or unset MCM_AUTH_REQUIRED.")
    if not tls_port:
        plain_config.timeout_graceful_shutdown = stop_grace()
        try:
            uvicorn.Server(plain_config).run()
        finally:
            if tally:
                tally.flush()
        return
    plain_config.timeout_graceful_shutdown = stop_grace() / 2

    home = _identity.directory() if identity_dir is None else identity_dir
    names = [host, *(allowed_hosts or []), *(_local_ipv4s() if host in _WILDCARD_BINDS else [])]
    ident = _identity.ensure(home, names=names)
    lost = _identity.survives(home)
    if lost:
        log.warning(lost)

    signer = _identity.ensure_signer(home)
    paired_app = _oldpath.Counted(app, tally, _oldpath.PAIRED) if counts else app
    gated = _clients.Gate(paired_app, server.ctx.storage, home)
    plain, tls = quiet_server(plain_config), quiet_server(tls_config(gated, host=host, port=tls_port, ident=ident, signer=signer))

    def stop(sig: int, frame: Any) -> None:
        if tls.should_exit and sig == signal.SIGINT:
            plain.force_exit = tls.force_exit = True
        tls.should_exit = True

    for sig in (signal.SIGINT, signal.SIGTERM, getattr(signal, "SIGBREAK", None)):
        if sig is not None:
            signal.signal(sig, stop)
    log.info("TLS on https://%s:%s, key pin %s", host, tls_port, ident.pin)
    try:
        asyncio.run(_serve_both(plain, tls, ident, log))
    finally:
        if tally:
            tally.flush()
