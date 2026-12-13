"""Corpus-wide governance tools — scroll_entries (#104), get_entry (#112),
recall_entry (#103), recall_events (#110), find_duplicate_entries /
find_conflicting_entries (#113).

These serve the audit/governance consumer that must visit *every* stored
entry regardless of entity type (a risk scanner flagging secrets / PII /
mis-classified content), rather than the FTS retrieval path. `scroll_entries`
is the paged-read half and `get_entry` the point-read half; `recall_entry` is
the act half (remove a flagged entry by id, with an audit trail) and
`recall_events` reads that audit trail back; the `find_*_entries` pair extends
rule-only dedup/conflict detection to the other entity types.
"""
from __future__ import annotations

import hashlib
import json
import os
from typing import Callable

from mcp.server.fastmcp import FastMCP

from ..backends import EntityType, EntityTypeLiteral
from ..db import log
from ..policies import policy_for
from ..recall import recall
from ..sanitize import clean_error, clean_negative, clean_summary_detail
from ..tracker import SessionTracker
from ..wiring import coerce_context

_DEFAULT_SCROLL_PAGE_MAX = 100

# A short label column per type, for the confirmation message.
_LABEL_COLUMN: dict[str, str] = {
    "knowledge": "topic",
    "negative":  "category",
    "error":     "pattern",
    "rule":      "title",
}


def _with_nudge(result: str, tracker: SessionTracker, topic: str | None = None) -> str:
    nudge = tracker.get_nudge(topic)
    if nudge:
        return f"{result}\n\n---\n{nudge}"
    return result


def _scroll_page_max() -> int:
    """Per-call ceiling on a scroll page (env MCM_SCROLL_PAGE_MAX, default
    100). One call can't outrun the transport; clients page by cursor."""
    try:
        v = int(os.environ.get("MCM_SCROLL_PAGE_MAX", "") or _DEFAULT_SCROLL_PAGE_MAX)
        return v if v > 0 else _DEFAULT_SCROLL_PAGE_MAX
    except (TypeError, ValueError):
        return _DEFAULT_SCROLL_PAGE_MAX


# The substantive text columns per entity type, in the order a scanner reads
# them. First entry is the row's headline (shown inline); the rest are the
# body a content scanner scores. Kept explicit rather than dataclass-derived
# so counter/id/timestamp noise never leaks into the scored content or the
# change-detection hash.
_TEXT_FIELDS: dict[EntityType, tuple[str, ...]] = {
    EntityType.KNOWLEDGE: ("topic", "summary", "detail", "rationale", "alternatives", "tags"),
    EntityType.NEGATIVE:  ("category", "what_failed", "why_failed", "correct_approach"),
    EntityType.ERROR:     ("pattern", "context", "root_cause", "fix", "tags"),
    EntityType.RULE:      ("title", "description", "content", "keywords", "category"),
}


def _content_hash(row, fields: tuple[str, ...]) -> str:
    """Stable 12-hex digest over a row's scored text, so a client can detect
    change across pages/runs without re-transferring the full body."""
    h = hashlib.sha256()
    for f in fields:
        val = getattr(row, f, None)
        h.update(b"\x00")
        if val:
            h.update(str(val).encode("utf-8", "replace"))
    return h.hexdigest()[:12]


def _entry_text(row, fields: tuple[str, ...]) -> str:
    """Whole-row scored text (all substantive fields joined) — the dedup unit."""
    return " ".join(str(getattr(row, f, "") or "") for f in fields).strip()


def _topic_body(row, fields: tuple[str, ...]) -> tuple[str, str]:
    """Split a row into (topic, body) for conflict detection: the headline
    column is the subject, the rest is the claim. Mirrors how rules split
    title vs content."""
    topic = str(getattr(row, fields[0], "") or "")
    body = " ".join(str(getattr(row, f, "") or "") for f in fields[1:]).strip()
    return topic, body


