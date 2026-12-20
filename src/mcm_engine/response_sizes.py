"""Bytes of every tool response, by tool (#260). Kept in memory since the
server started; the nudge the tracker appends is counted apart from the answer."""
from __future__ import annotations

import functools
import json
import math
import threading
from collections import deque
from datetime import datetime, timezone

from .tracker import strip_nudge

KEEP = 5000


def _size(result) -> tuple[int, int]:
    """(answer bytes, nudge bytes) of one tool result."""
    if not isinstance(result, str):
        try:
            return len(json.dumps(result, default=str).encode("utf-8")), 0
        except (TypeError, ValueError):
            return len(str(result).encode("utf-8")), 0
    whole = len(result.encode("utf-8"))
    answer = len(strip_nudge(result).encode("utf-8"))
    return answer, whole - answer


def _rank(values: list[int], p: float) -> int:
    """Nearest-rank percentile."""
    return values[max(0, math.ceil(p * len(values)) - 1)] if values else 0


class ResponseSizes:
    def __init__(self, keep: int = KEEP):
        self._keep = keep
        self._lock = threading.Lock()
        self._tools: dict[str, dict] = {}
        self.since = datetime.now(timezone.utc)

    def record(self, tool: str, result) -> None:
        answer, nudge = _size(result)
        with self._lock:
            t = self._tools.setdefault(tool, {
                "count": 0, "bytes": 0, "nudge_bytes": 0, "max": 0,
                "recent": deque(maxlen=self._keep)})
            t["count"] += 1
            t["bytes"] += answer
            t["nudge_bytes"] += nudge
            t["max"] = max(t["max"], answer)
            t["recent"].append(answer)

    def report(self) -> dict:
        with self._lock:
            snap = {k: dict(v, recent=sorted(v["recent"])) for k, v in self._tools.items()}
        tools = {}
        for name, t in sorted(snap.items(), key=lambda kv: (-kv[1]["bytes"], kv[0])):
            tools[name] = {
                "count": t["count"], "bytes": t["bytes"],
                "median": _rank(t["recent"], 0.5), "p90": _rank(t["recent"], 0.9),
                "max": t["max"], "nudge_bytes": t["nudge_bytes"],
            }
        return {
            "since": self.since.isoformat(timespec="seconds"),
            "percentiles_over_last": self._keep,
            "total": {k: sum(t[k] for t in tools.values())
                      for k in ("count", "bytes", "nudge_bytes")},
            "tools": tools,
        }

    def format(self) -> str:
        rep = self.report()
        tot = rep["total"]
        lines = [f"Tool response bytes since {rep['since']}: {tot['count']} calls, "
                 f"{tot['bytes']} answer bytes, {tot['nudge_bytes']} nudge bytes."]
        for name, t in rep["tools"].items():
            lines.append(
                f"  {name}: count={t['count']} bytes={t['bytes']} median={t['median']} "
                f"p90={t['p90']} max={t['max']} nudge={t['nudge_bytes']}")
        return "\n".join(lines)

    def recording(self, mcp) -> None:
        """Make every tool registered on ``mcp`` from now on record its result."""
        register = mcp.tool

        def tool(*args, **kwargs):
            decorate = register(*args, **kwargs)

            def wrap(fn):
                name = kwargs.get("name") or fn.__name__

                @functools.wraps(fn)
                def recorded(*a, **k):
                    result = fn(*a, **k)
                    self.record(name, result)
                    return result

                decorate(recorded)
                return fn

            return wrap

        mcp.tool = tool
