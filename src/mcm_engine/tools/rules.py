"""Rule tools. The database is the only store; no tool touches a rule file."""
from __future__ import annotations

import json
import os
import time

from dataclasses import replace
from typing import Literal

from mcp.server.fastmcp import FastMCP

from ..backends import EntityType, EntityTypeLiteral, RuleRow, parse_valid_until
from ..hierarchy import KindLiteral, ScopeLiteral
from ..db import log
from ..entries import same_text
from ..hashing import compute_content_hash
from .. import triggers
from ..policies import hidden, promote_body, read_entry
from ..principal import resolve_actor
from ..sanitize import TRIMMED_NOTE, clean_entry, scan_injection, wrap_untrusted
from ..tracker import SessionTracker
from ..wiring import coerce_context
from .search import _project_match

__all__ = ["register_rules_tools"]


def _revise_rule(storage, existing, *, keywords: str, content: str, category: str,
                 file_path: str, who: str, source_repo: str = "", source_ref: str = "",
                 source_commit: str = "", project: str = ""):
    """A changed re-add of an existing title is a new rule that supersedes it
    (#231). Returns the new id, or None when nothing would change. No body
    given keeps the stored body."""
    changed = replace(
        existing, keywords=keywords,
        description=(content[:500] if content else existing.description),
        category=category or existing.category,
        project=project or existing.project,
        file_path=file_path or existing.file_path,
        content=content or existing.content,
        content_hash=compute_content_hash(content) if content else existing.content_hash)
    if same_text(changed, existing):
        return None
    changed = replace(changed, created_by=who, updated_by=who)
    with storage.transaction():
        new_id = storage.revise(EntityType.RULE, existing.id, changed, actor=who)
        storage.insert_rule_event(
            new_id, "created", who, content_hash=changed.content_hash,
            source_repo=source_repo or None, source_ref=source_ref or None,
            source_commit=source_commit or None, note=f"revises #{existing.id}")
    return new_id


def _is_active_rule(row) -> bool:
    return not getattr(row, "archived", False) and getattr(row, "status", "active") != "superseded"


def _with_nudge(result: str, tracker: SessionTracker, topic: str | None = None) -> str:
    nudge = tracker.get_nudge(topic)
    if nudge:
        return f"{result}\n\n---\n{nudge}"
    return result


# --- import_rules (bulk, pod-native) helpers -----------------------------


class _BatchAbort(Exception):
    """Raised inside the import transaction to force a rollback while carrying
    the per-rule status back to the caller (the on_duplicate=error path)."""

    def __init__(self, message: str, results: list[dict]):
        super().__init__(message)
        self.results = results


def _batch_reject(message: str, rules: object) -> dict:
    """A pre-DB validation failure: reject the whole batch, write nothing."""
    n = len(rules) if isinstance(rules, list) else 0
    return {"error": message, "total": n, "created": 0, "updated": 0,
            "skipped": 0, "errors": 0, "rules": []}


def _tally(results: list[dict]) -> dict:
    counts = {"created": 0, "updated": 0, "skipped": 0, "errors": 0}
    for r in results:
        status = r.get("status")
        if status == "error":
            counts["errors"] += 1
        elif status in counts:
            counts[status] += 1
    return {"total": len(results), **counts}


def _apply_import_batch(
    storage,
    items: list[dict],
    who: str,
    on_duplicate: str,
    src_repo: str,
    src_ref: str,
    src_commit: str,
) -> list[dict]:
    """Per-row create/update/skip against title collisions, mirroring
    add_rule's semantics. Runs inside storage.transaction() so the whole
    batch (rows AND their events) commits or rolls back as one unit.

    Dedup is read-then-write via find_rule_by_title — there is no UNIQUE
    constraint on rules.title to hang an ON CONFLICT on (see issue #14).
    """
    # error mode: verify no collision BEFORE any write, so an abort leaves the
    # DB untouched and reports honest per-rule status.
    if on_duplicate == "error":
        collisions = {
            it["title"] for it in items
            if storage.find_rule_by_title(it["title"]) is not None
        }
        if collisions:
            results = [
                {"title": it["title"], "status": "error",
                 "error": "rule already exists"}
                if it["title"] in collisions else
                {"title": it["title"], "status": "skipped",
                 "error": "batch aborted: duplicate title(s) present"}
                for it in items
            ]
            raise _BatchAbort(
                f"on_duplicate=error: {len(collisions)} title(s) already exist: "
                f"{', '.join(sorted(collisions))}",
                results,
            )

    results: list[dict] = []
    for it in items:
        title = it["title"]
        content = it["content"]
        content_hash = compute_content_hash(content)
        existing = storage.find_rule_by_title(title)

        if existing is not None:
            if on_duplicate == "skip":
                results.append({"title": title, "status": "skipped",
                                "rule_id": existing.id})
                continue
            # on_duplicate == "update" (error mode already aborted above)
            new_id = _revise_rule(
                storage, existing, keywords=it["keywords"], content=content,
                category=it["category"], file_path=it["file_path"], who=who,
                source_repo=src_repo, source_ref=src_ref, source_commit=src_commit,
                project=it["project"])
            if new_id is None:
                results.append({"title": title, "status": "skipped",
                                "rule_id": existing.id})
            else:
                results.append({"title": title, "status": "updated",
                                "rule_id": new_id, "supersedes": existing.id})
            continue

        rule_id = storage.insert_rule(RuleRow(
            id=0,
            title=title,
            keywords=it["keywords"],
            file_path=it["file_path"] or None,
            description=content[:500],
            category=it["category"] or None,
            content_hash=content_hash,
            content=content,
            created_by=who,
            updated_by=who,
            project=it["project"] or None,
        ))
        storage.insert_rule_event(
            rule_id, "created", who,
            content_hash=content_hash,
            source_repo=src_repo or None,
            source_ref=src_ref or None,
            source_commit=src_commit or None,
        )
        results.append({"title": title, "status": "created", "rule_id": rule_id})

    return results


