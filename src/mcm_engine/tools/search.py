"""Unified search tool — FTS5 across all knowledge scopes.

Rewired in MCM2-02 (Phase 0): the composite rank formula moved out of SQL
ORDER BY clauses into mcm_engine.scoring. SQL access goes through
SqliteSearch / SqliteStorage / SqliteCounters. Counter bumps (the inline
UPDATE-after-SELECT pattern) move to CounterStore.increment.
"""
from __future__ import annotations

import os
from datetime import datetime
from typing import Iterable, Literal, get_args

from mcp.server.fastmcp import FastMCP

from ..backends import (
    Capability,
    CounterStore,
    EntityType,
    SearchBackend,
    SearchHit,
    StorageBackend,
)
from ..db import log
from ..hooks.coverage import MISS_PREFIX
from ..policies import hidden as _hidden
from ..policies import policy_for, rank_inputs, render_hit
from ..refs import format_refs
from ..scoring import compose_rank, compose_rank_pinned_only, minmax_normalize
from ..tracker import SessionTracker
from ..tunables import env_float, env_int
from ..wiring import Context, coerce_context

# Quality gate: minimum normalized score (higher = better) for FTS results.
# The v1 SQL used `rank <= -1.0` (FTS5 rank is negative-better). After our
# higher-better normalization this becomes `score >= 1.0`.
# Unvalidated default; env-overridable for sweeps (#149).
RANK_THRESHOLD = env_float("MCM_SEARCH_RANK_THRESHOLD", 1.0)

# Staleness window: same 90-day threshold as v1 (unvalidated); env-overridable (#149).
STALE_DAYS = env_int("MCM_SEARCH_STALE_DAYS", 90)

# Scope string → entity-type set. Used by the `scope=` parameter on the
# public search tool. Unknown values fall back to all types (loud-failure
# on a bad scope would be worse UX than slightly-too-broad results).
_SCOPE_MAP: dict[str, frozenset[EntityType]] = {
    "all":       frozenset(EntityType),
    "knowledge": frozenset({EntityType.KNOWLEDGE}),
    "negative":  frozenset({EntityType.NEGATIVE}),
    "errors":    frozenset({EntityType.ERROR}),
    "rules":     frozenset({EntityType.RULE}),
}

# Literal mirror of the scope keys so the `search` scope param is an enum in the
# tool schema. Note these are the search-facing labels (errors/rules plural),
# distinct from EntityType's singular values. Guarded against _SCOPE_MAP.
SearchScope = Literal["all", "knowledge", "negative", "errors", "rules"]
assert set(get_args(SearchScope)) == set(_SCOPE_MAP), "SearchScope drifted from _SCOPE_MAP"

# Progressive disclosure (issue #119): a search hit's body (knowledge Detail,
# negative Why/Fix, error root_cause/fix) is the dominant source of tool-output
# tokens in a session, re-read from the prompt cache every later turn. Default
# search to a compact one-line-summary hit; callers pull a body on demand via
# get_entry / read_rule, or pass detail="full" for the old behavior.
DetailLevel = Literal["summary", "full"]

# Match snippet (issue #135): the backend-supplied highlight of WHY a row
# matched (FTS5 snippet / Postgres ts_headline / OpenSearch highlight) is shown
# under a summary hit so relevance is legible without fetching the body — most
# useful under a semantic backend, where the one-liner need not reveal the
# match. Length-capped so it never re-introduces the #119 body-token cost.
def _snippet_max() -> int:
    return max(0, env_int("MCM_SNIPPET_MAX", 160))

# Issue #171: in summary mode the inline NEGATIVE Why/Fix and ERROR
# root_cause/fix (kept inline since #136) are the remaining body-token sink —
# several paragraphs each. Cap each field to a few hundred chars with a
# get_entry pointer; detail="full" stays uncapped. 0 disables the cap.
def _inline_field_max() -> int:
    return max(0, env_int("MCM_INLINE_FIELD_MAX", 320))

