"""Characterization replay of the legacy vs unified read paths (issue #182,
4.0 program #176).

Extract every search / report_error / get_entry / read_rule call this server
answered from Claude Code JSONL transcripts, replay each against one store
under ``MCM_ENTRY_MODEL=legacy`` and ``unified`` in the same process, and
report agreement: the served text for get_entry / read_rule, Jaccard on the
returned id set plus rank-prefix agreement for search / report_error. A query
that returns nothing on both sides is counted and left out of the means. The
replay is read-only: counter bumps are disabled while it runs.
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Iterable, Optional

from .backends import EntityType
from .entries import from_entry
from .eval.trace_transcript import _content_blocks
from .hooks.mcp_enforcement import _CLAUDE_MCP_TOOL_RE
from .sanitize import clean_error, wrap_untrusted
from .tools import search as search_mod
from .tools.corpus import _TEXT_FIELDS, _render_entry
from .tools.knowledge import error_query, error_response
from .tracker import strip_nudge
from .wiring import Context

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
        for line in text.splitlines():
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


# ---- one query, one read path -----------------------------------------------------

def _ranked_ids(ctx: Context, q: ReplayQuery, project_name: str, *, gate: bool = True,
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
            min_rank=(None if gate else 0.0), ids_out=ids, blocks_out=blocks_out,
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


def _projection_equal(ctx: Context, q: ReplayQuery) -> Optional[bool]:
    """Does the entries row project back to the legacy row this call reads?
    None when there is no legacy row. Not a read path: neither tool reads
    entries today."""
    a = q.args
    if q.tool == "get_entry":
        try:
            etype = EntityType(str(a.get("entity_type")))
            row = ctx.storage.find_by_id(etype, int(a.get("entry_id")))
        except (ValueError, TypeError):
            return None
    else:
        etype = EntityType.RULE
        row = ctx.storage.find_rule_by_file_path(str(a.get("file_path") or ""))
    if row is None:
        return None
    e = ctx.storage.find_entry(etype.value, row.id)
    return e is not None and from_entry(e) == row


# ---- agreement ------------------------------------------------------------------

def jaccard(a: list, b: list) -> float:
    sa, sb = {tuple(x) for x in a}, {tuple(x) for x in b}
    if not sa and not sb:
        return 1.0
    return len(sa & sb) / len(sa | sb)


def topk_jaccard(a: list, b: list, k: int = 5) -> float:
    return jaccard(a[:k], b[:k])


def prefix_agreement(a: list, b: list) -> float:
    """Share of the longer list that is an identical ranked prefix."""
    n = max(len(a), len(b))
    if n == 0:
        return 1.0
    k = 0
    for x, y in zip(a, b):
        if list(x) != list(y):
            break
        k += 1
    return k / n


@dataclass
class QueryResult:
    tool: str
    args: dict
    source: str
    seq: int
    agree: bool
    jaccard: float = 1.0
    prefix: float = 1.0
    text_identical: bool = True
    top5: float = 1.0
    gate_flip: bool = False        # report_error only: the raw-score gate emptied one side
    ungated_jaccard: float = 1.0   # report_error only: agreement with the gate off
    legacy_ids: list = field(default_factory=list)
    unified_ids: list = field(default_factory=list)
    recorded_bytes: int = -1       # search/report_error: what the client got at the time
    legacy_bytes: int = -1         # search/report_error: wire bytes of the replayed result
    unified_bytes: int = -1
    legacy_kind_bytes: dict = field(default_factory=dict)   # rendered bytes per hit kind
    unified_kind_bytes: dict = field(default_factory=dict)
    empty_both: bool = False       # search-shaped: neither side returned an id
    missing_both: bool = False     # point read: the row is on neither side
    projection_equal: Optional[bool] = None   # point read: entries row == legacy row


@dataclass
class ReplayReport:
    store: str
    counts: dict = field(default_factory=dict)
    agreement: dict = field(default_factory=dict)
    sizes: dict = field(default_factory=dict)
    disagreements: list = field(default_factory=list)
    ranked: list = field(default_factory=list)   # unified ids per search-shaped query, for compare_reports
    extraction: dict = field(default_factory=dict)   # duplicates dropped, other servers' calls skipped

    def as_dict(self) -> dict:
        return asdict(self)


def _with_model(model: str):
    prev = os.environ.get("MCM_ENTRY_MODEL")
    os.environ["MCM_ENTRY_MODEL"] = model
    return prev


def _restore(prev: Optional[str]) -> None:
    if prev is None:
        os.environ.pop("MCM_ENTRY_MODEL", None)
    else:
        os.environ["MCM_ENTRY_MODEL"] = prev


def _strip_match(text: str) -> str:
    """Drop the backend snippet lines: the unified index windows a facet-only
    match over its neighbours (#181), which is a known, bounded difference."""
    return "\n".join(l for l in text.split("\n") if not l.startswith("  Match: "))


def _share(flags: list) -> Optional[float]:
    return sum(bool(f) for f in flags) / len(flags) if flags else None


def _mean(values: list) -> Optional[float]:
    return sum(values) / len(values) if values else None


def replay(ctx: Context, queries: list[ReplayQuery], *, store: str = "",
           project_name: str = "", jaccard_threshold: float = 0.9,
           extraction: Optional[Extraction] = None) -> ReplayReport:
    """Run every query under both read paths and score the agreement. A query
    where neither side returns anything is counted and reported, not scored."""
    # read-only: never let the replay move hit counts
    ctx.counters.increment = lambda *a, **k: None  # type: ignore[method-assign]
    results: list[QueryResult] = []
    prev = os.environ.get("MCM_ENTRY_MODEL")
    try:
        for q in queries:
            if q.tool in ("search", "report_error"):
                l_blocks: dict = {}
                u_blocks: dict = {}
                _with_model("legacy")
                l_ids, l_text = _ranked_ids(ctx, q, project_name, blocks_out=l_blocks)
                _with_model("unified")
                u_ids, u_text = _ranked_ids(ctx, q, project_name, blocks_out=u_blocks)
                j = jaccard(l_ids, u_ids)
                p = prefix_agreement(l_ids, u_ids)
                same_text = _strip_match(l_text) == _strip_match(u_text)
                flip, uj = False, j
                if q.tool == "report_error" and (bool(l_ids) != bool(u_ids)):
                    # the quality gate is an absolute raw FTS score (RANK_THRESHOLD)
                    # and the two indexes score on different scales; measure the
                    # flip and what the paths return with the gate off
                    flip = True
                    _with_model("legacy")
                    lu, _ = _ranked_ids(ctx, q, project_name, gate=False)
                    _with_model("unified")
                    uu, _ = _ranked_ids(ctx, q, project_name, gate=False)
                    uj = jaccard(lu, uu)
                results.append(QueryResult(
                    q.tool, q.args, q.source, q.seq, agree=(j >= jaccard_threshold),
                    jaccard=j, prefix=p, text_identical=same_text,
                    top5=topk_jaccard(l_ids, u_ids), gate_flip=flip, ungated_jaccard=uj,
                    legacy_ids=l_ids, unified_ids=u_ids,
                    recorded_bytes=q.recorded_bytes,
                    legacy_bytes=wire_bytes(l_text), unified_bytes=wire_bytes(u_text),
                    legacy_kind_bytes=kind_bytes(l_text, l_blocks),
                    unified_kind_bytes=kind_bytes(u_text, u_blocks),
                    empty_both=(not l_ids and not u_ids)))
            else:
                _with_model("legacy")
                l_row = _point_read(ctx, q)
                _with_model("unified")
                u_row = _point_read(ctx, q)
                results.append(QueryResult(
                    q.tool, q.args, q.source, q.seq, agree=(l_row == u_row),
                    missing_both=(l_row is None and u_row is None),
                    projection_equal=_projection_equal(ctx, q)))
    finally:
        _restore(prev)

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
        if tool in ("search", "report_error"):
            scored = [r for r in rs if not r.empty_both]
            agg: dict[str, Any] = {
                "agree": _share([r.agree for r in scored]),
                "scored": len(scored),
                "empty_both": len(rs) - len(scored),
                "empty_both_share": (len(rs) - len(scored)) / len(rs),
                "mean_jaccard": _mean([r.jaccard for r in scored]),
                "exact_order": _share([r.prefix == 1.0 for r in scored]),
                "text_identical": _share([r.text_identical for r in scored]),
                "top5_jaccard": _mean([r.top5 for r in scored]),
            }
            if tool == "report_error":
                agg["gate_flips"] = sum(r.gate_flip for r in rs)
                agg["mean_ungated_jaccard"] = _mean([r.ungated_jaccard for r in scored])
            report.sizes[tool] = size_stats(rs)
        else:
            scored = [r for r in rs if not r.missing_both]
            proj = [r.projection_equal for r in rs if r.projection_equal is not None]
            agg = {
                "agree": _share([r.agree for r in scored]),
                "scored": len(scored),
                "missing_both": len(rs) - len(scored),
                "missing_both_share": (len(rs) - len(scored)) / len(rs),
                "entries_projection_equal": _share(proj),
            }
        report.agreement[tool] = agg
    report.disagreements = [asdict(r) for r in results
                            if not r.agree or r.projection_equal is False]
    report.ranked = [{"tool": r.tool, "source": r.source, "seq": r.seq, "ids": r.unified_ids}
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
    """Bytes per response, replayed under both read paths, against what the
    transcript recorded (#199). Both sides are the tool's whole answer with no
    nudge, in the wire envelope. The ratios are over the paired queries only,
    so a transcript without results gives sizes but no ratio."""
    out = {"legacy": _quantiles([r.legacy_bytes for r in rs]),
           "unified": _quantiles([r.unified_bytes for r in rs])}
    out["paired"] = sum(r.recorded_bytes >= 0 for r in rs)
    out["unpaired"] = len(rs) - out["paired"]
    for side in ("legacy", "unified"):
        totals: dict[str, int] = {}
        for r in rs:
            for k, v in getattr(r, f"{side}_kind_bytes").items():
                totals[k] = totals.get(k, 0) + v
        out[side]["by_kind"] = dict(sorted(totals.items(), key=lambda kv: -kv[1]))
    paired = [r for r in rs if r.recorded_bytes >= 0]
    out["recorded"] = _quantiles([r.recorded_bytes for r in paired])
    rec_total = out["recorded"]["total"]
    if rec_total:
        out["legacy_ratio"] = sum(r.legacy_bytes for r in paired) / rec_total
        out["unified_ratio"] = sum(r.unified_bytes for r in paired) / rec_total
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


def _fmt(v: Any) -> str:
    if v is None:
        return "n/a"
    return f"{v:.3f}" if isinstance(v, float) else str(v)


def format_report(report: ReplayReport) -> str:
    lines = [f"store: {report.store}"]
    ex = report.extraction
    if ex:
        lines.append(f"  extraction: duplicates dropped={ex.get('duplicates', 0)}  "
                     f"other servers skipped={ex.get('other_servers', 0)}  "
                     f"unreadable files={len(ex.get('unreadable', []))}")
    for tool in REPLAYED:
        n = report.counts.get(tool, 0)
        agg = report.agreement.get(tool) or {}
        if not n:
            lines.append(f"  {tool:13s} n=0")
            continue
        left = "empty_both" if "empty_both" in agg else "missing_both"
        extra = "  ".join(f"{k}={_fmt(v)}" for k, v in agg.items()
                          if k not in ("agree", "scored", left, left + "_share"))
        lines.append(
            f"  {tool:13s} n={n:<5d} agree={_fmt(agg['agree'])} over {agg['scored']} scored; "
            f"{left}={agg[left]} ({agg[left + '_share']:.1%}) not scored  {extra}")
    lines.append(f"  disagreements: {len(report.disagreements)}")
    for tool, s in report.sizes.items():
        lines.append(f"  bytes/{tool}: paired={s.get('paired', 0)} unpaired={s.get('unpaired', 0)}")
        for side in ("recorded", "legacy", "unified"):
            q = s[side]
            ratio = s.get(f"{side}_ratio")
            tail = f"  x{ratio:.2f} of recorded" if ratio is not None else ""
            lines.append(f"    {side:9s} n={q['n']:<5d} total={q['total'] / 1024:9.1f}KB "
                         f"median={q['median']:8.0f} p90={q['p90']:8.0f}{tail}")
            if q.get("by_kind"):
                lines.append("              " + "  ".join(
                    f"{k}={v / 1024:.0f}KB" for k, v in q["by_kind"].items()))
    return "\n".join(lines)