def _is_hidden(row) -> bool:
    """A row a hygiene sweep should ignore: soft-deleted (archived) or in a
    non-live status (superseded). Knowledge/negative/error carry
    none of these today and so are never hidden; once knowledge gains a
    status column (#111) its superseded rows fall out here automatically."""
    if getattr(row, "archived", False):
        return True
    return getattr(row, "status", "active") == "superseded"


def _render_entry(etype: EntityType, row, fields: tuple[str, ...]) -> str:
    headline = getattr(row, fields[0], "") or ""
    ts = getattr(row, "updated_at", None) or getattr(row, "created_at", None)
    classification = getattr(row, "source_classification", None)
    parts = [f"#{row.id} [{etype.value}] {headline}"]
    meta = [f"hash={_content_hash(row, fields)}"]
    if ts is not None:
        meta.append(f"updated={ts}")
    if classification:
        meta.append(f"class={classification}")
    if getattr(row, "status", "active") not in ("active", None):
        meta.append(f"status={row.status}")
    parts.append("  " + " | ".join(meta))
    for f in fields[1:]:
        val = getattr(row, f, None)
        if val:
            parts.append(f"  {f}: {val}")
    return "\n".join(parts)


def render_scroll_page(etype: EntityType, rows, *, after_id: int, n: int, cap: int) -> str:
    """The text of one scroll_entries page: entry blocks, then the cursor line."""
    entity_type = etype.value
    if not rows:
        return (
            f"No {entity_type} entries with id > {after_id}. "
            f"End of corpus for this type."
        )
    fields = _TEXT_FIELDS[etype]
    blocks = [_render_entry(etype, r, fields) for r in rows]
    last_id = rows[-1].id
    more = len(rows) == n
    footer = (
        f"--- page: {len(rows)} {entity_type} entr"
        f"{'y' if len(rows) == 1 else 'ies'}"
        f" (cap {cap}). next: scroll_entries('{entity_type}', after_id={last_id})"
        f"{'' if more else ' — likely last page'}"
    )
    return "\n\n".join(blocks) + "\n\n" + footer


# Entity types the corpus sanitizer can repair, in a stable sweep order.
_SANITIZABLE: tuple[EntityType, ...] = (
    EntityType.KNOWLEDGE, EntityType.NEGATIVE, EntityType.ERROR,
)


# Per-kind cleaner (issue #170): the fields it reads and rewrites, in order,
# and the function. Keys are disjoint, so this is a projection, not a policy.
_SANITIZERS: dict[EntityType, tuple[tuple[str, ...], Callable]] = {
    EntityType.KNOWLEDGE: (("summary", "detail"), clean_summary_detail),
    EntityType.NEGATIVE: (("what_failed", "why_failed", "correct_approach"), clean_negative),
    EntityType.ERROR: (("pattern", "context", "root_cause", "fix"), clean_error),
}
_UPDATERS: dict[EntityType, str] = {
    EntityType.KNOWLEDGE: "update_knowledge",
    EntityType.NEGATIVE: "update_negative",
    EntityType.ERROR: "update_error",
}


def _sanitize_plan(etype: EntityType, row) -> dict | None:
    """Return the field updates needed to de-pollute ``row`` (issue #170,
    follow-on to #142), or None when the row is already clean."""
    spec = _SANITIZERS.get(etype)
    if spec is None:
        return None
    fields, cleaner = spec
    *values, changed = cleaner(*(getattr(row, f, None) for f in fields))
    return dict(zip(fields, values)) if changed else None


def _apply_sanitize(storage, etype: EntityType, entry_id: int, fields: dict) -> None:
    """Write the de-polluted fields back through the typed update method."""
    getattr(storage, _UPDATERS[etype])(entry_id, **fields)


