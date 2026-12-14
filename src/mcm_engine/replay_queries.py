"""Replay of real tool calls against one store (issue #182).

Extract every search / report_error / get_entry / read_rule call this server
answered from Claude Code JSONL transcripts and replay each against a store.
The report records the ids each search-shaped call returns, so two reports of
the same transcripts (two builds, or one store before and after a change)
compare with ``compare_reports``, and the response sizes against what the
transcript recorded. The replay is read-only: counter bumps are disabled.
"""
from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Iterable, Optional

from .backends import EntityType
from .eval.trace_transcript import _content_blocks
from .hooks.mcp_enforcement import _CLAUDE_MCP_TOOL_RE
from .sanitize import clean_error, wrap_untrusted
from .tools import search as search_mod
from .tools.corpus import _TEXT_FIELDS, _render_entry
from .tools.knowledge import error_query, error_response
from .tracker import strip_nudge
from .wiring import Context
from .jsonl import lines as jsonl_lines

REPLAYED = ("search", "report_error", "get_entry", "read_rule")
# Which MCP servers' tools are replayed: a regex searched in the server part
# of ``mcp__<server>__<tool>``. A bare tool name has no server and is skipped.
DEFAULT_SERVER = r"mcm"


@dataclass
class ReplayQuery:
    tool: str
    args: dict
    source: str
    seq: int
    # Wire bytes of the recorded answer with the tracker nudge removed (a nudge
    # is session state, which a replay does not have); -1 = not in the transcript.
    recorded_bytes: int = -1
    recorded_raw_bytes: int = -1   # as the client received it, nudge included
    recorded_text: Optional[str] = None


def _tool_of(name: str, server: str) -> str:
    """The tool name when ``name`` is a tool of a matching server, else ""."""
    m = _CLAUDE_MCP_TOOL_RE.match(name or "")
    if not m or not re.search(server, m.group(1)):
        return ""
    return m.group(2)


def _result_text(block: dict) -> str:
    """The text of a recorded tool_result, out of its JSON envelope if it has one."""
    c = block.get("content")
    if isinstance(c, list):
        c = "".join(x.get("text", "") for x in c if isinstance(x, dict))
    text = str(c or "")
    if text.startswith("{"):
        try:
            inner = json.loads(text)
        except json.JSONDecodeError:
            return text
        if isinstance(inner, dict) and isinstance(inner.get("result"), str):
            return inner["result"]
    return text


def kind_bytes(text: str, blocks: dict[str, list[str]]) -> dict[str, int]:
    """Rendered bytes per hit kind, from the hits the renderer produced.
    What is left of ``text`` (separators, headers, footers) is ``other``."""
    out = {kind: sum(len(h.encode("utf-8")) for h in hits) for kind, hits in blocks.items() if hits}
    rest = len(text.encode("utf-8")) - sum(out.values())
    if rest:
        out["other"] = rest
    return out


def wire_bytes(text: str) -> int:
    """Bytes of a tool result as the client receives it: the compact JSON
    envelope the MCP layer wraps every result in (#199)."""
    return len(json.dumps({"result": text}, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))


@dataclass
class Extraction:
    queries: list = field(default_factory=list)
    duplicates: int = 0       # tool_use ids already seen (a session copied into two files)
    other_servers: int = 0    # same tool names on a server that did not match
    unreadable: list = field(default_factory=list)


def extract(paths: Iterable[str | Path], *, server: str = DEFAULT_SERVER) -> Extraction:
    """Every replayable tool_use of a matching server across the transcripts,
    in file order, each paired with its recorded tool_result when the
    transcript holds one. A tool_use id is counted once across all files.
    Unparseable lines are skipped, never raised."""
    out = Extraction()
    seen: set[str] = set()
    for path in paths:
        try:
            text = Path(path).read_text(encoding="utf-8", errors="replace")
        except OSError:
            out.unreadable.append(str(path))
            continue
        seq = 0
        pending: dict[str, ReplayQuery] = {}
        for line in jsonl_lines(text):
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(rec, dict):
                continue
            for block in _content_blocks(rec):
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "tool_result":
                    q = pending.pop(str(block.get("tool_use_id")), None)
                    if q is not None:
                        raw = _result_text(block)
                        q.recorded_text = strip_nudge(raw)
                        q.recorded_bytes = wire_bytes(q.recorded_text)
                        q.recorded_raw_bytes = wire_bytes(raw)
                    continue
                if block.get("type") != "tool_use":
                    continue
                name = block.get("name", "") or ""
                tool = _tool_of(name, server)
                if tool not in REPLAYED:
                    m = _CLAUDE_MCP_TOOL_RE.match(name)
                    if m and m.group(2) in REPLAYED:
                        out.other_servers += 1
                    continue
                tid = str(block["id"]) if block.get("id") else ""
                if tid:
                    if tid in seen:
                        out.duplicates += 1
                        continue
                    seen.add(tid)
                args = block.get("input") if isinstance(block.get("input"), dict) else {}
                q = ReplayQuery(tool=tool, args=dict(args), source=Path(path).name, seq=seq)
                out.queries.append(q)
                if tid:
                    pending[tid] = q
                seq += 1
    return out