# Issue #171: NEGATIVE/ERROR hits inline their body even in summary mode, so a
# generic single-token match crowds the response with costly hits (a KNOWLEDGE/
# RULE summary line is one cheap line; a NEGATIVE/ERROR is a capped paragraph).
# Bound how many of each surface in the multi-scope "all" summary path. The
# per-scope `limit` still governs scoped (scope="negative") and detail="full"
# queries. 0 disables (fall back to `limit`).
def _neg_err_summary_cap() -> int:
    return max(0, env_int("MCM_NEG_ERR_SUMMARY_CAP", 3))


# Issue #202: report_error's matches share one byte budget. 0 disables it.
def _report_error_budget() -> int:
    return max(0, env_int("MCM_REPORT_ERROR_BUDGET", 3500))


def _cap_inline_field(text: str, detail: DetailLevel, entity: str, eid: int) -> str:
    """Truncate an inline NEGATIVE/ERROR body field in summary mode, with a
    get_entry pointer, so the asymmetric #136 inline never re-introduces the
    #119 body-token cost. detail="full" and a disabled cap pass through."""
    n = _inline_field_max()
    if detail != "summary" or n <= 0 or len(text) <= n:
        return text
    return text[:n].rstrip() + f"… (get_entry('{entity}', {eid}) for full)"


def _format_snippet(snippet: str | None) -> str:
    """Render a capped, single-line match snippet, or '' when there is none or
    the cap disables it. Collapses newlines so a hit stays one logical line."""
    n = _snippet_max()
    if not snippet or n <= 0:
        return ""
    text = " ".join(snippet.split())
    if len(text) > n:
        text = text[:n].rstrip() + "…"
    return f"\n  Match: {text}" if text else ""


def _body_hint(result: str, detail: DetailLevel) -> str:
    """Append a once-per-response pointer telling a summary caller how to pull a
    body. get_entry handles all four entity types by id (read_rule takes a path,
    not the id shown in results, so it is deliberately not named here). Full
    responses and empty results are returned unchanged."""
    if not result or detail != "summary":
        return result
    return (
        result
        + "\n\n(summary view — fetch any full body with get_entry(\"<type>\", <id>); "
        "pass detail=\"full\" to search to include all bodies inline.)"
    )


def search_response(result: str, query: str, detail: DetailLevel) -> str:
    """What the search tool answers for these matches, before any nudge."""
    if result:
        return _body_hint(result, detail)
    hint = ""
    if len(query.split()) > 2:
        hint = (
            " This is FTS5 keyword search, not semantic: the words are"
            " AND-ed. Retry with 1-3 core keywords instead of a"
            " sentence."
        )
    return f"{MISS_PREFIX}{query}'.{hint}"


def _staleness_tag(age_days: float | None, last_hit_age_days: float | None, pinned: bool) -> str:
    if pinned or age_days is None:
        return ""
    if age_days < STALE_DAYS:
        return ""
    if last_hit_age_days is not None and last_hit_age_days < STALE_DAYS:
        return ""
    return " [STALE]"


# valid_until (v16): a row past its validity window is "expired by validity" —
# distinct from [STALE] ("stale by disuse"). Soft-handled: tagged and heavily
# deprioritized (rank multiplier) so it sinks below live hits, but still
# returned (the min_rank gate is on raw relevance, not this composite, so the
# penalty only reorders — it never drops the row). Mirrors rules + knowledge.
EXPIRED_PENALTY = env_float("MCM_SEARCH_EXPIRED_PENALTY", 0.1)  # unvalidated; sweep via #149


def _is_expired(valid_until: datetime | None) -> bool:
    age = _age_days(valid_until)
    return age is not None and age > 0  # valid_until in the past


def _pinned_tag(pinned: bool) -> str:
    return " [PINNED]" if pinned else ""


def _with_nudge(result: str, tracker: SessionTracker, topic: str | None = None) -> str:
    nudge = tracker.get_nudge(topic)
    if nudge:
        return f"{result}\n\n---\n{nudge}"
    return result