_DEFAULT_SIFT_MAX_SPANS = 25


def _sift_max_spans() -> int:
    """Per-call span ceiling for sift_candidates (issue #76). Env-tunable via
    MCM_SIFT_MAX_SPANS; falls back to the default on a missing/invalid value."""
    try:
        v = int(os.environ.get("MCM_SIFT_MAX_SPANS", "") or _DEFAULT_SIFT_MAX_SPANS)
        return v if v > 0 else _DEFAULT_SIFT_MAX_SPANS
    except ValueError:
        return _DEFAULT_SIFT_MAX_SPANS


_DEFAULT_EXPORT_PAGE_MAX = 200


def _export_page_max() -> int:
    """Per-call rule ceiling for export_rules (issue #78). Env-tunable via
    MCM_EXPORT_PAGE_MAX; a requested limit above this is clamped, not refused,
    so a client that pages always makes progress."""
    try:
        v = int(os.environ.get("MCM_EXPORT_PAGE_MAX", "") or _DEFAULT_EXPORT_PAGE_MAX)
        return v if v > 0 else _DEFAULT_EXPORT_PAGE_MAX
    except ValueError:
        return _DEFAULT_EXPORT_PAGE_MAX


def _active_conflict_items(storage):
    """(items, titles, importances) over ACTIVE rules for conflict detection
    (issue #32). items = [(id, topic=title+keywords, body=content)];
    importances = {id: importance} for the #64 tiebreak."""
    items = []
    titles = {}
    importances = {}
    for row in storage.iter_entries(EntityType.RULE):
        if getattr(row, "archived", False):
            continue
        if getattr(row, "status", "active") == "superseded":
            continue
        titles[row.id] = row.title
        importances[row.id] = getattr(row, "importance", 0) or 0
        items.append((row.id, f"{row.title} {row.keywords or ''}", row.content or ""))
    return items, titles, importances


def _conflict_note_for(storage, new_id):
    """Non-blocking add_rule note when the just-added rule conflicts with an
    existing active rule (issue #32) — topically similar but body-divergent.
    Surfacing only: never supersedes, no LLM."""
    from ..dedup import find_conflicts

    items, titles, _importances = _active_conflict_items(storage)
    pairs = find_conflicts(items, only=new_id)
    conflicting: dict = {}
    for a, b, label in pairs:
        if new_id == a:
            conflicting[b] = label
        elif new_id == b:
            conflicting[a] = label
    if not conflicting:
        return ""
    parts = "; ".join(
        f"#{cid} '{titles.get(cid, '')}' ({conflicting[cid]})"
        for cid in sorted(conflicting)
    )
    return f"\n  ⚠ may conflict with {parts} — consider supersede_rule"


