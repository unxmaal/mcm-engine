"""Where one `search` call's time goes, and what N searches cost one after
another and at the same time, through the server's own tool path (#385).
Hit counts are bumped as a live search bumps them: run it on a copy."""
from __future__ import annotations

import asyncio
import json
import statistics
import threading
import time
import urllib.request
from contextlib import contextmanager
from typing import Any, Iterator

from ..tools import search as search_mod

DEFAULT_QUERIES = ("pytest", "docker", "migration", "deploy", "timeout", "hook")

# part -> (what holds the methods, the methods timed as that part)
_LEAVES: dict[str, tuple[str, tuple[str, ...]]] = {
    "fts": ("search", ("search_entries", "search_plugin")),
    "entry_read": ("storage", ("find_entry",)),
    "outcome_read": ("storage", ("list_outcomes",)),
    "counter_read": ("counters", ("last_flushed_snapshot",)),
    "hit_write": ("counters", ("increment",)),
    "related": ("storage", ("list_outgoing_relations", "list_incoming_relations", "list_relation_origins")),
    "tracker": ("tracker", ("record_call", "record_coverage", "get_nudge")),
}
# score_render: the rest of the time inside the search itself. dispatch: the rest of the tool call.
PARTS = (*_LEAVES, "score_render", "dispatch")
# the parts that are calls to the store, each its own round trip
STORE_PARTS = tuple(p for p in _LEAVES if p != "tracker")
_MISSING = object()