def _age_days(ts: datetime | None) -> float | None:
    if ts is None:
        return None
    # Adapter datetimes mix tz-aware (Postgres TIMESTAMPTZ) and tz-naive
    # (SQLite ISO strings). Use a now() matching ts's awareness so the
    # subtraction works without depending on which storage adapter
    # produced the row.
    now = datetime.now(ts.tzinfo) if ts.tzinfo is not None else datetime.now()
    delta = now - ts
    return delta.total_seconds() / 86400.0


def _project_match(row_project: str | None, requested: str) -> bool:
    """Replicate the OR-with-NULL/empty semantics from the v1 search SQL."""
    return (
        row_project == requested
        or row_project is None
        or row_project == ""
    )


def _score_and_format_entry(
    hit: SearchHit,
    storage: StorageBackend,
    counters: CounterStore,
    project: str,
    relevance: float = 1.0,
    include_archived: bool = False,
    detail: DetailLevel = "summary",
) -> tuple[float, str] | None:
    """Unified read path (issue #181): one scorer + renderer for every kind.
    The kind decides only what policies.py says it decides: visibility, which
    rank terms apply, and the hit's text."""
    e = storage.find_entry(hit.entity_type.value, hit.entity_id)
    if e is None:
        return None
    if _hidden(e, include_archived=include_archived):
        return None
    if project and not _project_match(e.project, project):
        return None
    policy = policy_for(e.kind)
    # Outcomes (#21, #232), any kind: the raw counts are shown; the rank uses
    # them weighted by each reporter's trust, the author's own left out.
    correct = int(e.facets.get("correct_count") or 0)
    incorrect = int(e.facets.get("incorrect_count") or 0)
    outcome_tag = f" [worked {correct}, failed {incorrect}]" if (correct or incorrect) else ""
    weighed: dict = {}
    if correct or incorrect:
        from ..trust import actor_weight
        author = e.facets.get("created_by")
        wc = wi = 0.0
        for actor, passed in storage.list_outcomes(e.kind, e.id):
            if author and actor == author:
                continue
            w = actor_weight(actor)
            if passed:
                wc += w
            else:
                wi += w
        weighed = {"correct_count": wc, "incorrect_count": wi}
    if not policy.composite_rank:
        composite = compose_rank_pinned_only(
            relevance=relevance, pinned=hit.is_pinned, **weighed)
        tags = outcome_tag + _pinned_tag(hit.is_pinned)
    else:
        snap = counters.last_flushed_snapshot(hit.entity_type, hit.entity_id)
        extra: dict = weighed or (
            {"correct_count": 0, "incorrect_count": 0} if policy.governed else {})
        composite = compose_rank(
            relevance=relevance,
            hit_count=snap.get("hit_count"),
            reinforcement_count=snap.get("reinforcement_count"),
            pinned=bool(snap.get("pinned")),
            age_days=_age_days(e.created_at),
            **extra, **rank_inputs(e),
        )
        expired = _is_expired(e.valid_until)
        if expired:
            composite *= EXPIRED_PENALTY
        tags = (
            _staleness_tag(_age_days(e.created_at), _age_days(e.last_hit_at), hit.is_pinned)
            + (" [EXPIRED]" if expired else "")
            + outcome_tag
            + _pinned_tag(hit.is_pinned)
        )
    text = render_hit(
        e, detail=detail, tags=tags,
        cap=lambda t, ent, eid: _cap_inline_field(t, detail, ent, eid),
    )
    return composite, text


# Most inferred links one kind's hits bring along (#404). 0 shows none.
def _linked_cap() -> int:
    return max(0, env_int("MCM_SEARCH_LINKED_CAP", 3))


def _inferred_links(storage, etype, eid) -> set | None:
    """The links of an entry that the ruminator made; None when the store could not say."""
    if Capability.RELATION_ORIGIN not in getattr(storage, "capabilities", ()):
        return set()
    try:
        rows = storage.list_relation_origins(touching=(etype.value, eid))
    except Exception:
        return None
    return {(o.source_type, o.source_id, o.target_type, o.target_id, o.relation) for o in rows if not o.ended_reason}


