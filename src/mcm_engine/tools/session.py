"""Session management tools — session_start, session_handoff, session_summary,
save_snapshot, get_resume_context.

Rewired in MCM2-02 (Phase 0): all SQL routes through SqliteStorage. Plugin
session callbacks still receive the raw db until MCM2-07 lands.
"""
from __future__ import annotations

import json
from typing import Any

from mcp.server.fastmcp import FastMCP

from .. import claims as _claims
from ..backends import EntityType, SessionRow, SnapshotRow
from ..db import KnowledgeDB
from ..principal import get_transport_principal
from ..tracker import SessionTracker
from ..wiring import Context, coerce_context


def _with_nudge(result: str, tracker: SessionTracker, topic: str | None = None) -> str:
    nudge = tracker.get_nudge(topic)
    if nudge:
        return f"{result}\n\n---\n{nudge}"
    return result


def _handoff_suggestions(storage, tracker: SessionTracker) -> str:
    """Build the end-of-session "before you go" section: concrete candidates
    for the relationship-building tools that aggregate nudges never surface.

    Non-blocking by design — these are suggestions, not a gate. Every query
    is best-effort: a storage backend that doesn't implement the candidate
    methods simply yields no suggestions (honest-capabilities contract).
    """
    lines: list[str] = []

    try:
        unlinked = storage.list_unlinked_knowledge(limit=5)
    except Exception:
        unlinked = []
    if unlinked:
        lines.append(
            "Unlinked knowledge — connect related items with `link_knowledge`:"
        )
        for r in unlinked:
            lines.append(f"  #{r.id} [{r.kind}] {r.topic}")

    try:
        promotable = storage.list_promotable_knowledge(min_hits=5, limit=3)
    except Exception:
        promotable = []
    if promotable:
        lines.append(
            "Frequently-hit knowledge — consider `promote_to_rule`:"
        )
        for r in promotable:
            lines.append(f"  #{r.id} [{r.hit_count} hits] {r.topic}")

    if not lines:
        return ""
    lines.append(
        "Act on any that apply, or skip with 'nothing applicable' — these are "
        "suggestions, not blockers."
    )
    return "\n".join(lines)


_ENTITY_BY_NAME = {
    "knowledge": (EntityType.KNOWLEDGE, "Total knowledge"),
    "negative_knowledge": (EntityType.NEGATIVE, "Negative knowledge"),
    "errors": (EntityType.ERROR, "Errors logged"),
}

_PINNED_LABELS = [
    (EntityType.KNOWLEDGE, "knowledge"),
    (EntityType.NEGATIVE, "negative"),
    (EntityType.ERROR, "error"),
    (EntityType.RULE, "rule"),
]


def _clip(text: str | None, limit: int) -> str | None:
    """Clip a free-text field to `limit` chars (0 = unlimited). Marks truncation."""
    if not text or limit <= 0 or len(text) <= limit:
        return text
    return text[:limit].rstrip() + " …[clipped]"


def _resume_claims(storage, session, **scope) -> str:
    """Render the newest claims for this session: its last snapshot's, else the handoff's."""
    try:
        snap = storage.get_last_snapshot(**scope)
    except Exception:
        snap = None
    if snap is not None and snap.claims and (
            session is None or snap.session_id in (None, session.id)):
        return _claims.render(_claims.decode(snap.claims), snap.created_at)
    if session is not None and session.claims:
        return _claims.render(_claims.decode(session.claims), session.created_at)
    return ""