def _sanitize_table(storage, etype: EntityType, dry_run: bool, limit: int) -> dict:
    """Scan one entity table; re-split polluted rows when ``dry_run`` is False.
    Returns {scanned, polluted:[ids], applied:[ids], replaced:{id: old values}}."""
    scanned = 0
    polluted: list[int] = []
    applied: list[int] = []
    replaced: dict[int, dict] = {}
    for row in storage.iter_entries(etype):
        scanned += 1
        fields = _sanitize_plan(etype, row)
        if fields is None:
            continue
        polluted.append(row.id)
        if not dry_run and (limit <= 0 or len(applied) < limit):
            old = {f: getattr(row, f, None) for f, v in fields.items()
                   if getattr(row, f, None) != v}
            log(f"sanitize {etype.value} #{row.id} replaced: {json.dumps(old, ensure_ascii=False)}")
            _apply_sanitize(storage, etype, row.id, fields)
            applied.append(row.id)
            replaced[row.id] = old
    return {"scanned": scanned, "polluted": polluted, "applied": applied,
            "replaced": replaced}


def register_corpus_tools(
    mcp: FastMCP,
    ctx_or_db,
    tracker: SessionTracker,
) -> None:
    """Register scroll_entries (#104). recall_entry (#103) registers here too
    once its path lands."""
    ctx = coerce_context(ctx_or_db)
    storage = ctx.storage

    @mcp.tool()
    def scroll_entries(
        entity_type: EntityTypeLiteral,
        after_id: int = 0,
        limit: int = 100,
    ) -> str:
        """Paged, read-only enumerate over one entity type's full table, in
        id order — the corpus-audit counterpart to keyword `search`. Returns
        every entry so a scanner can visit the whole corpus; `search` only
        returns keyword matches.

        entity_type: one of knowledge, negative, error, rule.
        after_id: keyset cursor — pass the last id from the previous page (0
            starts at the beginning). Paging is stable under concurrent writes.
        limit: max entries this page; capped by MCM_SCROLL_PAGE_MAX (default
            100). O(n) total transfer across a full walk — the client pages.

        Each entry carries its id, headline, updated/created timestamp, a
        content hash (change detection), any source_classification, and the
        scored text body. The trailing line gives the next cursor.
        """
        # A bulk reader is read-only: record it as such so it resets the
        # store-reminder counter instead of tripping the write-loop blocks.
        tracker.record_call("scroll_entries")

        etype = EntityType(entity_type)
        cap = _scroll_page_max()
        n = limit if limit > 0 else _DEFAULT_SCROLL_PAGE_MAX
        n = min(n, cap)

        rows = storage.page_entries(etype, after_id=after_id, limit=n)
        return render_scroll_page(etype, rows, after_id=after_id, n=n, cap=cap)

    def _format_table_result(
        label: str, res: dict, dry_run: bool, example_type: str,
    ) -> str:
        verb = "updated" if not dry_run else "would clean"
        ids = res["polluted"] if dry_run else res["applied"]
        head = (
            f"{label}: scanned {res['scanned']} {label} entries, "
            f"{len(res['polluted'])} polluted; {verb} {len(ids)}."
        )
        if not ids:
            return head + (" Corpus clean." if not res["polluted"] else "")
        shown = ", ".join(f"#{i}" for i in ids[:50])
        more = f" (+{len(ids) - 50} more)" if len(ids) > 50 else ""
        tail = (
            "\nRun with dry_run=False to apply."
            if dry_run else f"\nVerify a few with get_entry('{example_type}', <id>)."
        )
        old = ""
        if res.get("replaced"):
            old = "\nReplaced values (the only copy; keep this output):\n" + "\n".join(
                f"#{i}: {json.dumps(v, ensure_ascii=False)}" for i, v in res["replaced"].items())
        return f"{head}\nids: {shown}{more}{tail}{old}"

    @mcp.tool()
    def sanitize_corpus(
        entity_type: str = "all",
        dry_run: bool = True,
        limit: int = 0,
    ) -> str:
        """Re-split entries that leaked a serialized-entry blob into a headline
        column (issue #170, follow-on to #142), across knowledge, negative, and
        error tables.

        The same leak that put a whole XML-serialized entry in a knowledge
        `summary` also crammed one into a NEGATIVE's `what_failed` and an ERROR's
        `pattern` — real text, then a stray `</what_failed>`/`<parameter …>`/
        `</invoke>` tail — shipping the entire body inline on every summary hit
        (NEGATIVE/ERROR Why/Fix stay inline per #136) and defeating progressive
        disclosure. Each cleaner keeps the clean prefix as the headline and
        salvages the sibling fields from the serialized blocks into their proper
        columns, only when those columns are empty.

        entity_type: "all" (default), or one of knowledge, negative, error.
        dry_run: True (default) only reports what WOULD change; False updates the
            rows in place via the typed storage update methods. DB is
            authoritative — writes go through the storage layer, never a file.
        limit: cap the rows UPDATED PER TABLE on the apply path (0 = no cap); the
            scan always counts the whole corpus. Run dry first, spot-check ids
            with get_entry, then apply.
        """
        tracker.record_call("sanitize_corpus")
        if entity_type == "all":
            etypes = _SANITIZABLE
        else:
            try:
                et = EntityType(entity_type)
            except ValueError:
                return (f"sanitize_corpus: unknown entity_type {entity_type!r}; "
                        "use all, knowledge, negative, or error.")
            if et not in _SANITIZABLE:
                return f"sanitize_corpus: {entity_type!r} is not sanitizable."
            etypes = (et,)

        blocks = []
        total_polluted = 0
        for et in etypes:
            res = _sanitize_table(storage, et, dry_run, limit)
            total_polluted += len(res["polluted"])
            blocks.append(_format_table_result(et.value, res, dry_run, et.value))
        header = (
            f"sanitize_corpus ({'dry run' if dry_run else 'applied'}): "
            f"{total_polluted} polluted across {len(etypes)} table(s).\n"
        )
        return header + "\n\n".join(blocks)

    @mcp.tool()
    def sanitize_knowledge(dry_run: bool = True, limit: int = 0) -> str:
        """Knowledge-only alias of sanitize_corpus (issue #142). Prefer
        sanitize_corpus, which also sweeps the negative and error tables.

        Re-splits knowledge summaries that leaked a serialized-entry blob into a
        clean summary + detail. dry_run True (default) reports only; False writes
        through update_knowledge. limit caps rows updated (0 = no cap)."""
        tracker.record_call("sanitize_knowledge")
        res = _sanitize_table(storage, EntityType.KNOWLEDGE, dry_run, limit)
        return _format_table_result("knowledge", res, dry_run, "knowledge")

    @mcp.tool()
    def get_entry(
        entity_type: EntityTypeLiteral,
        entry_id: int,
    ) -> str:
        """Point read of one entry by (entity_type, id) — read-only, same
        rendered shape as a single `scroll_entries` block, or NOT_FOUND.

        entity_type: one of knowledge, negative, error, rule. Required and
            never inferred — knowledge and rule id spaces overlap.
        entry_id: the id to fetch.

        Use this to confirm a target id's current content immediately before a
        mutating call (`supersede_rule`, `supersede_knowledge`, `link_knowledge`,
        `recall_entry`) — the guard whose absence has caused wrong-id supersedes
        and stray links. Cheaper than re-paging the corpus for a single id.
        Reaches superseded rows too (unlike search), so it doubles as
        an audit point-read.
        """
        tracker.record_call("get_entry")

        etype = EntityType(entity_type)
        row = storage.find_by_id(etype, entry_id)
        if row is None:
            return _with_nudge(
                f"NOT_FOUND: no {entity_type} with id={entry_id}.", tracker,
            )
        return _with_nudge(_render_entry(etype, row, _TEXT_FIELDS[etype]), tracker)

    @mcp.tool()
    def recall_entry(
        entity_type: EntityTypeLiteral,
        entry_id: int,
        reason: str = "",
        principal: str = "governance",
        chain: bool = False,
    ) -> str:
        """Recall one flagged entry by (entity_type, id): it leaves the store
        for the quarantine table, so no search or read returns it, and stays
        readable there (`list_quarantine`) until it is filed and erased.

        entity_type MUST be given explicitly and is never inferred: knowledge
        and rule id spaces overlap. chain: also recall every entry this one
        superseded, which is likely the same text in an earlier wording; the
        reply names that chain either way. Returns NOT_FOUND on a missing id,
        never a silent no-op. `restore_entry` undoes a recall that has not
        been erased.
        """
        tracker.record_call("recall_entry")
        etype = entity_type
        who = principal or "governance"
        postgres = getattr(storage.identity, "kind", None) == "postgres"

        def audit(i: int) -> None:
            if postgres:  # recall_log is a Postgres-only table
                with storage._conn.cursor() as cur:
                    cur.execute(
                        "INSERT INTO recall_log (claim_id, entity_type, principal, reason) "
                        "VALUES (%s, %s, %s, %s)", (i, etype, who, reason or None))

        try:
            state, moved, older = recall(storage, etype, entry_id, by=who, reason=reason,
                                         chain=chain, audit=audit)
        except Exception as e:
            return _with_nudge(f"recall_entry failed: {type(e).__name__}: {e}", tracker)
        if state == "not_found":
            return _with_nudge(f"NOT_FOUND: no {entity_type} with id={entry_id}.", tracker)
        if state == "already":
            return _with_nudge(
                f"{entity_type} #{entry_id} is already in quarantine; nothing changed.", tracker)
        msg = (f"Recalled {', '.join(f'{entity_type} #{i}' for i in moved)}: moved to "
               f"quarantine by {who!r}. No read returns it now.")
        if older and not chain:
            msg += (f"\nIt superseded {', '.join(f'{entity_type} #{i}' for i in older)}, which "
                    f"may hold the same text. Recall those too with chain=True, or one by one.")
        return _with_nudge(msg, tracker)

    @mcp.tool()
    def list_quarantine(unfiled_only: bool = True, limit: int = 50) -> str:
        """Read the quarantine: recalled entries with their text, for the loop
        that files a fix for each. unfiled_only (default) leaves out entries
        already stamped with an issue. An erased entry shows its audit fields
        only."""
        tracker.record_call("list_quarantine")
        rows = storage.list_quarantine(unfiled_only=unfiled_only, limit=max(1, limit))
        if not rows:
            return _with_nudge("Quarantine: nothing" + (" unfiled." if unfiled_only else "."),
                               tracker)
        out = [f"Quarantine: {len(rows)} entr{'y' if len(rows) == 1 else 'ies'}"]
        for q in rows:
            out.append(
                f"\n{q.kind} #{q.id} | recalled {q.recalled_at} by {q.recalled_by} | "
                f"reason: {q.reason or '-'} | issue: {q.issue_ref or 'not filed'}")
            if q.entry is None:
                out.append(f"  (erased {q.erased_at})")
                continue
            e = q.entry
            for label, value in (("title", e.title), ("summary", e.summary), ("body", e.body),
                                 ("tags", e.tags), ("project", e.project)):
                if value:
                    out.append(f"  {label}: {value}")
            if e.facets:
                out.append(f"  facets: {json.dumps(e.facets, ensure_ascii=False, default=str)}")
        return _with_nudge("\n".join(out), tracker)

    @mcp.tool()
    def mark_quarantine_filed(
        entity_type: EntityTypeLiteral,
        entry_id: int,
        issue_ref: str,
        erase: bool = True,
    ) -> str:
        """Stamp a quarantined entry with the issue filed for it. erase
        (default) then drops its text for good and keeps only who recalled it,
        when, why and the issue; pass erase=False to keep the text, which
        leaves it restorable."""
        tracker.record_call("mark_quarantine_filed")
        try:
            q = storage.mark_quarantine_filed(entity_type, entry_id, issue_ref, erase=erase)
        except Exception as e:
            return _with_nudge(f"mark_quarantine_filed failed: {type(e).__name__}: {e}", tracker)
        if q is None:
            return _with_nudge(
                f"NOT_FOUND: {entity_type} #{entry_id} is not in quarantine.", tracker)
        return _with_nudge(
            f"Filed {entity_type} #{entry_id} as {issue_ref}."
            + (" Its text is erased." if q.entry is None else " Its text is kept."), tracker)

    @mcp.tool()
    def restore_entry(entity_type: EntityTypeLiteral, entry_id: int) -> str:
        """Undo a recall: put a quarantined entry back under its old id, with
        the relations and supersede pointers whose other end still exists.
        Refused once the entry has been erased."""
        tracker.record_call("restore_entry")
        try:
            e = storage.restore_quarantined(entity_type, entry_id)
        except ValueError as err:
            return _with_nudge(f"Not restored: {err}.", tracker)
        except Exception as err:
            return _with_nudge(f"restore_entry failed: {type(err).__name__}: {err}", tracker)
        if e is None:
            return _with_nudge(
                f"NOT_FOUND: {entity_type} #{entry_id} is not in quarantine.", tracker)
        if policy_for(entity_type).governed:
            storage.insert_rule_event(entry_id, "restored", "governance", note="from quarantine")
        return _with_nudge(f"Restored {entity_type} #{entry_id} from quarantine.", tracker)

    @mcp.tool()
    def recall_events(
        after_id: int = 0,
        limit: int = 100,
        since: str = "",
    ) -> str:
        """Paged, read-only read of the recall audit trail (postgres backend
        only) — the consumable counterpart to `recall_entry`, so a client can
        learn from what was recalled and why without a direct SELECT on the
        recall_log table.

        after_id: keyset cursor over the recall-event id — pass the last id
            from the previous page (0 starts at the beginning).
        limit: max events this page; capped by MCM_SCROLL_PAGE_MAX (default
            100). The client pages by cursor.
        since: optional ISO-8601 timestamp; only events at/after it are
            returned (e.g. "2026-08-01" or "2026-08-01T12:00:00Z").

        Each event carries {id, entity_type, entity_id, principal, reason,
        recalled_at}. No content field — recalled content is gone from the
        engine by design; a consumer needing the original text keeps its own
        snapshot. Same rendered-text + cursor-footer shape as `scroll_entries`.
        """
        tracker.record_call("recall_events")

        if getattr(storage.identity, "kind", None) != "postgres":
            return _with_nudge(
                "recall_events requires the postgres storage backend.", tracker,
            )

        cap = _scroll_page_max()
        n = limit if limit > 0 else _DEFAULT_SCROLL_PAGE_MAX
        n = min(n, cap)

        since_clause = ""
        params: list = [after_id]
        if since:
            since_clause = "AND recalled_at >= %s::timestamptz "
            params.append(since)
        params.append(n)

        try:
            with storage.transaction():
                conn = storage._conn
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT id, entity_type, claim_id, principal, reason, "
                        "recalled_at FROM recall_log "
                        "WHERE id > %s " + since_clause +
                        "ORDER BY id LIMIT %s",
                        tuple(params),
                    )
                    rows = cur.fetchall()
        except Exception as e:
            return _with_nudge(
                f"recall_events failed: {type(e).__name__}: {e}", tracker,
            )

        if not rows:
            tail = f" at/after {since}" if since else ""
            return _with_nudge(
                f"No recall events with id > {after_id}{tail}. "
                f"End of recall log.",
                tracker,
            )

        def _cell(r, key, idx):
            return r[key] if hasattr(r, "keys") else r[idx]

        blocks = []
        for r in rows:
            rid = _cell(r, "id", 0)
            etype = _cell(r, "entity_type", 1)
            claim_id = _cell(r, "claim_id", 2)
            principal = _cell(r, "principal", 3)
            reason = _cell(r, "reason", 4)
            recalled_at = _cell(r, "recalled_at", 5)
            meta = [f"principal={principal}", f"recalled={recalled_at}"]
            if reason:
                meta.append(f"reason={reason}")
            blocks.append(
                f"#{rid} [recall] {etype} #{claim_id}\n  " + " | ".join(meta)
            )

        last_id = _cell(rows[-1], "id", 0)
        more = len(rows) == n
        footer = (
            f"--- page: {len(rows)} recall event"
            f"{'' if len(rows) == 1 else 's'}"
            f" (cap {cap}). next: recall_events(after_id={last_id})"
            f"{'' if more else ' — likely last page'}"
        )
        return _with_nudge("\n\n".join(blocks) + "\n\n" + footer, tracker)

    def _headline(row, fields: tuple[str, ...]) -> str:
        return str(getattr(row, fields[0], "") or "")

    @mcp.tool()
    def find_duplicate_entries(
        entity_type: EntityTypeLiteral,
        threshold: float = 0.9,
    ) -> str:
        """Surface NEAR-DUPLICATE entries of one type for review — the
        knowledge/negative/error counterpart to `find_duplicate_rules` (#113).
        Deterministic MinHash/LSH over each live entry's substantive text,
        embedding-free. READ-ONLY — never merges, supersedes, or deletes; a
        human or agent decides what (if anything) to reconcile (for knowledge,
        via `supersede_knowledge`).

        entity_type: one of knowledge, negative, error, rule.
        threshold: Jaccard similarity at/above which two entries cluster
            (default 0.9). Lower to catch looser paraphrases.
        """
        tracker.record_call("find_duplicate_entries")
        from ..dedup import find_near_duplicates

        etype = EntityType(entity_type)
        fields = _TEXT_FIELDS[etype]
        heads: dict[int, str] = {}
        items: list[tuple[int, str]] = []
        for row in storage.iter_entries(etype):
            if _is_hidden(row):
                continue
            heads[row.id] = _headline(row, fields)
            items.append((row.id, _entry_text(row, fields)))

        clusters = find_near_duplicates(items, threshold=threshold)
        if not clusters:
            return _with_nudge(
                f"No near-duplicate {entity_type} entries found.", tracker,
            )
        lines = [
            f"Found {len(clusters)} near-duplicate {entity_type} cluster(s) "
            f"(threshold={threshold}):"
        ]
        for i, cluster in enumerate(clusters, 1):
            lines.append(f"  cluster {i}:")
            for eid in cluster:
                lines.append(f"    #{eid} {heads.get(eid, '')}")
        return _with_nudge("\n".join(lines), tracker)

    @mcp.tool()
    def find_conflicting_entries(
        entity_type: EntityTypeLiteral,
        topic_threshold: float = 0.5,
        body_threshold: float = 0.4,
    ) -> str:
        """Surface CONFLICT candidates of one type — entries whose headline is
        TOPICALLY similar but whose bodies DIVERGE ("same subject, opposite
        story"), the inverse of a near-duplicate and the multi-type counterpart
        to `find_conflicting_rules` (#113). Deterministic, embedding-free.
        READ-ONLY — never supersedes/merges; a human or agent decides.

        entity_type: one of knowledge, negative, error, rule.
        topic_threshold: headline similarity at/above which two entries are the
            "same subject" (default 0.5).
        body_threshold: body similarity at/below which the claims are taken to
            diverge (default 0.4).
        """
        tracker.record_call("find_conflicting_entries")
        from ..dedup import find_conflicts

        etype = EntityType(entity_type)
        fields = _TEXT_FIELDS[etype]
        heads: dict[int, str] = {}
        items: list[tuple[int, str, str]] = []
        for row in storage.iter_entries(etype):
            if _is_hidden(row):
                continue
            heads[row.id] = _headline(row, fields)
            topic, body = _topic_body(row, fields)
            items.append((row.id, topic, body))

        pairs = find_conflicts(items, topic_threshold=topic_threshold,
                               body_threshold=body_threshold)
        if not pairs:
            return _with_nudge(
                f"No conflicting {entity_type} entries found.", tracker,
            )
        lines = [
            f"Found {len(pairs)} {entity_type} conflict candidate(s) "
            f"(topic>={topic_threshold}, body<={body_threshold}):"
        ]
        for a, b, label in pairs:
            lines.append(
                f"  [{label}] #{a} '{heads.get(a, '')}'  <->  "
                f"#{b} '{heads.get(b, '')}'"
            )
        lines.append("  Review; reconcile via supersede_knowledge / recall_entry "
                     "as appropriate.")
        return _with_nudge("\n".join(lines), tracker)

    return scroll_entries