class Probe:
    """Times the store, counter and tracker calls a search makes, and counts
    how many searches are running at once."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._local = threading.local()
        self._undo: list[tuple[Any, str, Any]] = []
        self._reset()

    def _reset(self) -> None:
        self.ms = dict.fromkeys(_LEAVES, 0.0)
        self.calls = dict.fromkeys(_LEAVES, 0)
        self.search_ms = 0.0
        self.running = 0
        self.peak = 0
        self.found: list[tuple[str, tuple]] = []

    def take(self) -> dict:
        with self._lock:
            got = {"ms": self.ms, "calls": self.calls, "search_ms": self.search_ms,
                   "peak": self.peak, "found": self.found}
            self._reset()
            return got

    def _leaf(self, part: str, fn):
        def timed(*a, **k):
            depth = getattr(self._local, "depth", 0)
            self._local.depth = depth + 1
            t0 = time.perf_counter()
            try:
                return fn(*a, **k)
            finally:
                took = (time.perf_counter() - t0) * 1000
                self._local.depth = depth
                if depth == 0:  # a timed call made inside another belongs to the outer one
                    with self._lock:
                        self.ms[part] += took
                        self.calls[part] += 1
        return timed

    def _whole(self, fn):
        def timed(*a, **k):
            with self._lock:
                self.running += 1
                self.peak = max(self.peak, self.running)
            ids: list = []
            given = k.get("ids_out")
            k["ids_out"] = ids
            t0 = time.perf_counter()
            try:
                return fn(*a, **k)
            finally:
                took = (time.perf_counter() - t0) * 1000
                if given is not None:
                    given.extend(ids)
                with self._lock:
                    self.search_ms += took
                    self.running -= 1
                    self.found.append((a[3], tuple(ids)))
        return timed

    @contextmanager
    def installed(self, server) -> Iterator["Probe"]:
        holders = {"search": server.ctx.search, "storage": server.ctx.storage,
                   "counters": server.ctx.counters, "tracker": server.tracker}
        original = search_mod._search_all_scopes
        try:
            for part, (holder, names) in _LEAVES.items():
                obj = holders[holder]
                for name in names:
                    fn = getattr(obj, name, None)
                    if not callable(fn):
                        continue
                    self._undo.append((obj, name, vars(obj).get(name, _MISSING)))
                    object.__setattr__(obj, name, self._leaf(part, fn))
            search_mod._search_all_scopes = self._whole(original)
            yield self
        finally:
            search_mod._search_all_scopes = original
            while self._undo:
                obj, name, old = self._undo.pop()
                if old is _MISSING:
                    object.__delattr__(obj, name)
                else:
                    object.__setattr__(obj, name, old)


def _free_port() -> int:
    import socket
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _ids_by_query(found) -> dict[str, list]:
    out: dict[str, list] = {}
    for query, ids in found:
        out.setdefault(query, []).append(sorted(ids))
    return out


def _unlimited(plain, queries: list[str], limit: int) -> tuple[float, list[str]]:
    """Every query on its own thread, no limiter: what lifting the limit would run."""
    gate = threading.Barrier(len(queries))
    errors: list[str] = []

    def one(q: str) -> None:
        gate.wait()
        try:
            plain(query=q, limit=limit)
        except Exception as e:  # noqa: BLE001
            errors.append(f"{type(e).__name__}: {e}")

    threads = [threading.Thread(target=one, args=(q,), daemon=True) for q in queries]
    t0 = time.perf_counter()
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return (time.perf_counter() - t0) * 1000, errors


async def _single(server, probe: Probe, queries: list[str], repeat: int, limit: int) -> dict:
    ms = dict.fromkeys(PARTS, 0.0)
    calls = dict.fromkeys(_LEAVES, 0)
    by_query = {q: {"query": q, "total_ms": 0.0, "hits": 0} for q in queries}
    total = 0.0
    for _ in range(repeat):
        for q in queries:
            probe.take()
            t0 = time.perf_counter()
            await server.mcp.call_tool("search", {"query": q, "limit": limit})
            whole = (time.perf_counter() - t0) * 1000
            got = probe.take()
            inside = sum(got["ms"][p] for p in STORE_PARTS)
            for part in _LEAVES:
                ms[part] += got["ms"][part]
                calls[part] += got["calls"][part]
            ms["score_render"] += got["search_ms"] - inside
            ms["dispatch"] += whole - got["search_ms"] - got["ms"]["tracker"]
            total += whole
            by_query[q]["total_ms"] += whole / repeat
            by_query[q]["hits"] = len(got["found"][-1][1]) if got["found"] else 0
    count = repeat * len(queries)
    parts = {p: {"ms": ms[p] / count, "share": (ms[p] / total) if total else 0.0,
                 "calls": calls.get(p, 0) / count} for p in PARTS}
    largest = max(parts, key=lambda p: parts[p]["ms"])
    store = {k: sum(parts[p][k] for p in STORE_PARTS) for k in ("ms", "share", "calls")}
    return {"calls": count, "total_ms": total / count, "parts": parts, "store": store, "largest": largest,
            "largest_share": parts[largest]["share"],
            "over_half": largest if parts[largest]["share"] > 0.5 else None,
            "by_query": list(by_query.values())}


async def _burst(server, probe: Probe, queries: list[str], repeat: int, limit: int) -> dict:
    plain = server.mcp._tool_manager._tools["search"].fn.__wrapped__
    call = lambda q: server.mcp.call_tool("search", {"query": q, "limit": limit})
    serial, limited, unlimited = [], [], []
    limited_peak = unlimited_peak = 0
    same = True
    errors: list[str] = []
    for _ in range(repeat):
        probe.take()
        t0 = time.perf_counter()
        for q in queries:
            await call(q)
        serial.append((time.perf_counter() - t0) * 1000)
        want = _ids_by_query(probe.take()["found"])

        t0 = time.perf_counter()
        await asyncio.gather(*[call(q) for q in queries])
        limited.append((time.perf_counter() - t0) * 1000)
        limited_peak = max(limited_peak, probe.take()["peak"])

        took, errs = await asyncio.to_thread(_unlimited, plain, queries, limit)
        unlimited.append(took)
        errors += errs
        got = probe.take()
        unlimited_peak = max(unlimited_peak, got["peak"])
        same = same and _ids_by_query(got["found"]) == want
    serial_ms, limited_ms, unlimited_ms = (statistics.median(x) for x in (serial, limited, unlimited))
    single_ms = serial_ms / len(queries)
    return {"n": len(queries), "queries": queries, "single_ms": single_ms, "serial_ms": serial_ms,
            "limited_ms": limited_ms, "limited_in_flight": limited_peak,
            "limited_over_single": limited_ms / single_ms,
            "unlimited_ms": unlimited_ms, "unlimited_in_flight": unlimited_peak,
            "unlimited_over_single": unlimited_ms / single_ms,
            "unlimited_same_ids": same, "unlimited_errors": errors}


async def _http(server, probe: Probe, queries: list[str], repeat: int, limit: int) -> dict:
    """One lookup as the hook sends it: a new MCP session, its searches at once."""
    import uvicorn

    from ..hooks.mcp_http import call_tools
    from ..transport import build_asgi_app, quiet_server

    port = _free_port()
    uv = quiet_server(uvicorn.Config(build_asgi_app(server, transport="streamable-http"),
                                     host="127.0.0.1", port=port, log_level="error"))
    serving = asyncio.create_task(uv.serve())
    url = f"http://127.0.0.1:{port}/mcp"
    args = lambda q: ("search", {"query": q, "scope": "all", "limit": limit, "detail": "summary"})

    async def lookup(qs: list[str]) -> float:
        t0 = time.perf_counter()
        await asyncio.to_thread(call_tools, url, [args(q) for q in qs], timeout=120)
        return (time.perf_counter() - t0) * 1000

    def post(q: str) -> None:
        req = urllib.request.Request(f"http://127.0.0.1:{port}/api/v1/call/search", method="POST",
                                     data=json.dumps(args(q)[1]).encode("utf-8"),
                                     headers={"content-type": "application/json"})
        with urllib.request.urlopen(req, timeout=120) as reply:
            json.load(reply)["text"]

    async def through_api(qs: list[str]) -> float:
        t0 = time.perf_counter()
        await asyncio.gather(*[asyncio.to_thread(post, q) for q in qs])
        return (time.perf_counter() - t0) * 1000

    try:
        deadline = time.monotonic() + 30
        while not uv.started:
            if serving.done() or time.monotonic() > deadline:
                raise RuntimeError("search-bench: the HTTP server did not start")
            await asyncio.sleep(0.02)
        await lookup(queries[:1])
        await through_api(queries[:1])
        session, one, many, api_one, api_many = [], [], [], [], []
        peak = api_peak = 0
        api_same = api_serial_same = True
        for _ in range(repeat):
            session.append(await lookup([]))
            for q in dict.fromkeys(queries):
                one.append(await lookup([q]))
            probe.take()
            for q in queries:
                api_one.append(await through_api([q]))
            want = _ids_by_query(probe.take()["found"])
            for q in reversed(queries):  # the control: a search moves hit counts, so order alone can change a result
                api_one.append(await through_api([q]))
            api_serial_same = (_ids_by_query(probe.take()["found"]) == want) and api_serial_same
            api_many.append(await through_api(queries))
            got = probe.take()
            api_peak = max(api_peak, got["peak"])
            api_same = (_ids_by_query(got["found"]) == want) and api_same
            probe.take()
            many.append(await lookup(queries))
            peak = max(peak, probe.take()["peak"])
    finally:
        uv.should_exit = True
        await serving
    one_ms, n_ms = statistics.median(one), statistics.median(many)
    return {"n": len(queries), "session_ms": statistics.median(session), "one_ms": one_ms,
            "n_ms": n_ms, "in_flight": peak, "n_over_one": n_ms / one_ms,
            "api_one_ms": statistics.median(api_one), "api_n_ms": statistics.median(api_many),
            "api_in_flight": api_peak, "api_same_ids": api_same, "api_serial_same_ids": api_serial_same}


async def _run(server, queries, n, repeat, limit, http) -> dict:
    burst_queries = [queries[i % len(queries)] for i in range(n)]
    probe = Probe()
    with probe.installed(server):
        for q in queries:  # connections opened, caches warm
            await server.mcp.call_tool("search", {"query": q, "limit": limit})
        single = await _single(server, probe, queries, repeat, limit)
        burst = await _burst(server, probe, burst_queries, repeat, limit)
        over_http = await _http(server, probe, burst_queries, repeat, limit) if http else None
    return {"store": str(server.ctx.storage.identity), "queries": list(queries), "n": n,
            "repeat": repeat, "limit": limit, "single": single, "burst": burst, "http": over_http}


def run(server, queries, *, n: int = 3, repeat: int = 5, limit: int = 8, http: bool = True) -> dict:
    """The report for ``server``'s store. The HTTP part serves ``server`` once;
    a server it has served cannot be served again."""
    queries = [q for q in queries if q.strip()]
    if not queries:
        raise ValueError("search-bench needs at least one query")
    if n < 1 or repeat < 1:
        raise ValueError("search-bench needs --n and --repeat of 1 or more")
    return asyncio.run(_run(server, queries, n, repeat, limit, http))


def format_report(rep: dict) -> str:
    one, burst, http = rep["single"], rep["burst"], rep["http"]
    n = burst["n"]
    lines = [
        f"search-bench: {rep['store']}",
        f"queries: {' '.join(rep['queries'])} (limit {rep['limit']}, {rep['repeat']} repeats)",
        "",
        f"One search, mean of {one['calls']} calls: {one['total_ms']:.1f} ms",
        f"  {'part':<14}{'ms':>9}{'share':>8}{'calls':>8}",
    ]
    for part in PARTS:
        p = one["parts"][part]
        calls = f"{p['calls']:.1f}" if part in _LEAVES else ""
        lines.append(f"  {part:<14}{p['ms']:>9.1f}{p['share']:>8.0%}{calls:>8}")
    verdict = "over half" if one["over_half"] else "no part is over half"
    lines.append(f"  largest: {one['largest']} {one['largest_share']:.0%} ({verdict})")
    store = one["store"]
    each = store["ms"] / store["calls"] if store["calls"] else 0.0
    lines.append(f"  store calls: {store['calls']:.1f} a search, {each:.2f} ms each, {store['share']:.0%} of the time")
    lines.append("  by query: " + ", ".join(
        f"{r['query']} {r['total_ms']:.0f} ms/{r['hits']} hits" for r in one["by_query"]))
    lines += [
        "",
        f"{n} searches in process ({' '.join(burst['queries'])}), median of {rep['repeat']}",
        f"  {'one after another':<26}{burst['serial_ms']:>9.1f} ms  ({burst['single_ms']:.1f} ms each)",
        f"  {'at once, limit of one':<26}{burst['limited_ms']:>9.1f} ms  "
        f"{burst['limited_over_single']:.2f}x one search, {burst['limited_in_flight']} running at a time",
        f"  {'at once, no limit':<26}{burst['unlimited_ms']:>9.1f} ms  "
        f"{burst['unlimited_over_single']:.2f}x one search, {burst['unlimited_in_flight']} running at a time, "
        f"same entries found: {'yes' if burst['unlimited_same_ids'] else 'NO'}, "
        f"errors: {len(burst['unlimited_errors'])}",
    ]
    lines += [f"    {e}" for e in burst["unlimited_errors"][:5]]
    if http:
        lines += [
            "",
            f"over HTTP, a new MCP session per lookup, median of {rep['repeat']}",
            f"  {'session only':<26}{http['session_ms']:>9.1f} ms",
            f"  {'1 search':<26}{http['one_ms']:>9.1f} ms",
            f"  {f'{n} searches at once':<26}{http['n_ms']:>9.1f} ms  "
            f"{http['n_over_one']:.2f}x one search, {http['in_flight']} running at a time",
            f"over HTTP, through the API, no session to open, median of {rep['repeat']}",
            f"  {'1 search':<26}{http['api_one_ms']:>9.1f} ms",
            f"  {f'{n} searches at once':<26}{http['api_n_ms']:>9.1f} ms  "
            f"{http['api_in_flight']} running at a time, "
            f"same entries found: {'yes' if http['api_same_ids'] else 'NO'} "
            f"(one after another in the other order: {'yes' if http['api_serial_same_ids'] else 'NO'})",
        ]
    return "\n".join(lines)