def _spread_linked(etype, top, storage, counters, *, include_archived, cap, detail="summary", shown=None,
                   linked_cap=None):
    """One hop over the relations graph from the direct hits (#35, #404): entries of any kind linked to a hit,
    appended after the hits and never ranked above one. An entry that fixes a hit is marked as answering it,
    anything else as related; a link the ruminator inferred says "may", and those are capped apart. Read-only."""
    shown = set() if shown is None else shown
    skip = {(etype, eid) for _, _, eid in top} | shown
    answers, hand, guessed_answers, guessed = [], [], [], []
    unread, why = [], ""
    for _, _, hid in top:
        try:
            outs = storage.list_outgoing_relations(etype, hid)
            ins = storage.list_incoming_relations(etype, hid)
        except Exception as e:
            log(f"search: links of {etype.value} #{hid} could not be read: {e}")
            unread.append(f"#{hid}")
            why = f"{type(e).__name__}: {e}"
            continue
        if not outs and not ins:
            continue
        inferred = _inferred_links(storage, etype, hid)
        for rel, incoming in [(r, False) for r in outs] + [(r, True) for r in ins]:
            other = (rel.source_type, rel.source_id) if incoming else (rel.target_type, rel.target_id)
            if other in skip:
                continue
            guess = inferred is None or (rel.source_type.value, rel.source_id, rel.target_type.value,
                                         rel.target_id, rel.relation) in inferred
            if rel.relation == "fixes" and incoming:
                word = "may answer" if guess else "answers"
                (guessed_answers if guess else answers).append((other, f"[{word} {etype.name} #{hid}]"))
            elif guess and rel.relation == "fixes":
                continue
            else:
                (guessed if guess else hand).append((other, "[may be related]" if guess else "[related]"))
            skip.add(other)
    out: list[str] = []
    for bucket, room in (((answers + hand), cap), ((guessed_answers + guessed),
                          _linked_cap() if linked_cap is None else max(0, linked_cap))):
        for (otype, oid), tag in bucket:
            if room <= 0:
                break
            hit = SearchHit(entity_type=otype, entity_id=oid, score=0.0)
            res = _score_and_format_entry(hit, storage, counters, "", 0.0, include_archived, detail)
            if res is None:  # archived / superseded / missing -> not surfaced
                continue
            room -= 1
            shown.add((otype, oid))
            # After the "[RULE #<id>]" tag: the id is inside it, so a bare "[RULE]" no longer matches.
            out.append(res[1].replace("]", "]" + tag, 1))
    if unread:
        out.append(f"[links not read: {etype.name} {', '.join(unread)}] {why}")
    return out


# Most candidates one scope will pull while filling a filtered page (#243).
_FETCH_CEILING = 5000