def extract_queries(paths: Iterable[str | Path], *, server: str = DEFAULT_SERVER) -> list[ReplayQuery]:
    return extract(paths, server=server).queries


# ---- one query -----------------------------------------------------

def _ranked_ids(ctx: Context, q: ReplayQuery, project_name: str, *,
                blocks_out: dict | None = None) -> tuple[list, str]:
    """(ranked ids, the tool's whole answer before any nudge) for a
    search-shaped query, computed the way the tool computes it (search: no
    quality gate; report_error: gated, keyword query, the server's project)."""
    a = q.args
    ids: list = []
    if q.tool == "search":
        scope = a.get("scope") or "all"
        query = str(a.get("query") or "")
        detail = a.get("detail") or "summary"
        matches = search_mod._search_all_scopes(
            ctx.search, ctx.storage, ctx.counters, query,
            int(a.get("limit") or 10), [],
            min_rank=0.0, project=str(a.get("project") or ""),
            entity_types=search_mod._SCOPE_MAP.get(scope, search_mod._SCOPE_MAP["all"]),
            include_archived=bool(a.get("include_archived", False)),
            detail=detail, ids_out=ids, blocks_out=blocks_out,
        )
        text = search_mod.search_response(matches, query, detail)
    else:
        error_text = str(a.get("error_text") or "")
        pattern, _, _, _, trimmed = clean_error(error_text, a.get("context") or None, None, None)
        query = error_query(error_text)
        matches = search_mod.error_matches(
            ctx.search, ctx.storage, ctx.counters, query,
            project=project_name,
            min_rank=None, ids_out=ids, blocks_out=blocks_out,
        ) if query else ""
        text = error_response(pattern, trimmed, query, matches)
    return [list(i) for i in ids], text


def _point_read(ctx: Context, q: ReplayQuery) -> Optional[str]:
    """What get_entry / read_rule answer on the server for this call, before
    any nudge, or None when the row is not there."""
    a = q.args
    if q.tool == "get_entry":
        try:
            etype = EntityType(str(a.get("entity_type")))
            eid = int(a.get("entry_id"))
        except (ValueError, TypeError):
            return None
        row = ctx.storage.find_by_id(etype, eid)
        return None if row is None else _render_entry(etype, row, _TEXT_FIELDS[etype])
    row = ctx.storage.find_rule_by_file_path(str(a.get("file_path") or ""))
    if row is None or not row.content:
        return None
    return wrap_untrusted(row.content)


@dataclass
class QueryResult:
    tool: str
    args: dict
    source: str
    seq: int
    ids: list = field(default_factory=list)
    recorded_bytes: int = -1       # search/report_error: what the client got at the time
    replayed_bytes: int = -1       # search/report_error: wire bytes of the replayed result
    kind_bytes: dict = field(default_factory=dict)   # rendered bytes per hit kind
    empty: bool = False            # search-shaped: no id came back
    missing: bool = False          # point read: the row is not there


@dataclass
class ReplayReport:
    store: str
    counts: dict = field(default_factory=dict)
    results: dict = field(default_factory=dict)
    sizes: dict = field(default_factory=dict)
    ranked: list = field(default_factory=list)   # ids per search-shaped query, for compare_reports
    extraction: dict = field(default_factory=dict)   # duplicates dropped, other servers' calls skipped

    def as_dict(self) -> dict:
        return asdict(self)