def register_rules_tools(
    mcp: FastMCP,
    ctx_or_db,
    tracker: SessionTracker,
    project_name: str,
) -> None:
    """Register add_rule, read_rule, promote_to_rule, sync_rules,
    reinforce_rule, import_rules, restore_rule tools.

    Accepts a Context or a raw KnowledgeDB for backward compat.
    """
    ctx = coerce_context(ctx_or_db)
    storage = ctx.storage
    counters = ctx.counters

    @mcp.tool()
    def add_rule(
        title: str,
        keywords: str,
        content: str = "",
        category: str = "",
        file_path: str = "",
        actor: str = "",
        source_repo: str = "",
        source_ref: str = "",
        source_commit: str = "",
        source_classification: str = "",
        project: str = "",
    ) -> str:
        """Store a rule. The body goes in `content`; `file_path` is an optional
        label that `read_rule` accepts, never a file that is read. `actor` (falling back to MCM_ACTOR,
        then the transport principal, then 'nobody') is recorded as the
        author on the row and in the rule_events audit log (issue #10).

        project: optional; empty means every project. Titles are global: the same title again supersedes the rule whatever its project.

        source_classification: optional source-assigned data-classification
        label on the row. Carried, not interpreted."""
        tracker.record_call("add_rule", topic=title)
        tracker.record_store()
        cleaned = clean_entry(EntityType.RULE, {
            "title": title, "content": content, "keywords": keywords, "category": category})
        trimmed = TRIMMED_NOTE if cleaned else ""
        title = cleaned.get("title", title)
        content = cleaned.get("content", content)
        keywords = cleaned.get("keywords", keywords)
        category = cleaned.get("category", category)
        who = resolve_actor(actor)

        existing = storage.find_rule_by_title(title)
        if existing is not None:
            new_id = _revise_rule(
                storage, existing, keywords=keywords, content=content, category=category,
                file_path=file_path, who=who, source_repo=source_repo, source_ref=source_ref,
                source_commit=source_commit, project=project)
            if new_id is None:
                return _with_nudge(
                    f"Unchanged rule: {title} (id=#{existing.id}){trimmed}", tracker, title)
            return _with_nudge(
                f"Rule revised: {title} (#{new_id} supersedes #{existing.id}){trimmed}",
                tracker, title,
            )

        if file_path and not content:
            return _with_nudge(
                f"Rule not added: no content. Rule files are no longer read "
                f"(#233); pass the body in `content` ('{file_path}' is kept "
                f"only as a label).", tracker)
        content_hash = compute_content_hash(content) if content else None

        description = content[:500] if content else ""
        with storage.transaction():
            rule_id = storage.insert_rule(RuleRow(
                id=0,
                title=title,
                keywords=keywords,
                file_path=file_path or None,
                description=description or None,
                category=category or None,
                content_hash=content_hash,
                content=content or None,
                created_by=who,
                updated_by=who,
                source_classification=source_classification or None,
                project=project or None,
            ))
            storage.insert_rule_event(
                rule_id, "created", who,
                content_hash=content_hash,
                source_repo=source_repo or None,
                source_ref=source_ref or None,
                source_commit=source_commit or None,
            )

        conflict_note = _conflict_note_for(storage, rule_id)

        msg = f"Rule added: {title}{trimmed}"
        if conflict_note:
            msg += conflict_note
        markers = scan_injection(f"{title}\n{content}")
        if markers:
            msg += (f"\n  ⚠ possible injection markers ({', '.join(markers)}) "
                    "— stored but flagged for review")
        try:  # #37: storing a rule cost tokens.
            storage.record_token_event("spent", max(1, len(content or "") // 4))
        except Exception:
            pass
        return _with_nudge(msg, tracker, title)

    @mcp.tool()
    def import_rules(
        rules: list[dict],
        actor: str = "",
        source_repo: str = "",
        source_ref: str = "",
        source_commit: str = "",
        on_duplicate: Literal["update", "skip", "error"] = "update",
    ) -> dict:
        """Bulk-import rules in one call for filesystem-less deploys (a pod that
        can't see the rules/ tree); each rule carries its full `content`, nothing
        touches disk. Counts as one tracked call; the whole batch is one
        transaction, so a mid-batch failure writes nothing.

        Args:
            rules: list of {title, keywords, content, category?, file_path?, project?} dicts;
                title/keywords/content required and non-empty (file_path is
                provenance-only). actor/source_repo/source_ref/source_commit are
                shared across the batch and recorded on each rule_events row.

        Returns {total, created, updated, skipped, errors, rules:[{title, status,
        rule_id?/error?}]}. A validation failure rejects the batch with a
        top-level `error`.
        """
        tracker.record_call("import_rules", topic=f"{len(rules)} rules")
        tracker.record_store()

        if on_duplicate not in ("update", "skip", "error"):
            return _batch_reject(
                f"invalid on_duplicate {on_duplicate!r}; "
                "expected update|skip|error",
                rules,
            )
        if not rules:
            return {"total": 0, "created": 0, "updated": 0,
                    "skipped": 0, "errors": 0, "rules": []}

        # Validation pass — nothing touches the DB until this clears.
        items: list[dict] = []
        seen: set[str] = set()
        for i, r in enumerate(rules):
            if not isinstance(r, dict):
                return _batch_reject(f"rule at index {i} is not an object", rules)
            r = {**r, **clean_entry(EntityType.RULE, {
                k: r.get(k) for k in ("title", "content", "keywords", "category")})}
            title = (r.get("title") or "").strip()
            keywords = (r.get("keywords") or "").strip()
            content = r.get("content") or ""
            if not title:
                return _batch_reject(f"rule at index {i} missing title", rules)
            if not keywords:
                return _batch_reject(f"rule {title!r} missing keywords", rules)
            if not content:
                return _batch_reject(f"rule {title!r} missing content", rules)
            if title in seen:
                return _batch_reject(
                    f"duplicate title within batch: {title!r}", rules)
            seen.add(title)
            items.append({
                "title": title,
                "keywords": keywords,
                "content": content,
                "category": (r.get("category") or "").strip(),
                "file_path": (r.get("file_path") or "").strip(),
                "project": (r.get("project") or "").strip(),
            })

        who = resolve_actor(actor)

        # One atomic transaction spanning every row AND its events.
        try:
            with storage.transaction():
                results = _apply_import_batch(
                    storage, items, who, on_duplicate,
                    source_repo, source_ref, source_commit,
                )
        except _BatchAbort as abort:
            # on_duplicate=error with collisions — nothing was written.
            return {"error": str(abort), **_tally(abort.results),
                    "rules": abort.results}
        except Exception as e:  # defensive: transaction already rolled back
            log(f"import_rules rolled back on error: {e}")
            return {
                "error": f"import failed, rolled back: {e}",
                "total": len(items), "created": 0, "updated": 0,
                "skipped": 0, "errors": len(items),
                "rules": [{"title": it["title"], "status": "error",
                           "error": str(e)} for it in items],
            }

        return {**_tally(results), "rules": results}

    @mcp.tool()
    def restore_rule(
        rule_ids: list[int] | None = None,
        all_archived: bool = False,
        actor: str = "",
    ) -> dict:
        """Un-archive soft-deleted rules. Archived rules are invisible to search
        but not deleted; use this to recover after an accidental orphan sweep or
        any soft-delete. Provide explicit `rule_ids`, or `all_archived=True` to
        restore every archived rule. Emits a `restored` event per rule.

        Returns {restored: <count>, rule_ids: [<restored ids>]}.
        """
        tracker.record_call("restore_rule")
        who = resolve_actor(actor)

        targets: list[int] = []
        if all_archived:
            targets.extend(r.id for r in storage.list_archived_rules())
        if rule_ids:
            targets.extend(rule_ids)
        targets = sorted(set(targets))

        restored: list[int] = []
        with storage.transaction():
            for rid in targets:
                row = storage.find_by_id(EntityType.RULE, rid)
                if row is None or not row.archived:
                    continue
                storage.restore_rule(rid)
                storage.insert_rule_event(rid, "restored", who)
                restored.append(rid)
        return {"restored": len(restored), "rule_ids": restored}

    @mcp.tool()
    def read_rule(file_path: str) -> str:
        """Read a rule's stored body by the `file_path` label it was added
        with. For a rule without one, use get_entry('rule', <id>)."""
        tracker.record_call("read_rule", topic=file_path)
        row = storage.find_rule_by_file_path(file_path)
        if row is None or not row.content:
            return _with_nudge(
                f"Rule not found: {file_path}. Rules live in the database; "
                f"use search, then get_entry('rule', <id>).", tracker)
        counters.increment(EntityType.RULE, row.id, "hit_count")
        counters.increment(EntityType.RULE, row.id, "last_hit_at")
        try:  # #37: reading a stored rule saved re-deriving it.
            storage.record_token_event("saved", max(1, len(row.content) // 4))
        except Exception:
            pass
        # #34: stored content is delimited as untrusted data at read time.
        return _with_nudge(wrap_untrusted(row.content), tracker, file_path)

    @mcp.tool()
    def list_rules(
        include_archived: bool = False, min_importance: int = 0, limit: int = 100,
    ) -> str:
        """List rules with their hierarchy axes (importance/scope/kind) and the
        derived signals (hits, reinforcement, correctness). Ordered
        importance-first so the highest-binding rules — and any tier inflation —
        surface at the top (issue #64). `min_importance` filters to a tier and
        up (2 = invariants only); `limit` caps the output."""
        tracker.record_call("list_rules")
        rows = storage.list_rules(
            include_archived=include_archived,
            min_importance=min_importance,
            limit=limit or None,
        )
        if not rows:
            return _with_nudge("(no rules)", tracker)
        lines = [
            "# rules — id | importance | scope | kind | category | hits | "
            "reinf | correct/incorrect | status | title"
        ]
        for r in rows:
            lines.append(
                f"#{r.id} | imp={r.importance} | {r.scope} | {r.kind} | "
                f"{r.category or '-'} | h={r.hit_count} | rf={r.reinforcement_count} | "
                f"{r.correct_count}/{r.incorrect_count} | {r.status} | {r.title}"
            )
        return _with_nudge("\n".join(lines), tracker)

    @mcp.tool()
    def set_rule_metadata(
        rule_id: int, importance: int = -1,
        scope: ScopeLiteral | None = None, kind: KindLiteral | None = None,
        category: str = "", valid_until: str = "", actor: str = "",
    ) -> str:
        """Tune a rule's hierarchy axes: importance (0..2, 2=invariant), scope,
        kind, category (free text). Only arguments you pass change; omit a field
        (or leave importance at -1) to skip it. Emits an audited 'metadata'
        event; actor falls back to MCM_ACTOR / transport principal / 'nobody'.

        valid_until: optional ISO date/datetime to forward-date the rule's
        expiry — after it passes, search tags the rule [EXPIRED] and sinks its
        rank (distinct from supersession, which hides it). Omit to leave as-is."""
        tracker.record_call("set_rule_metadata", topic=str(rule_id))
        tracker.record_store()
        who = resolve_actor(actor)
        try:
            valid_until_dt = parse_valid_until(valid_until)
        except ValueError:
            return _with_nudge(
                f"set_rule_metadata rejected: valid_until '{valid_until}' is not "
                f"an ISO date/datetime (e.g. 2026-12-31).", tracker)
        try:
            updated = storage.set_rule_metadata(
                rule_id,
                importance=(None if importance < 0 else importance),
                scope=(scope or None),
                kind=(kind or None),
                category=(category or None),
                valid_until=valid_until_dt,
                actor=who,
            )
        except ValueError as e:
            return _with_nudge(f"set_rule_metadata rejected: {e}", tracker)
        if updated is None:
            return _with_nudge(f"rule not found: #{rule_id}", tracker)
        return _with_nudge(
            f"rule #{rule_id} updated: importance={updated.importance}, "
            f"scope={updated.scope}, kind={updated.kind}, "
            f"category={updated.category or '-'}",
            tracker,
        )

    @mcp.tool()
    def promote_to_rule(
        source_type: Literal["knowledge", "negative", "error"],
        source_id: int,
        title: str,
        category: str = "",
        keywords: str = "",
        actor: str = "",
    ) -> str:
        """Promote a DB entry (knowledge, negative, or error) to a rule."""
        tracker.record_call("promote_to_rule", topic=title)
        who = resolve_actor(actor)

        try:
            etype = EntityType(source_type)
        except ValueError:
            return _with_nudge(
                f"Invalid source_type '{source_type}'. Use 'knowledge', 'negative', or 'error'.",
                tracker,
            )

        e = read_entry(storage, etype, source_id)
        if e is None:
            label = source_type.capitalize() if source_type != "negative" else "Negative knowledge"
            return _with_nudge(f"{label} entry {source_id} not found.", tracker)

        content, default_keywords, default_category = promote_body(e)
        if not keywords:
            keywords = default_keywords
        if not category and default_category:
            category = default_category

        result = add_rule(
            title=title,
            keywords=keywords,
            content=content,
            category=category,
            actor=who,
            project=e.project or "",
        )
        # add_rule already emitted `created`; add the `promoted` event so
        # the audit trail records the DB origin.
        promoted = storage.find_rule_by_title(title)
        if promoted is not None:
            storage.insert_rule_event(
                promoted.id, "promoted", who,
                note=f"{source_type}:{source_id}",
            )
        return result

    @mcp.tool()
    def sync_rules(
        actor: str = "",
        source_repo: str = "",
        source_ref: str = "",
        source_commit: str = "",
        force: bool = False,
    ) -> str:
        """Removed (#233). Rule files are no longer synced; the database is the
        only store. Always refuses and changes nothing."""
        tracker.record_call("sync_rules")
        return _with_nudge(
            "sync_rules was removed (#233): rule files are no longer read. "
            "Nothing changed. Store a rule with add_rule (body in `content`), "
            "or load many with import_rules.", tracker)

    @mcp.tool()
    def reinforce_rule(rule_id: int, actor: str = "") -> str:
        """Deliberately reinforce a rule — signals 'still correct'. Also the
        upgrade path for a rule first imported by 'nobody': a named actor's
        reinforcement gives the row a signed-off event even though
        created_by stays unchanged (issue #10)."""
        tracker.record_call("reinforce_rule")
        who = resolve_actor(actor)
        row = storage.find_by_id(EntityType.RULE, rule_id)
        if row is None:
            return _with_nudge(f"Rule {rule_id} not found.", tracker)

        counters.increment(EntityType.RULE, rule_id, "reinforcement_count")
        counters.increment(EntityType.RULE, rule_id, "last_hit_at")
        storage.insert_rule_event(rule_id, "reinforced", who)
        snap = counters.get(EntityType.RULE, rule_id)
        count = snap.get("reinforcement_count", 0)
        return _with_nudge(
            f"Reinforced: {row.title} (reinforcement_count={count})", tracker,
        )

    @mcp.tool()
    def find_duplicate_rules(threshold: float = 0.9) -> str:
        """Surface NEAR-DUPLICATE rules for review (issue #30). Deterministic
        MinHash/LSH over each active rule's title+keywords+content;
        embedding-free. READ-ONLY — never merges, supersedes, or deletes; a
        human/agent decides what (if anything) to reconcile."""
        tracker.record_call("find_duplicate_rules")
        from ..dedup import find_near_duplicates

        titles: dict[int, str] = {}
        items: list[tuple[int, str]] = []
        for row in storage.iter_entries(EntityType.RULE):
            if getattr(row, "archived", False):
                continue
            if getattr(row, "status", "active") == "superseded":
                continue
            titles[row.id] = row.title
            items.append(
                (row.id, f"{row.title} {row.keywords or ''} {row.content or ''}")
            )

        clusters = find_near_duplicates(items, threshold=threshold)
        if not clusters:
            return _with_nudge("No near-duplicate rules found.", tracker)
        lines = [
            f"Found {len(clusters)} near-duplicate cluster(s) (threshold={threshold}):"
        ]
        for i, cluster in enumerate(clusters, 1):
            lines.append(f"  cluster {i}:")
            for rid in cluster:
                lines.append(f"    #{rid} {titles.get(rid, '')}")
        return _with_nudge("\n".join(lines), tracker)

    @mcp.tool()
    def sift_candidates(candidates: list[dict], strict: bool = True) -> str:
        """Server-side tail of the remote ingest funnel: band each extracted span
        against the live rule corpus (MinHash) and return net-new survivors —
        NOVEL (nothing close exists) and REFINE (same subject as an existing rule,
        body diverges; names the existing rule id). Read-only: nothing is written;
        the agent decides per survivor via add_rule (NOVEL) or supersede_rule /
        reinforce_rule (REFINE).

        candidates: [{"text": "<span>", "source_topic": "<path or symbol>"}, ...].
        strict (default True) keeps the tight normative-marker gate; False also
        admits descriptive-but-substantive spans (use when a downstream
        adjudicator is your precision stage). Cost is O(spans x rules); batch into
        small groups. Refuses more than MCM_SIFT_MAX_SPANS (default 25) per call."""
        tracker.record_call("sift_candidates")
        from ..ingest import rulesift

        raw = candidates or []
        cap = _sift_max_spans()
        if len(raw) > cap:
            return _with_nudge(
                f"sift_candidates: refused {len(raw)} spans — per-call cap is {cap}. "
                f"Batch into groups <= {cap} (the tool is idempotent, so call it "
                f"repeatedly), or raise MCM_SIFT_MAX_SPANS.", tracker)

        existing = rulesift.load_existing_rules(storage)
        spans = [
            ((c or {}).get("text", ""), (c or {}).get("source_topic", ""))
            for c in raw
        ]
        _t0 = time.perf_counter()
        survivors = rulesift.sift_spans(spans, existing, strict=strict)
        log(f"sift_candidates: spans={len(spans)} corpus={len(existing)} "
            f"strict={strict} survivors={len(survivors)} "
            f"elapsed={time.perf_counter() - _t0:.2f}s")
        if not survivors:
            return _with_nudge(
                f"sift_candidates: {len(spans)} span(s) in, 0 net-new "
                f"(all KNOWN or not rule-shaped).", tracker)

        existing_by_id = dict(existing)
        lines = [
            f"sift_candidates: {len(spans)} span(s) -> {len(survivors)} "
            f"net-new candidate(s):"
        ]
        for i, c in enumerate(survivors, 1):
            head = f"  === candidate {i}/{len(survivors)} [{c.band.value}]"
            if c.source_topic:
                head += f" from {c.source_topic}"
            lines.append(head + " ===")
            if c.band is rulesift.Band.REFINE and c.matched_rule_id:
                snippet = (existing_by_id.get(c.matched_rule_id, "") or "")[:200]
                lines.append(f"  refines rule #{c.matched_rule_id}: {snippet}")
            lines.append("  " + c.text.replace("\n", "\n  "))
        lines.append(
            "  Decide per candidate: add_rule (NOVEL) / "
            "supersede_rule|reinforce_rule (REFINE) / skip.")
        return _with_nudge("\n".join(lines), tracker)

    @mcp.tool()
    def export_rules(offset: int = 0, limit: int = 100) -> str:
        """Page the ACTIVE rule corpus WITH full bodies, for an MCP-native
        `.md` export (issue #78 — the export twin of the remote ingest funnel).
        Read-only.

        Returns a JSON object:
          {"rules": [{"id","title","keywords","category","content","status","project"}],
           "offset", "limit", "returned", "total", "has_more"}
        ordered by id. Archived and superseded rules are skipped . `limit` is clamped to MCM_EXPORT_PAGE_MAX (default
        200), never refused — total transfer is O(rules), so the client MUST
        page with the returned `offset`+`returned` until `has_more` is false."""
        tracker.record_call("export_rules")

        cap = _export_page_max()
        eff_limit = max(1, min(int(limit or 0) or cap, cap))
        off = max(0, int(offset or 0))

        active = [
            r for r in storage.iter_entries(EntityType.RULE) if _is_active_rule(r)
        ]
        active.sort(key=lambda r: r.id)
        page = active[off:off + eff_limit]
        payload = {
            "rules": [
                {
                    "id": r.id,
                    "title": r.title,
                    "keywords": r.keywords,
                    "category": r.category or "",
                    "content": r.content or "",
                    "status": getattr(r, "status", "active"),
                    "project": r.project or "",
                }
                for r in page
            ],
            "offset": off,
            "limit": eff_limit,
            "returned": len(page),
            "total": len(active),
            "has_more": off + len(page) < len(active),
        }
        # Raw JSON, NOT _with_nudge: the client json.loads() this, and a nudge
        # appended to the string would make the page unparseable.
        return json.dumps(payload)

    @mcp.tool()
    def list_triggers(project: str = "") -> str:
        """Hook rows carried by live rules as `mcm-trigger` blocks, for the hook to fetch. Read-only, JSON: {"version", "rows", "programs", "define"}."""
        tracker.record_call("list_triggers")
        newest: dict[str, tuple[int, str]] = {}
        for e in storage.iter_entries_unified(EntityType.RULE.value):
            if hidden(e, include_archived=False) or (project and not _project_match(e.project, project)):
                continue
            if e.title not in newest or e.id > newest[e.title][0]:
                newest[e.title] = (e.id, e.body or "")
        # Raw JSON, as export_rules: the hook parses it.
        return json.dumps(triggers.document(newest.values()), ensure_ascii=False)

    @mcp.tool()
    def find_conflicting_rules(topic_threshold: float = 0.5,
                               body_threshold: float = 0.4) -> str:
        """Surface CONFLICT candidates (issue #32): active rules that are
        TOPICALLY similar (title+keywords) but whose BODIES diverge — "same
        subject, opposite story", the inverse of a near-duplicate. Deterministic,
        embedding-free. READ-ONLY — never supersedes/merges; a human or agent
        decides what (if anything) to supersede_rule."""
        tracker.record_call("find_conflicting_rules")
        from ..dedup import find_conflicts

        items, titles, importances = _active_conflict_items(storage)
        pairs = find_conflicts(items, topic_threshold=topic_threshold,
                               body_threshold=body_threshold)
        if not pairs:
            return _with_nudge("No conflicting rules found.", tracker)
        lines = [f"Found {len(pairs)} conflict candidate(s) "
                 f"(topic>={topic_threshold}, body<={body_threshold}):"]
        for a, b, label in pairs:
            ta, tb = titles.get(a, ""), titles.get(b, "")
            ia, ib = importances.get(a, 0), importances.get(b, 0)
            # #64 tiebreak: the higher-importance rule is the keeper; the lower
            # yields. Equal importance stays a human/agent call.
            if ia != ib:
                keep, yield_, ik, iy = (a, b, ia, ib) if ia > ib else (b, a, ib, ia)
                tk = titles.get(keep, "")
                ty = titles.get(yield_, "")
                lines.append(
                    f"  [{label}] #{keep} '{tk}' (importance {ik}) OVERRIDES "
                    f"#{yield_} '{ty}' (importance {iy}) — supersede #{yield_}"
                )
            else:
                lines.append(
                    f"  [{label}] #{a} '{ta}'  <->  #{b} '{tb}'  "
                    f"(equal importance {ia} — you decide)"
                )
        lines.append("  Review; if one supersedes the other, call supersede_rule.")
        return _with_nudge("\n".join(lines), tracker)

    @mcp.tool()
    def consolidation_report(max_age_days: int = 90) -> str:
        """Read-only KB-hygiene report (issue #31): near-duplicate merge
        candidates, topic-similar/body-divergent conflict candidates, and stale
        rules (unreinforced + aged + not recently hit). Surfacing only — mutates
        nothing; act via supersede_rule / archive / report_outcome."""
        tracker.record_call("consolidation_report")
        from ..consolidate import consolidation_report as _report
        from ..consolidate import format_report

        return _with_nudge(format_report(_report(storage, max_age_days=max_age_days)),
                           tracker)

    @mcp.tool()
    def report_outcome(
        rule_ids: list[int], passed: bool, actor: str = "",
        entity_type: EntityTypeLiteral = "rule",
    ) -> str:
        """Record whether acting on an entry actually worked: a correctness
        signal, separate from popularity (hit/reinforcement). Search shows it
        on the hit and ranks a net-failed entry lower.

        rule_ids: the ids, of the kind named by entity_type (default "rule";
            the name is kept from when only rules took outcomes).
        entity_type: knowledge, negative, error or rule. A fix recorded with
            report_error is an "error".

        A report whose actor is the entry's own author (rules record one) is
        self-certification: it is still logged but does NOT move the
        correctness counters; only an independent actor's report does."""
        tracker.record_call("report_outcome")
        who = resolve_actor(actor)
        results: list[str] = []
        for rid in rule_ids:
            e = storage.find_entry(entity_type, rid)
            if e is None:
                results.append(f"{rid}: not found")
                continue
            author = e.facets.get("created_by")
            is_self = bool(author) and who == author
            storage.record_outcome(rid, who, passed, count=not is_self, kind=entity_type)
            if is_self:
                results.append(f"{rid}: recorded (self-report by {who}, uncounted)")
            else:
                results.append(f"{rid}: {'passed' if passed else 'failed'} recorded")
        return _with_nudge("report_outcome — " + "; ".join(results), tracker)

    @mcp.tool()
    def supersede_rule(old_id: int, new_id: int, actor: str = "") -> str:
        """Mark old_id as superseded by new_id: soft-expire, never delete. A
        superseded rule drops out of default search but stays inspectable.
        Refuses a self-supersede (old==new) and superseding by an already-
        superseded rule, either of which would hide both rules with no live
        successor (issue #99); undo with unsupersede_rule."""
        tracker.record_call("supersede_rule")
        who = resolve_actor(actor)
        if old_id == new_id:
            return _with_nudge(
                f"Refused: a rule cannot supersede itself (old_id == new_id == "
                f"{old_id}). That would hide it with no successor.", tracker,
            )
        old = storage.find_by_id(EntityType.RULE, old_id)
        if old is None:
            return _with_nudge(f"Rule {old_id} not found.", tracker)
        if getattr(old, "status", "active") == "superseded":
            return _with_nudge(
                f"Rule {old_id} is already superseded by {old.superseded_by}; "
                f"nothing changed. Revive it with unsupersede_rule first to "
                f"point it at another rule.", tracker,
            )
        new = storage.find_by_id(EntityType.RULE, new_id)
        if new is None:
            return _with_nudge(f"Superseding rule {new_id} not found.", tracker)
        if getattr(new, "status", "active") == "superseded":
            return _with_nudge(
                f"Refused: rule {new_id} is itself superseded, so superseding "
                f"{old_id} by it would hide both with no live successor (a cycle). "
                f"Revive {new_id} with unsupersede_rule first, or supersede by a "
                f"live rule.", tracker,
            )
        if not storage.supersede_rule(old_id, new_id, who):
            return _with_nudge(
                f"Rule {old_id} is not active "
                f"(status={getattr(old, 'status', 'active')}); nothing changed.",
                tracker,
            )
        return _with_nudge(
            f"Superseded: {old.title} (now superseded_by={new_id})", tracker,
        )

    @mcp.tool()
    def unsupersede_rule(rule_id: int, actor: str = "") -> str:
        """Revive a superseded rule: clear its superseded state (status back to
        active, superseded_by / valid_until cleared) and emit an audited event.
        The inverse of supersede_rule, and the recovery path for an accidental or
        cyclic supersede (restore_rule only un-archives). Only acts on a rule
        currently 'superseded'. (issue #100)"""
        tracker.record_call("unsupersede_rule")
        who = resolve_actor(actor)
        row = storage.find_by_id(EntityType.RULE, rule_id)
        if row is None:
            return _with_nudge(f"Rule {rule_id} not found.", tracker)
        status = getattr(row, "status", "active")
        if status != "superseded":
            return _with_nudge(
                f"Rule {rule_id} is not superseded (status={status}); nothing to do.",
                tracker,
            )
        if not storage.unsupersede_rule(rule_id, who):
            return _with_nudge(
                f"Rule {rule_id} is not superseded; nothing to do.", tracker,
            )
        return _with_nudge(
            f"Unsuperseded: {row.title} (rule #{rule_id} back to active).", tracker,
        )