def register_session_tools(
    mcp: FastMCP,
    ctx_or_db,
    tracker: SessionTracker,
    project_name: str,
    plugin_session_fns: list,
    *,
    plugin_db: KnowledgeDB | None = None,
    invariants_cap: int = 25,
    field_chars: int = 0,
    max_pinned: int = 0,
    metrics_enabled: bool = True,
    metrics_report_limit: int = 3,
) -> None:
    """Register session_start, session_handoff, session_summary,
    save_snapshot, get_resume_context.

    Accepts a Context or a raw KnowledgeDB for backward compat. When a
    raw KnowledgeDB is passed (legacy callers, tests), it doubles as the
    ``plugin_db`` for the session-start callback path unless an explicit
    one was provided.
    """
    # When the legacy db is passed positionally and no plugin_db was
    # supplied, fall back to using the same db for plugin callbacks.
    if plugin_db is None and isinstance(ctx_or_db, KnowledgeDB):
        plugin_db = ctx_or_db
    ctx = coerce_context(ctx_or_db)
    storage = ctx.storage

    @mcp.tool()
    def session_start(workspace: str = "") -> str:
        """Initialize a session. Returns recent knowledge count, last handoff,
        pinned items, and plugin context.

        workspace: the label you pass to session_handoff; with it the last
        handoff shown is this workspace's, not another agent's on the same store."""
        tracker.record_call("session_start")
        scope = {"principal": get_transport_principal(), "workspace": workspace or None}
        # issue #156: a session_start after a compaction rebuilds context from a
        # summary, so prior retrieved bodies are no longer resident. Mark all
        # coverage non-resident; a fresh session has none, so this is a no-op.
        tracker.reconcile_coverage(resident=False)
        parts: list[str] = []

        # Recent knowledge count (last 7 days).
        recent_7d = storage.count_recent_knowledge(since_days=7)
        parts.append(f"Recent knowledge (7d): {recent_7d}")

        # Per-table totals with optional project breakdown.
        for _label_key, (etype, label) in _ENTITY_BY_NAME.items():
            total = storage.count_by_type(etype)
            if project_name:
                proj_count = storage.count_by_type(etype, project=project_name)
                global_count = total - proj_count
                parts.append(
                    f"{label}: {total} (project={proj_count}, global={global_count})"
                )
            else:
                parts.append(f"{label}: {total}")

        # Rules — try is intentional: old DBs without the rules table fall through.
        try:
            parts.append(f"Rules indexed: {storage.count_by_type(EntityType.RULE)}")
        except Exception:
            pass

        # Relations + snapshots.
        try:
            parts.append(f"Relationships: {storage.count_relations()}")
        except Exception:
            pass
        try:
            parts.append(f"Snapshots: {storage.count_snapshots()}")
        except Exception:
            pass

        # Token ledger (issue #37): memory value as tokens saved vs spent.
        try:
            tl = storage.token_totals()
            saved, spent = tl.get("saved", 0), tl.get("spent", 0)
            net = saved - spent
            sign = "+" if net >= 0 else ""
            parts.append(
                f"Token ledger: saved ~{saved // 1000}k, spent ~{spent // 1000}k "
                f"(net {sign}{net // 1000}k)"
            )
        except Exception:
            pass

        # Session efficiency (Phase 3). DIAGNOSTIC ONLY — surfaced to reflect on,
        # never a target. Read-only and resilient: any error (older store without
        # the table) silently skips the block.
        if metrics_enabled:
            try:
                lim = metrics_report_limit if metrics_report_limit > 0 else 3
                sm = storage.list_session_metrics(limit=lim)
                if sm:
                    mlines = ["\n--- Efficiency (recent sessions, diagnostic) ---"]
                    for r in sm:
                        denom = r.code_lines_added + r.comment_lines_added
                        ratio = (f", comments {round(100 * r.comment_lines_added / denom)}%"
                                 if denom else "")
                        mlines.append(
                            f"  {(r.cc_session_id or '')[:8]}: {r.out_tokens} out-tok, "
                            f"+{r.loc_added}/-{r.loc_removed} loc (churn {r.loc_churned})"
                            f"{ratio}, fixations {r.fixation_events}"
                        )
                    mlines.append(
                        "  Reflect on what drove waste; store a lesson via "
                        "add_knowledge / add_negative. (Not a score to beat.)")
                    parts.append("\n".join(mlines))
            except Exception:
                pass

        # Stale knowledge (>90 days, no recent hit, not pinned).
        try:
            stale = storage.count_stale_knowledge()
            if stale > 0:
                parts.append(f"Stale knowledge (>90d unreinforced): {stale}")
        except Exception:
            pass

        # Pinned items section.
        try:
            pinned_parts: list[str] = []
            for etype, label in _PINNED_LABELS:
                rows = storage.list_pinned(etype)
                if rows:
                    pinned_parts.append(f"  {label}: {len(rows)}")
            if pinned_parts:
                parts.append("Pinned items:\n" + "\n".join(pinned_parts))
        except Exception:
            pass

        # Invariants (issue #64): the top importance tier, surfaced every
        # session so the highest-binding rules are in front of the agent
        # instead of waiting to be recalled. Capped so tier inflation can't
        # flood the summary; a truncation note fires if the cap is hit.
        try:
            from .. import hierarchy

            cap = invariants_cap if invariants_cap > 0 else 25
            invariants = storage.list_rules(
                min_importance=hierarchy.IMPORTANCE_INVARIANT, limit=cap + 1)
            if invariants:
                shown = invariants[:cap]
                lines = [f"  [#{r.id}] {r.title}" for r in shown]
                if len(invariants) > cap:
                    lines.append(f"  … and more (showing first {cap} — review importance tiering)")
                parts.append("Invariants (importance=2 — always apply):\n" + "\n".join(lines))
        except Exception:
            pass

        # Last handoff (most recent session row).
        handoff = storage.get_last_session(**scope)
        if handoff is not None:
            parts.append(f"\n--- Last handoff ({handoff.created_at}) ---")
            parts.append(f"Status: {handoff.status}")
            if handoff.current_task:
                parts.append(f"Task: {_clip(handoff.current_task, field_chars)}")
            if handoff.next_steps:
                parts.append(f"Next: {_clip(handoff.next_steps, field_chars)}")
            if handoff.blockers:
                parts.append(f"Blockers: {_clip(handoff.blockers, field_chars)}")
        else:
            parts.append("\nNo previous sessions found.")

        # Plugin session context — plugins still get raw SQL on their
        # own tables, so we pass the SQLite db handle (only available
        # under the embedded SQLite layout). Plugin layer is documented
        # as embedded-only; with a non-embedded storage, plugin_db is
        # None and we skip these callbacks.
        if plugin_db is not None:
            for fn in plugin_session_fns:
                try:
                    extra = fn(plugin_db)
                    if extra:
                        for key, value in extra.items():
                            parts.append(f"{key}: {value}")
                except Exception:
                    pass

        parts.append(f"\nProject: {project_name}")
        block = _resume_claims(storage, handoff, **scope)
        if block:
            parts.insert(0, block + "\n")
        return "\n".join(parts)

    @mcp.tool()
    def session_handoff(
        status: str,
        current_task: str = "",
        next_steps: str = "",
        blockers: str = "",
        workspace: str = "",
        verified: list[dict[str, Any]] | str | None = None,
        unverified: list[dict[str, Any]] | str | None = None,
    ) -> str:
        """Snapshot session state for the next session to pick up.

        workspace: optional label separating one principal's multiple projects
        on a shared store (issue #116). The transport principal is stamped
        automatically; pass workspace when one identity works several projects.
        verified: [{claim, evidence, at}], evidence being a command, file:line or run id; none means unverified.
        unverified: [{claim, check, due_at}], printed first on resume with the check to run.
        due_at: optional ISO date or datetime (UTC unless it has an offset; a bare date is due when that day ends); anything else is ignored and named in the reply.
        """
        tracker.record_call("session_handoff")
        # Compute suggestions BEFORE reset_all clears session tracking.
        suggestions = _handoff_suggestions(storage, tracker)
        tracker.reset_all()
        claims_json = _claims.encode(_claims.normalize(verified, unverified))

        knowledge_count = storage.count_recent_knowledge(since_days=1)
        context = json.dumps({
            "turn_count": tracker.turn_count,
            "session_duration_s": tracker.elapsed_seconds(),
            "knowledge_stored": knowledge_count,
        })

        session_id = storage.insert_session(SessionRow(
            id=0,
            status=status,
            current_task=current_task or None,
            findings_summary="",
            next_steps=next_steps or None,
            blockers=blockers or None,
            context_snapshot=context,
            principal=get_transport_principal(),
            workspace=workspace or None,
            claims=claims_json,
        ))

        # Auto-snapshot with the handoff data.
        try:
            seq = storage.next_snapshot_seq(session_id)
            storage.insert_snapshot(SnapshotRow(
                id=0,
                session_id=session_id,
                sequence_num=seq,
                goal=current_task or None,
                progress=status,
                next_steps=next_steps or None,
                blockers=blockers or None,
                claims=claims_json,
            ))
        except Exception:
            # Older DBs may not have the snapshots table — non-fatal.
            pass

        msg = "Session handoff recorded. Counters reset." + _claims.due_note(verified, unverified)
        if suggestions:
            msg += "\n\n--- Before you go ---\n" + suggestions
        return msg

    @mcp.tool()
    def session_summary() -> str:
        """Current session statistics — interaction count, time,
        knowledge stored."""
        tracker.record_call("session_summary")

        elapsed = tracker.elapsed_seconds()
        minutes = elapsed // 60

        recent = storage.count_recent_knowledge(since_days=1.0 / 24.0)  # last hour

        parts = [
            f"Tool calls: {tracker.turn_count}",
            f"Session duration: {minutes}m {elapsed % 60}s",
            f"Calls since last store: {tracker.turn_count - tracker.last_store_turn}",
            f"Knowledge stored (recent): {recent}",
            f"Topics queried: {len(tracker.topic_freq)}",
        ]

        if tracker.topic_freq:
            sorted_topics = sorted(
                tracker.topic_freq.items(), key=lambda x: x[1], reverse=True,
            )[:5]
            topic_lines = [f"  {t}: {c}x" for t, c in sorted_topics]
            parts.append("Top topics:\n" + "\n".join(topic_lines))

        return _with_nudge("\n".join(parts), tracker)

    @mcp.tool()
    def save_snapshot(
        goal: str = "",
        progress: str = "",
        open_questions: str = "",
        blockers: str = "",
        next_steps: str = "",
        active_files: str = "",
        key_decisions: str = "",
        compaction: bool = False,
        verified: list[dict[str, Any]] | str | None = None,
        unverified: list[dict[str, Any]] | str | None = None,
        workspace: str = "",
    ) -> str:
        """Save a numbered mid-session checkpoint.

        workspace: the label you pass to session_handoff; the checkpoint is
        attached to this workspace's last session.

        verified / unverified: as for session_handoff, due_at included; a verified claim with no evidence is stored unverified.

        compaction: set by the PreCompact hook. When true, this snapshot marks
        the compaction boundary, so coverage is reconciled non-resident (#156).
        A routine mid-session checkpoint leaves residency untouched."""
        tracker.record_call("save_snapshot")
        tracker.last_checkpoint_turn = tracker.turn_count
        if compaction:
            tracker.reconcile_coverage(resident=False)

        last_session = storage.get_last_session(
            principal=get_transport_principal(), workspace=workspace or None)
        session_id = last_session.id if last_session else None
        seq = storage.next_snapshot_seq(session_id)

        storage.insert_snapshot(SnapshotRow(
            id=0,
            session_id=session_id,
            sequence_num=seq,
            goal=goal or None,
            progress=progress or None,
            open_questions=open_questions or None,
            blockers=blockers or None,
            next_steps=next_steps or None,
            active_files=active_files or None,
            key_decisions=key_decisions or None,
            claims=_claims.encode(_claims.normalize(verified, unverified)),
        ))
        return _with_nudge(
            f"Snapshot #{seq} saved (session={session_id})." + _claims.due_note(verified, unverified), tracker,
        )

    @mcp.tool()
    def get_resume_context(workspace: str = "") -> str:
        """Get structured context for resuming work.

        workspace: the label you pass to session_handoff; with it the session
        and snapshot shown are this workspace's."""
        tracker.record_call("get_resume_context")
        scope = {"principal": get_transport_principal(), "workspace": workspace or None}
        parts: list[str] = []

        def _capped(rows: list) -> tuple[list, int]:
            """Apply the pinned-list budget (max_pinned; 0 = unlimited)."""
            if max_pinned > 0 and len(rows) > max_pinned:
                return rows[:max_pinned], len(rows) - max_pinned
            return rows, 0

        # Last session.
        session = storage.get_last_session(**scope)
        if session is not None:
            parts.append("--- Last Session ---")
            parts.append(f"Status: {session.status}")
            if session.current_task:
                parts.append(f"Task: {_clip(session.current_task, field_chars)}")
            if session.next_steps:
                parts.append(f"Next: {_clip(session.next_steps, field_chars)}")
            if session.blockers:
                parts.append(f"Blockers: {_clip(session.blockers, field_chars)}")
            parts.append(f"Time: {session.created_at}")

        # Last snapshot.
        try:
            snap = storage.get_last_snapshot(**scope)
            if snap is not None:
                parts.append(f"\n--- Last Snapshot (#{snap.sequence_num}) ---")
                if snap.goal:
                    parts.append(f"Goal: {_clip(snap.goal, field_chars)}")
                if snap.progress:
                    parts.append(f"Progress: {_clip(snap.progress, field_chars)}")
                if snap.open_questions:
                    parts.append(f"Open questions: {_clip(snap.open_questions, field_chars)}")
                if snap.blockers:
                    parts.append(f"Blockers: {_clip(snap.blockers, field_chars)}")
                if snap.next_steps:
                    parts.append(f"Next: {_clip(snap.next_steps, field_chars)}")
                if snap.active_files:
                    parts.append(f"Active files: {_clip(snap.active_files, field_chars)}")
                if snap.key_decisions:
                    parts.append(f"Key decisions: {_clip(snap.key_decisions, field_chars)}")
        except Exception:
            pass

        # Pinned items per entity type (each capped by max_pinned).
        try:
            pinned_k, extra_k = _capped(storage.list_pinned(EntityType.KNOWLEDGE))
            if pinned_k:
                parts.append("\n--- Pinned Knowledge ---")
                for r in pinned_k:
                    parts.append(f"[{r.kind.upper()}] {r.topic}: {r.summary}")
                if extra_k:
                    parts.append(f"  … and {extra_k} more")
        except Exception:
            pass

        try:
            pinned_n, extra_n = _capped(storage.list_pinned(EntityType.NEGATIVE))
            if pinned_n:
                parts.append("\n--- Pinned Negative Knowledge ---")
                for r in pinned_n:
                    parts.append(f"{r.category}: {r.what_failed}")
                if extra_n:
                    parts.append(f"  … and {extra_n} more")
        except Exception:
            pass

        try:
            pinned_e, extra_e = _capped(storage.list_pinned(EntityType.ERROR))
            if pinned_e:
                parts.append("\n--- Pinned Errors ---")
                for r in pinned_e:
                    entry = r.pattern
                    if r.fix:
                        entry += f" -> {r.fix}"
                    parts.append(entry)
                if extra_e:
                    parts.append(f"  … and {extra_e} more")
        except Exception:
            pass

        try:
            pinned_r, extra_r = _capped(storage.list_pinned(EntityType.RULE))
            if pinned_r:
                parts.append("\n--- Pinned Rules ---")
                for r in pinned_r:
                    entry = r.title
                    if r.file_path:
                        entry += f" ({r.file_path})"
                    parts.append(entry)
                if extra_r:
                    parts.append(f"  … and {extra_r} more")
        except Exception:
            pass

        parts.append(f"\nProject: {project_name}")

        block = _resume_claims(storage, session, **scope)
        if block:
            parts.insert(0, block + "\n")

        if not parts:
            return _with_nudge("No resume context available.", tracker)
        return _with_nudge("\n".join(parts), tracker)