def _scope_block(
    etype: EntityType,
    search_backend: SearchBackend,
    storage: StorageBackend,
    counters: CounterStore,
    *,
    query: str,
    limit: int,
    project: str,
    min_rank: float,
    bump_counters: bool,
    include_archived: bool = False,
    detail: DetailLevel = "summary",
    ids_out: list | None = None,
    or_fallback: bool | None = None,
    tops: dict | None = None,
) -> list[str]:
    """Search one entity scope and return formatted result strings.
    ``or_fallback`` (#201) is passed to a natural-mode backend only; None
    leaves the backend's own behavior."""
    # Pull more than `limit` so the threshold filter still has options to
    # sort across. SqliteSearch already sorts by raw rank desc; the
    # composite re-sort may reorder a bit.
    extra = {} if or_fallback is None else {"fallback": or_fallback}

    def fetch(n: int):
        return search_backend.search_entries(query, kinds={etype.value}, limit=n, **extra)

    def score(raw_hits) -> list[tuple[float, str, int]]:
        # Batch min-max relevance normalization (#27): scale-free across adapters
        # (SQLite bm25 vs Postgres ts_rank_cd) because it uses THIS batch's own
        # score range rather than a fixed, adapter-specific midpoint.
        _scores = [h.score for h in raw_hits]
        _lo = min(_scores) if _scores else 0.0
        _hi = max(_scores) if _scores else 0.0
        scored: list[tuple[float, str, int]] = []  # (composite, formatted, entity_id)
        for hit in raw_hits:
            if min_rank > 0 and hit.score < min_rank:
                continue
            relevance = minmax_normalize(hit.score, _lo, _hi)
            result = _score_and_format_entry(hit, storage, counters, project, relevance, include_archived, detail)
            if result is None:
                continue
            composite, formatted = result
            # Issue #135: in summary mode append the backend's match highlight so a
            # hit's relevance is legible without fetching the body. detail="full"
            # already carries the whole body, so no snippet there.
            if detail == "summary":
                formatted += _format_snippet(hit.snippet)
            scored.append((composite, formatted, hit.entity_id))
        return scored

    # #243: the project, archive and rank filters run after the fetch, so a
    # short page widens the fetch until it fills or the backend runs out.
    want = max(limit, 1) * 3
    while True:
        raw_hits = fetch(want)
        scored = score(raw_hits)
        if len(scored) >= limit or len(raw_hits) < want or want >= _FETCH_CEILING:
            break
        want = min(want * 4, _FETCH_CEILING)

    scored.sort(key=lambda x: x[0], reverse=True)
    top = scored[:limit]

    if ids_out is not None:
        ids_out.extend((etype.name, eid) for _, _, eid in top)

    policy = policy_for(etype)
    if bump_counters and policy.tracks_hits:
        # Hit-count tracking is best-effort telemetry. Under write-lock
        # contention (concurrent writer, WAL checkpoint) counters.increment's
        # commit re-raises "database is locked" — that must never take down the
        # read path. Swallow write failures so search always returns results.
        for _, _, eid in top:
            try:
                counters.increment(etype, eid, "hit_count")
                counters.increment(etype, eid, "last_hit_at")
            except Exception as e:
                log(f"search: hit-count bump skipped for {etype.name} #{eid} ({e})")

    out_lines = [f for _, f, _ in top]
    if tops is not None:
        tops[etype] = (top, limit, detail)
    elif top:
        out_lines += _spread_linked(
            etype, top, storage, counters, include_archived=include_archived, cap=limit, detail=detail,
        )
    return out_lines


_SCOPE_ORDER = (EntityType.KNOWLEDGE, EntityType.NEGATIVE, EntityType.ERROR, EntityType.RULE)


