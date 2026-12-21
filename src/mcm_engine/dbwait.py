"""The store's start, tried again while the database does not answer (#459)."""
from __future__ import annotations

import threading
import time
from typing import Any, Callable

from .entries import EntriesBackfillError

# Seconds between tries while the database does not answer.
RETRY_S = 2.0
# How long the pool keeps doubling its wait after a failed connection before it starts over.
RECONNECT_S = 10.0
# The longest a look at whether the database can be reached may take.
PING_S = 3.0
# Once the database answers, the server is ready within this many seconds.
RECOVERS_WITHIN_S = 20.0
# The wait is logged again no more often than this.
SAY_EVERY_S = 30.0

READY, WAITING, REFUSED, FAILED = "ready", "waiting", "refused", "failed"


def away(error: BaseException) -> bool:
    """Whether this failure means the database did not answer, as against an answer that was a no."""
    if isinstance(error, (ConnectionError, TimeoutError)):
        return True
    try:
        import psycopg
        import psycopg_pool
    except ImportError:
        return False
    return isinstance(error, (psycopg.OperationalError, psycopg_pool.PoolTimeout, psycopg_pool.PoolClosed))


class Start:
    """Runs storage.ensure_schema once, and again from a thread of its own until the database answers; after
    lost() it asks a probe the same way. A wait ends ready, refused or failed, or when stop() is called."""

    def __init__(self, storage: Any, say: Callable[[str], None], *, every: float = RETRY_S):
        self._storage, self._say, self._every = storage, say, every
        self.state, self._reason, self._since = READY, "", 0.0
        self._stop, self._thread, self._lock = threading.Event(), None, threading.Lock()
        self._probe: Callable[[], Any] = getattr(storage, "ensure_schema", None) or (lambda: None)

    def begin(self) -> None:
        if not callable(getattr(self._storage, "ensure_schema", None)):
            return
        self._since = time.monotonic()
        if self._try(first=True) == WAITING:
            self._watch()

    def _watch(self) -> None:
        self._thread = threading.Thread(target=self._wait, name="mcm-db-wait", daemon=True)
        self._thread.start()

    def lost(self, error: BaseException, probe: Callable[[], Any]) -> bool:
        """A started store whose database stopped answering: wait for it again, asking with ``probe``.
        False when the error is not the database being away, or the store never started."""
        if not away(error):
            return False
        with self._lock:
            if self.state != READY:
                return self.state == WAITING
            self.state, self._reason, self._since, self._probe = WAITING, type(error).__name__, time.monotonic(), probe
            self._watch()
        return True

    def _where(self) -> str:
        try:
            return str(self._storage.identity)
        except Exception:
            return "the configured store"

    def _try(self, *, first: bool = False) -> str:
        try:
            self._probe()
        except EntriesBackfillError as e:
            if first:
                raise  # #236: never serve on entries that do not reproduce the legacy rows
            self.state, self._reason = REFUSED, f"the store refused to start: {e}"
            self._say(self._reason)
        except Exception as e:
            if away(e):
                self.state, self._reason = WAITING, type(e).__name__
            else:
                self.state, self._reason = FAILED, f"ensure_schema failed: {type(e).__name__}: {e}"
                self._say(self._reason)
        else:
            was, self.state, self._reason = self.state, READY, ""
            if was == WAITING:
                self._say(f"the database answered after {time.monotonic() - self._since:.0f} s; the store has started")
        return self.state

    def _wait(self) -> None:
        said = 0.0
        while self.state == WAITING and not self._stop.is_set():
            now = time.monotonic()
            if not said or now - said >= SAY_EVERY_S:
                said = now
                self._say(f"{self.why()}; trying again every {self._every:g} s")
            if self._stop.wait(self._every):
                return
            if self._reachable():
                self._try()

    def _reachable(self) -> bool:
        """Asked before the pool is: a try through the pool waits its whole limit for a connection."""
        ping = getattr(self._storage, "ping", None)
        if not callable(ping):
            return True
        try:
            ping()
        except Exception as e:
            self._reason = type(e).__name__
            return False
        return True

    def why(self) -> str:
        """Why the store has not started, in a line; empty when it has."""
        if self.state == WAITING:
            return (f"waiting for the database at {self._where()}: {self._reason} "
                    f"({time.monotonic() - self._since:.0f} s so far)")
        return self._reason

    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def stop(self) -> None:
        self._stop.set()
