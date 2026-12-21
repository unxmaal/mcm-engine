"""The move off plain HTTP beyond this machine (#455): which path each request came in on, and the one
setting that turns the old path off."""
from __future__ import annotations

import ipaddress
import logging
import os
import threading
import time
from typing import Any, Mapping, Optional

from . import identity
from .backends import LINK_PATHS

PAIRED, OLD, LOCAL = LINK_PATHS
SWITCH = "MCM_PAIRED_ONLY"
PAIRED_ONLY_DEFAULT = False
FLUSH_EVERY = 2.0
# Health checks: not counted here, and let through without a token by the transport.
QUIET = ("/healthz", "/readyz")
_YES, _NO = ("1", "true", "on", "yes"), ("0", "false", "off", "no")
_log = logging.getLogger("mcm_engine.oldpath")


class Refused(Exception):
    """Plain HTTP was asked for where this setting does not allow it; the message names the fix."""


def paired_only(env: Optional[Mapping[str, str]] = None) -> bool:
    """Whether plain HTTP beyond this machine is refused: MCM_PAIRED_ONLY, else this release's default."""
    raw = (os.environ if env is None else env).get(SWITCH, "").strip().lower()
    if not raw:
        return PAIRED_ONLY_DEFAULT
    if raw in _YES or raw in _NO:
        return raw in _YES
    raise ValueError(f"{SWITCH} must be 1 or 0, not {raw!r}")


def plain_refusal(host: str, on: Optional[bool] = None) -> str:
    """Why plain HTTP is not started on this host, with what to do; empty when it may start."""
    on = paired_only() if on is None else on
    if not on or host in identity.LOCAL_NAMES:
        return ""
    return (f"plain HTTP is not served beyond this machine ({SWITCH} is on, the default from "
            f"{identity.PLAIN_OFF_RELEASE}), and --host {host} would open it there. Start with --plain-host 127.0.0.1 "
            "(or MCM_PLAIN_HOST=127.0.0.1): plain HTTP then stays on this machine for health checks, and the "
            f"encrypted port still listens on {host} for paired clients. `mcm-engine status` says whether any client "
            "still uses the old address; pair each one with `mcm-engine pair` here and `mcm-hook pair` there.")


def admin_refusal(host: str, on: Optional[bool] = None) -> str:
    """Why the admin UI is not started on this host, with what to do; empty when it may start."""
    on = paired_only() if on is None else on
    if not on or host in identity.LOCAL_NAMES:
        return ""
    return (f"the admin UI is plain HTTP with no login, and it is not served beyond this machine ({SWITCH} is on, "
            f"the default from {identity.PLAIN_OFF_RELEASE}); --host {host} would open it there. The admin pages are "
            "served over the paired link in its place: `mcm-engine clients admin NAME` marks a paired client, and "
            "`mcm-hook admin` on that client opens them at an address of its own machine. Or start this one with "
            "--host 127.0.0.1 (or MCM_ADMIN_HOST=127.0.0.1) and reach it from another machine through a connection "
            "that is already encrypted: `ssh -L 8090:127.0.0.1:8090 SERVER`, or in Kubernetes "
            "`kubectl port-forward POD 8090`, then open http://127.0.0.1:8090.")


def admin_warning(host: str) -> str:
    """What to say at start when the admin UI is offered beyond this machine."""
    if host in identity.LOCAL_NAMES:
        return ""
    return (f"the admin UI is listening on {host}, beyond this machine, as plain HTTP with no login: anyone who can "
            f"reach the port can read and change the rules. From {identity.PLAIN_OFF_RELEASE} it is refused there. "
            "A web page open in a browser that can reach it can do the same by pointing a name at it. Use "
            "`mcm-hook admin` on a paired client (`mcm-engine clients admin NAME` first), or start it with "
            "--host 127.0.0.1 and reach it through `ssh -L` or `kubectl port-forward`.")


def _local(host: Any) -> bool:
    try:
        ip = ipaddress.ip_address(str(host))
    except ValueError:
        return False
    return (getattr(ip, "ipv4_mapped", None) or ip).is_loopback


def plain_path(scope: Mapping[str, Any]) -> str:
    """The path a request on the plain listener counts under; empty for a health check."""
    if scope.get("path") in QUIET:
        return ""
    client = scope.get("client")
    return LOCAL if client and _local(client[0]) else OLD


class Tally:
    """Counts held in memory and added to the store a moment later, so no request waits on a write."""

    def __init__(self, storage: Any):
        self._storage, self._lock, self._counts, self._due = storage, threading.Lock(), {}, False

    def add(self, path: str) -> None:
        with self._lock:
            self._counts[path] = self._counts.get(path, 0) + 1

    def pending(self) -> dict:
        with self._lock:
            return dict(self._counts)

    def flush(self, now: Optional[int] = None) -> None:
        with self._lock:
            counts, self._counts, self._due = self._counts, {}, False
        if not counts:
            return
        try:
            self._storage.add_link_use(counts, int(time.time()) if now is None else now)
        except Exception as e:
            _log.warning("requests per path were not recorded: %s", type(e).__name__)
            with self._lock:
                for path, n in counts.items():
                    self._counts[path] = self._counts.get(path, 0) + n

    def soon(self, loop: Any) -> None:
        with self._lock:
            if self._due:
                return
            self._due = True
        loop.call_later(FLUSH_EVERY, lambda: loop.run_in_executor(None, self.flush))


class Counted:
    """Around a listener's app: counts each request under its path, then serves it."""

    def __init__(self, app: Any, tally: Tally, path: str = ""):
        self.app, self.tally, self.path = app, tally, path

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        if scope.get("type") == "http":
            path = "" if scope.get("path") in QUIET else (self.path or plain_path(scope))
            if path:
                import asyncio

                self.tally.add(path)
                self.tally.soon(asyncio.get_running_loop())
        await self.app(scope, receive, send)