def _collect_scopes(
    search_backend: SearchBackend,
    storage: StorageBackend,
    counters: CounterStore,
    query: str,
    limit: int,
    *,
    min_rank: float,
    project: str,
    entity_types: frozenset[EntityType] = frozenset(EntityType),
    include_archived: bool = False,
    detail: DetailLevel = "summary",
    detail_by_type: dict | None = None,
    ids_out: list | None = None,
    linked_cap: int | None = None,
) -> dict[EntityType, list[str]]:
    """Formatted hits per entity scope. ``detail_by_type`` overrides ``detail``
    for single scopes (report_error keeps errors at full detail)."""
    # Apply gate only when min_rank > 0 (the explicit-search path passes 0
    # to disable).
    gate = min_rank if min_rank > 0 else 0.0
    multi_scope = len(entity_types) > 1
    overrides = detail_by_type or {}

    def run(or_fallback: bool | None, ids: list | None) -> dict[EntityType, list[str]]:
        out: dict[EntityType, list[str]] = {}
        tops: dict = {}
        for etype in _SCOPE_ORDER:
            if etype not in entity_types:
                continue
            d = overrides.get(etype, detail)
            policy = policy_for(etype)
            scope_limit = limit
            # Issue #171: NEGATIVE/ERROR inline their (capped) body even in
            # summary, so bound how many surface in the multi-scope summary
            # path. Scoped queries and detail="full" keep the caller's limit.
            cap = _neg_err_summary_cap()
            if d == "summary" and multi_scope and cap > 0 and not policy.composite_rank:
                scope_limit = min(limit, cap)
            out[etype] = _scope_block(
                etype, search_backend, storage, counters,
                query=query, limit=scope_limit,
                # A rule is shown whatever project the search names (#330).
                project="" if policy.governed else project,
                min_rank=gate, bump_counters=policy.tracks_hits,
                include_archived=include_archived, detail=d, ids_out=ids,
                or_fallback=or_fallback, tops=tops,
            )
        # Links are followed once every kind's own hits are known, so a hit is never repeated as a link.
        shown = {(et, eid) for et, (top, _, _) in tops.items() for _, _, eid in top}
        for et, (top, cap, d) in tops.items():
            if top:
                out[et] += _spread_linked(et, top, storage, counters, include_archived=include_archived,
                                          cap=cap, detail=d, shown=shown, linked_cap=linked_cap)
        return out

    # Issue #201: a natural-mode backend decides its OR fallback per call, so
    # one empty scope padded a query that matched strictly elsewhere. Run every
    # scope strict first and loosen only when the query as a whole found nothing.
    if multi_scope and getattr(search_backend, "query_mode", None) == "natural":
        ids: list = []
        blocks = run(False, ids)
        if not any(blocks.values()):
            ids = []
            blocks = run(True, ids)
        if ids_out is not None:
            ids_out.extend(ids)
        return blocks
    return run(None, ids_out)


def _search_all_scopes(
    search_backend: SearchBackend,
    storage: StorageBackend,
    counters: CounterStore,
    query: str,
    limit: int,
    plugin_search_scopes: list,
    *,
    min_rank: float,
    project: str,
    entity_types: frozenset[EntityType] = frozenset(EntityType),
    include_archived: bool = False,
    detail: DetailLevel = "summary",
    ids_out: list | None = None,
    blocks_out: dict | None = None,
    linked_cap: int | None = None,
) -> str:
    """``blocks_out`` receives the rendered hits per kind. ``linked_cap`` stands in for MCM_SEARCH_LINKED_CAP."""
    blocks = _collect_scopes(
        search_backend, storage, counters, query, limit,
        min_rank=min_rank, project=project, entity_types=entity_types,
        include_archived=include_archived, detail=detail, ids_out=ids_out, linked_cap=linked_cap,
    )
    results: list[str] = [hit for etype in _SCOPE_ORDER for hit in blocks.get(etype, [])]
    if blocks_out is not None:
        blocks_out.update({et.value: list(hits) for et, hits in blocks.items() if hits})

    # Plugin search scopes route through the SearchBackend (MCM2-07).
    # Only included in the "all" scope, since `scope=` targets engine-managed
    # entity types only.
    if entity_types == frozenset(EntityType):
        for scope in plugin_search_scopes:
            try:
                scope_results = search_backend.search_plugin(scope, query, limit)
                results.extend(scope_results)
            except Exception as e:
                label = getattr(scope, "label", "") or "plugin"
                log(f"search: plugin scope {label} failed ({e})")
                results.append(f"[{label}] search failed: {type(e).__name__}: {e}")

    return "\n\n".join(results) if results else ""


# report_error (#202): the known error and its fix first and whole, then what
# else matched as summaries, most actionable kind first.
_ERROR_MATCH_ORDER = (EntityType.ERROR, EntityType.RULE, EntityType.NEGATIVE, EntityType.KNOWLEDGE)


