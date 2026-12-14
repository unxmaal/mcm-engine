"""KB oracle for replay (#168): did the store hold something for an op's
topic when the op ran? Asked the way the live coverage gate asks, read-only."""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Callable, Iterable, Optional

from ..tools import search as search_mod
from .knob_sweep import _NoBump
from .replay import TraceEvent

LIMIT = 5


def _when(value) -> Optional[datetime]:
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    if not isinstance(value, datetime):
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def kb_oracle(server) -> Callable[..., bool]:
    """``has_hit(topic, before="")``. With ``before`` (an ISO time) only entries
    created earlier count, so a rule written because of the op is not held
    against it. One store search per topic."""
    ctx = server.ctx
    counters = _NoBump(ctx.counters)
    cache: dict[str, list[Optional[datetime]]] = {}

    def created(topic: str) -> list[Optional[datetime]]:
        if topic not in cache:
            ids: list = []
            search_mod._search_all_scopes(
                ctx.search, ctx.storage, counters, topic, LIMIT, [],
                min_rank=0.0, project="", ids_out=ids)
            dates = []
            for kind, eid in ids:
                e = ctx.storage.find_entry(str(kind).lower(), eid)
                dates.append(_when(getattr(e, "created_at", None)))
            cache[topic] = dates
        return cache[topic]

    def has_hit(topic: str, before: str = "") -> bool:
        if not topic:
            return False
        dates = created(topic)
        cut = _when(before) if before else None
        if cut is None:
            return bool(dates)
        return any(d is None or d < cut for d in dates)

    return has_hit


def label_traces(sessions: Iterable[list[TraceEvent]], has_hit: Callable[..., bool]) -> int:
    """Set ``kb_has_hit`` on every consequential op that has a topic. Returns
    how many were set."""
    n = 0
    for trace in sessions:
        for ev in trace:
            if ev.consequential and not ev.looked_up and ev.topic:
                ev.kb_has_hit = bool(has_hit(ev.topic, ev.ts))
                n += 1
    return n