def replay(ctx: Context, queries: list[ReplayQuery], *, store: str = "",
           project_name: str = "", extraction: Optional[Extraction] = None) -> ReplayReport:
    """Run every query once and record what came back."""
    # read-only: never let the replay move hit counts
    ctx.counters.increment = lambda *a, **k: None  # type: ignore[method-assign]
    results: list[QueryResult] = []
    for q in queries:
        if q.tool in ("search", "report_error"):
            blocks: dict = {}
            ids, text = _ranked_ids(ctx, q, project_name, blocks_out=blocks)
            results.append(QueryResult(
                q.tool, q.args, q.source, q.seq, ids=ids,
                recorded_bytes=q.recorded_bytes, replayed_bytes=wire_bytes(text),
                kind_bytes=kind_bytes(text, blocks), empty=not ids))
        else:
            results.append(QueryResult(
                q.tool, q.args, q.source, q.seq, missing=_point_read(ctx, q) is None))

    report = ReplayReport(store=store)
    if extraction is not None:
        report.extraction = {"duplicates": extraction.duplicates,
                             "other_servers": extraction.other_servers,
                             "unreadable": list(extraction.unreadable)}
    for tool in REPLAYED:
        rs = [r for r in results if r.tool == tool]
        report.counts[tool] = len(rs)
        if not rs:
            continue
        flag = "empty" if tool in ("search", "report_error") else "missing"
        n = sum(getattr(r, flag) for r in rs)
        report.results[tool] = {"n": len(rs), flag: n, f"{flag}_share": n / len(rs)}
        if flag == "empty":
            report.sizes[tool] = size_stats(rs)
    report.ranked = [{"tool": r.tool, "source": r.source, "seq": r.seq, "ids": r.ids}
                     for r in results if r.tool in ("search", "report_error")]
    return report


def _top5_by_kind(ids: list) -> dict:
    out: dict = {}
    for kind, eid in ids:
        out.setdefault(kind, []).append(eid)
    return {k: v[:5] for k, v in out.items()}


def compare_reports(before: dict, after: dict) -> dict:
    """Two replays of the same queries (two builds, one store), query by
    query: did the returned ids change, and how."""
    def rows(report):
        return {(r["tool"], r["source"], r["seq"]): [tuple(i) for i in r["ids"]]
                for r in report.get("ranked", [])}
    b, a = rows(before), rows(after)
    out: dict = {}
    for tool in ("search", "report_error"):
        keys = [k for k in b if k[0] == tool and k in a]
        n = len(keys)
        if not n:
            continue
        stat = dict.fromkeys(
            ("identical", "no_new_ids", "kept_kinds_top5_unchanged", "error_ids_unchanged", "emptied"), 0)
        for k in keys:
            bi, ai = b[k], a[k]
            stat["identical"] += bi == ai
            stat["no_new_ids"] += set(ai) <= set(bi)
            tb, ta = _top5_by_kind(bi), _top5_by_kind(ai)
            stat["kept_kinds_top5_unchanged"] += all(ta[kind] == tb.get(kind) for kind in ta)
            stat["error_ids_unchanged"] += [i for i in bi if i[0] == "ERROR"] == [i for i in ai if i[0] == "ERROR"]
            stat["emptied"] += bool(bi) and not ai
        out[tool] = {"n": n, **{name: v / n for name, v in stat.items()}}
    return out


def format_comparison(cmp: dict) -> str:
    return "\n".join(
        f"{tool:<13} n={s['n']:<5} " + "  ".join(f"{k}={v:.3f}" for k, v in s.items() if k != "n")
        for tool, s in cmp.items())