def error_matches(
    search_backend: SearchBackend,
    storage: StorageBackend,
    counters: CounterStore,
    query: str,
    *,
    project: str,
    limit: int = 5,
    min_rank: float | None = None,
    ids_out: list | None = None,
    blocks_out: dict | None = None,
) -> str:
    """The matches report_error hands back: error hits at full detail, every
    other kind as a summary, cut to one byte budget. Error hits are never cut.
    ``blocks_out`` receives the kept hits per kind."""
    blocks = _collect_scopes(
        search_backend, storage, counters, query, limit,
        min_rank=RANK_THRESHOLD if min_rank is None else min_rank, project=project,
        detail="summary", detail_by_type={EntityType.ERROR: "full"}, ids_out=ids_out,
    )
    budget = _report_error_budget()
    kept: list[str] = list(blocks.get(EntityType.ERROR, []))
    by_kind: dict[str, list[str]] = {EntityType.ERROR.value: list(kept)} if kept else {}
    used = sum(len(h.encode()) for h in kept)
    dropped = 0
    for etype in _ERROR_MATCH_ORDER[1:]:
        for hit in blocks.get(etype, []):
            size = len(hit.encode())
            if budget and used + size > budget:
                dropped += 1
                continue
            kept.append(hit)
            by_kind.setdefault(etype.value, []).append(hit)
            used += size
    if blocks_out is not None:
        blocks_out.update(by_kind)
    if not kept:
        return ""
    text = "\n\n".join(kept)
    if dropped:
        text += f"\n\n({dropped} more match(es) left out to keep this short; search(\"{query}\") lists them.)"
    return text + (
        "\n\n(errors shown whole; other matches are summaries — fetch a body with "
        "get_entry(\"<type>\", <id>).)"
    )


def register_search_tools(
    mcp: FastMCP,
    ctx_or_db,
    tracker: SessionTracker,
    plugin_search_scopes: list,
    project_name: str = "",
):
    """Register the unified search tool.

    Accepts a Context or a raw KnowledgeDB for backward compat.

    Args:
        project_name: Default project for scoping report_error auto-searches.
    """
    ctx = coerce_context(ctx_or_db)
    storage = ctx.storage
    counters = ctx.counters
    search_backend = ctx.search

    def search_all(query: str, limit: int = 5, ids_out: list | None = None) -> str:
        """report_error's auto-search: quality-gated, project-scoped, error
        hits whole and the rest as summaries under one byte budget (#202)."""
        return error_matches(
            search_backend, storage, counters, query,
            project=project_name, limit=limit, ids_out=ids_out,
        )

    @mcp.tool()
    def search(
        query: str,
        scope: SearchScope = "all",
        limit: int = 10,
        project: str = "",
        include_archived: bool = False,
        detail: DetailLevel = "summary",
    ) -> str:
        """Search across knowledge, negative knowledge, errors, rules,
        and plugin data.

        Args:
            query: 1-3 keywords, not a sentence (FTS5 AND-matching, not semantic).
            scope: which entity types to search (default "all").
            limit: max results per entity type.
            project: filter knowledge/negative/error rows by project name.
            include_archived: include soft-deleted rules. Default False —
                archived rules are invisible to everyday search.
            detail: "summary" (default) returns one compact line per hit —
                id, kind, title/topic, the one-line summary, tags/category and
                score — and omits the long body (knowledge Detail, negative
                Why/Fix, error root_cause/fix). Fetch a body on demand with
                get_entry("<type>", <id>). "full" returns every body inline,
                the pre-#119 behavior.

        Uses FTS5 full-text search with LIKE fallback. Results are ranked by
        a composite of text relevance, hit frequency, reinforcement, and
        recency. Entries older than 90 days without recent hits are tagged
        [STALE]. Pinned items are tagged [PINNED] and never go stale.
        """
        tracker.record_call("search", topic=query)
        entity_types = _SCOPE_MAP.get(scope, _SCOPE_MAP["all"])
        # Explicit search: no quality gate.
        ids: list = []
        result = _search_all_scopes(
            search_backend, storage, counters, query, limit,
            plugin_search_scopes,
            min_rank=0.0, project=project,
            entity_types=entity_types,
            include_archived=include_archived,
            detail=detail,
            ids_out=ids,
        )
        # issue #156: record topic coverage (resident=true) for this session.
        tracker.record_coverage(query, query, ids)
        return _with_nudge(search_response(result, query, detail), tracker, query)

    return search_all