def _quantiles(values: list[int]) -> dict[str, float]:
    if not values:
        return {"n": 0, "total": 0, "median": 0.0, "p90": 0.0}
    v = sorted(values)
    n = len(v)
    return {"n": n, "total": sum(v),
            "median": float(v[(n - 1) // 2] if n % 2 else (v[n // 2 - 1] + v[n // 2]) / 2),
            "p90": float(v[min(n - 1, int(0.9 * (n - 1) + 0.5))])}


def size_stats(rs: list[QueryResult]) -> dict:
    """Bytes per replayed response against what the transcript recorded (#199).
    Both are the tool's whole answer with no nudge, in the wire envelope. The
    ratio is over the paired queries only, so a transcript without results
    gives sizes but no ratio."""
    out: dict = {"replayed": _quantiles([r.replayed_bytes for r in rs])}
    out["paired"] = sum(r.recorded_bytes >= 0 for r in rs)
    out["unpaired"] = len(rs) - out["paired"]
    totals: dict[str, int] = {}
    for r in rs:
        for k, v in r.kind_bytes.items():
            totals[k] = totals.get(k, 0) + v
    out["replayed"]["by_kind"] = dict(sorted(totals.items(), key=lambda kv: -kv[1]))
    paired = [r for r in rs if r.recorded_bytes >= 0]
    out["recorded"] = _quantiles([r.recorded_bytes for r in paired])
    if out["recorded"]["total"]:
        out["replayed_ratio"] = sum(r.replayed_bytes for r in paired) / out["recorded"]["total"]
    return out


# ---- store resolution ---------------------------------------------------------------

_DSN_PASSWORD = re.compile(r"(?<=://)([^/@:\s]+):[^/@\s]*@")


def redact_store(store: str) -> str:
    """A store string safe to print: a DSN's password replaced by ``***``."""
    return _DSN_PASSWORD.sub(r"\1:***@", store)


def open_context(store: str, *, query_mode: str = "strict", ensure: bool = True) -> Context:
    """A full Context (storage + counters + search) for a SQLite path or a
    Postgres DSN. With ``ensure`` (default) the schema is ensured, so a pre-4.0
    snapshot migrates, backfills and reconciles exactly as a deployment would;
    a verifier passes ``ensure=False`` to observe the store without repairing it."""
    from .adapters.sqlite.session import InMemorySession

    if store.startswith(("postgres://", "postgresql://")):
        from .adapters.postgres._pool import make_pool
        from .adapters.postgres.counters import PostgresCounters
        from .adapters.postgres.search import PostgresSearch
        from .adapters.postgres.storage import PostgresStorage

        pool = make_pool(store)
        storage = PostgresStorage(dsn=store, pool=pool)
        if ensure:
            storage.ensure_schema()
        return Context(storage=storage, counters=PostgresCounters(store, pool=pool),
                       search=PostgresSearch(store, pool=pool, query_mode=query_mode),
                       session=InMemorySession())

    from .adapters.sqlite.counters import SqliteCounters
    from .adapters.sqlite.search import SqliteSearch
    from .adapters.sqlite.storage import SqliteStorage
    from .db import KnowledgeDB

    path = store[len("sqlite:///"):] if store.startswith("sqlite:///") else store
    db = KnowledgeDB(path)
    storage = SqliteStorage(db=db)
    if ensure:
        storage.ensure_schema()
    return Context(storage=storage, counters=SqliteCounters(db=db),
                   search=SqliteSearch(db=db), session=InMemorySession())


def format_report(report: ReplayReport) -> str:
    lines = [f"store: {report.store}"]
    ex = report.extraction
    if ex:
        lines.append(f"  extraction: duplicates dropped={ex.get('duplicates', 0)}  "
                     f"other servers skipped={ex.get('other_servers', 0)}  "
                     f"unreadable files={len(ex.get('unreadable', []))}")
    for tool in REPLAYED:
        res = report.results.get(tool)
        if not res:
            lines.append(f"  {tool:13s} n=0")
            continue
        flag = "empty" if "empty" in res else "missing"
        lines.append(f"  {tool:13s} n={res['n']:<5d} {flag}={res[flag]} ({res[flag + '_share']:.1%})")
    for tool, s in report.sizes.items():
        lines.append(f"  bytes/{tool}: paired={s.get('paired', 0)} unpaired={s.get('unpaired', 0)}")
        for side in ("recorded", "replayed"):
            q = s[side]
            ratio = s.get(f"{side}_ratio")
            tail = f"  x{ratio:.2f} of recorded" if ratio is not None else ""
            lines.append(f"    {side:9s} n={q['n']:<5d} total={q['total'] / 1024:9.1f}KB "
                         f"median={q['median']:8.0f} p90={q['p90']:8.0f}{tail}")
            if q.get("by_kind"):
                lines.append("              " + "  ".join(
                    f"{k}={v / 1024:.0f}KB" for k, v in q["by_kind"].items()))
    return "\n".join(lines)
