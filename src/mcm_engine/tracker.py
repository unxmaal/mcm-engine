"""SessionTracker — behavioral nudges to prevent context exhaustion."""
from __future__ import annotations

import threading
import time
from weakref import WeakKeyDictionary

from .config import NudgeConfig


# How every tracker nudge opens. A reader of recorded tool results uses these
# to tell a nudge from the answer it was appended to; "MANDATORY STOP:" is from 5.5.1 and older.
NUDGE_HEADS = ("MANDATORY STOP:", "CHECKPOINT:", "REMINDER:", "WARNING:",
               "RULES CHECK:", "PERIODIC:")
NUDGE_DIVIDER = "\n\n---\n"


def strip_nudge(text: str) -> str:
    """The tool's answer without the nudge the tracker appended to it."""
    at = text.rfind(NUDGE_DIVIDER)
    if at >= 0 and text[at + len(NUDGE_DIVIDER):].startswith(NUDGE_HEADS):
        return text[:at]
    return text


class MandatoryStopError(Exception):
    """Raised when a tool is blocked due to mandatory stop enforcement."""
    pass


class SessionTracker:
    """Tracks tool call frequency and generates behavioral nudges.

    Nudge types (in priority order):
    1. Mandatory stop — too many tool calls without handoff
    2. Checkpoint — long session, should snapshot
    3. Store reminder — many calls without storing knowledge
    4. Hyper-focus — querying same topic repeatedly
    5. Rules check — periodic re-orientation reminder

    Nudge escalation: When a nudge fires and the agent ignores it
    (doesn't call a resolving tool), the ignored count for that nudge
    type increments. After ``nudge_escalation_threshold`` ignores of
    the same type, the next tool call raises MandatoryStopError.
    """

    # Which tools resolve which nudge types.
    RESOLVES: dict[str, frozenset[str]] = {
        "store_reminder": frozenset({
            "add_rule", "add_knowledge", "add_negative",
            "report_error", "report_finding",
        }),
        "checkpoint": frozenset({
            "session_handoff", "save_snapshot",
        }),
        "mandatory_stop": frozenset({
            "session_handoff", "save_snapshot",
        }),
        "rules_check": frozenset({
            "search", "report_error", "check_compat", "read_rule",
        }),
        "hyper_focus": frozenset({
            "add_knowledge", "add_rule", "session_handoff",
        }),
    }

    # Read-only query tools (issue #83 secondary hardening). These surface
    # existing knowledge; they are neither a mutation (nothing to store) nor a
    # checkpoint-worthy step. They advance turn_count (telemetry, hyper-focus,
    # rules-check) but MUST NOT advance the write-hygiene deficits
    # (store_reminder / checkpoint / mandatory_stop) or accrue nudge-ignore
    # counts — otherwise a long read burst (e.g. one `ingest --remote` run's many
    # `sift_candidates` batches) self-escalates and blocks the caller's own
    # follow-up write. `search` is deliberately NOT here: it resolves rules_check
    # and is part of the look-first contract.
    READ_ONLY_TOOLS: frozenset[str] = frozenset({
        "sift_candidates", "find_duplicate_rules", "find_conflicting_rules",
        "consolidation_report", "list_rules", "get_related", "scroll_entries",
        "get_entry", "recall_events", "trace_chain",
        "find_duplicate_entries", "find_conflicting_entries",
        "session_metrics_report", "list_triggers",
    })

    # Tools that change nothing in the store. They are never refused (#245):
    # an agent told not to write could not clear a block, and the PreToolUse
    # hook demands a search. search and read_rule still count turns and
    # ignores, so the block lands on the next write.
    NEVER_REFUSED: frozenset[str] = READ_ONLY_TOOLS | frozenset({
        "search", "read_rule", "get_resume_context", "export_rules",
    })

    # Targeted guidance for per-tool deficit nudges. Generic fallback below.
    PERIODIC_HINTS: dict[str, str] = {
        "link_knowledge": (
            "`link_knowledge(source, target)` ties related entries together, and "
            "`get_related` follows those links."
        ),
        "add_negative": (
            "`add_negative` records a dead end or anti-pattern, so another session can "
            "avoid it. Where nothing failed, `add_knowledge` stores a finding."
        ),
    }

    def __init__(self, config: NudgeConfig | None = None) -> None:
        self.config = config or NudgeConfig()
        self.turn_count: int = 0
        self.last_store_turn: int = 0
        self.last_checkpoint_turn: int = 0
        self.topic_freq: dict[str, int] = {}
        self.session_start: float = time.time()
        self._plugin_nudge_fns: list = []
        # Nudge escalation state
        self.pending_nudges: set[str] = set()
        self.ignored_counts: dict[str, int] = {}
        # Instrumentation (Phase 0): per-type counts of nudges actually shown
        # vs suppressed as repeats, so the effect of suppress_repeat_nudges is
        # measurable per session.
        self.nudge_fires: dict[str, int] = {}
        self.nudge_suppressed: dict[str, int] = {}
        # Per-tool deficit counters. calls_since[tool] counts tool calls since
        # that specific tool last fired; it resets to 0 when the tool fires.
        self.calls_since: dict[str, int] = {
            tool: 0 for tool in self.config.periodic_tools
        }
        # Every tool called at least once this session — used by the
        # session-end gate to surface what was never touched.
        self.called_this_session: set[str] = set()
        # Per-session, per-topic retrieval coverage ledger (issue #156). Keyed
        # by the same lowercased/stripped topic key as topic_freq. Each entry:
        # {topic, query, result_ids, searched_at, resident}. `resident` is
        # distinct from `searched_at`: a topic stays covered across the session
        # but its retrieved bodies stop being resident at a compaction boundary
        # (reconciled to False on save_snapshot compaction and on session_start),
        # so coverage never silently masks the anti-amnesia case it exists for.
        self.coverage: dict[str, dict] = {}

    def record_call(self, tool_name: str, topic: str | None = None) -> None:
        """Record a tool invocation. Call this at the start of every tool.

        Raises MandatoryStopError if:
        1. Blocking is enabled and we're past mandatory_stop_turns + grace, OR
        2. A nudge type has been ignored >= nudge_escalation_threshold times.

        Exempt tools (session_handoff, save_snapshot, etc.) are never blocked.
        """
        is_read_only = tool_name in self.READ_ONLY_TOOLS

        self.turn_count += 1
        if topic:
            key = topic.lower().strip()
            self.topic_freq[key] = self.topic_freq.get(key, 0) + 1

        self.called_this_session.add(tool_name)
        # Per-tool deficit counters: every tracked tool's counter advances by
        # one; the one that just fired resets to zero.
        for t in self.calls_since:
            self.calls_since[t] += 1
        if tool_name in self.calls_since:
            self.calls_since[tool_name] = 0

        # Check which pending nudges this tool resolves
        resolved = set()
        for nudge_type in list(self.pending_nudges):
            if tool_name in self._resolving_tools(nudge_type):
                resolved.add(nudge_type)
        # Clear resolved nudges and their ignored counts
        for nudge_type in resolved:
            self.pending_nudges.discard(nudge_type)
            self.ignored_counts.pop(nudge_type, None)
        # Unresolved pending nudges: increment ignored count — but a read-only
        # query is not "ignoring" a write-hygiene nudge, so it never accrues one.
        if not is_read_only:
            for nudge_type in list(self.pending_nudges - resolved):
                self.ignored_counts[nudge_type] = self.ignored_counts.get(nudge_type, 0) + 1

        if is_read_only:
            # Keep the write-hygiene deltas flat across this call (turn_count went
            # up, so bump both watermarks in lockstep) and never block on a read.
            # A subsequent WRITE tool still sees the real, preserved deficit.
            self.last_store_turn += 1
            self.last_checkpoint_turn += 1
            return

        if tool_name in self.NEVER_REFUSED:
            return

        if self.is_blocked(tool_name):
            raise MandatoryStopError(
                f"BLOCKED: {self.turn_count} tool calls without checkpoint, so this call was not run. "
                "`session_handoff` or `save_snapshot` clears the block. Reads still work."
            )

        # Nudge escalation: block if any nudge type exceeded threshold
        if tool_name not in self.EXEMPT_TOOLS:
            threshold = self.config.nudge_escalation_threshold
            for nudge_type, count in self.ignored_counts.items():
                if count >= threshold:
                    if self._is_advisory(nudge_type):
                        continue
                    resolving = self._resolving_tools(nudge_type)
                    raise MandatoryStopError(
                        f"ESCALATED BLOCK: '{nudge_type}' nudge ignored {count} times, so this call was not run. "
                        f"Any one of these clears it: {', '.join(sorted(resolving))}. Reads still work."
                    )

    def _resolving_tools(self, nudge_type: str) -> frozenset[str]:
        """Tools that clear a nudge. A periodic nudge (``periodic:<tool>``) is
        cleared only by that exact tool; all others use the RESOLVES table."""
        if nudge_type.startswith("periodic:"):
            return frozenset({nudge_type.split(":", 1)[1]})
        return self.RESOLVES.get(nudge_type, frozenset())

    def _is_advisory(self, nudge_type: str) -> bool:
        """True for periodic nudges whose tool is advisory-only — they fire
        and accrue ignores but never escalate to a block."""
        if nudge_type.startswith("periodic:"):
            tool = nudge_type.split(":", 1)[1]
            return tool in self.config.advisory_periodic_tools
        return False

    def record_store(self) -> None:
        """Record that knowledge was stored. Resets the store reminder counter."""
        self.last_store_turn = self.turn_count

    def record_coverage(
        self,
        topic: str,
        query: str,
        result_ids=None,
        *,
        resident: bool = True,
    ) -> None:
        """Record that `topic` was retrieved this session (issue #156).

        Called from search and report_error's auto-search. Overwrites any prior
        entry for the same topic key so searched_at/resident reflect the latest
        retrieval. No-op for an empty topic."""
        key = (topic or "").lower().strip()
        if not key:
            return
        self.coverage[key] = {
            "topic": key,
            "query": query,
            "result_ids": list(result_ids or []),
            "searched_at": time.time(),
            "resident": resident,
        }

    def reconcile_coverage(self, *, resident: bool = False) -> None:
        """Flip the resident flag on every coverage entry (issue #156).

        Called at the compaction boundary (save_snapshot compaction and
        session_start). Marks prior coverage non-resident: the topics were still
        searched, but their retrieved bodies are no longer in context."""
        for entry in self.coverage.values():
            entry["resident"] = resident

    def is_covered(self, topic: str, *, require_resident: bool = True) -> bool:
        """True if `topic` was retrieved this session (issue #156).

        require_resident (default True): a topic whose bodies were compacted out
        does not count as covered. Enforcement is not wired to this yet (#159)."""
        entry = self.coverage.get((topic or "").lower().strip())
        if entry is None:
            return False
        return bool(entry["resident"]) if require_resident else True

    def reset_all(self) -> None:
        """Reset all counters. Called on session_handoff."""
        self.turn_count = 0
        self.last_store_turn = 0
        self.last_checkpoint_turn = 0
        self.topic_freq.clear()
        self.pending_nudges.clear()
        self.ignored_counts.clear()
        self.nudge_fires.clear()
        self.nudge_suppressed.clear()
        for t in self.calls_since:
            self.calls_since[t] = 0
        self.called_this_session.clear()
        self.coverage.clear()

    def elapsed_seconds(self) -> int:
        """Seconds since session start."""
        return int(time.time() - self.session_start)

    def register_plugin_nudge(self, fn) -> None:
        """Register a plugin nudge function: fn(tracker) -> str | None."""
        self._plugin_nudge_fns.append(fn)

    # Tool names that are exempt from blocking (must always work).
    EXEMPT_TOOLS = frozenset({
        "session_handoff", "save_snapshot", "session_start", "session_summary",
    })

    def is_blocked(self, tool_name: str = "") -> bool:
        """Return True if mandatory_stop_blocking is enabled and we're past the grace period.

        Exempt tools (session_handoff, save_snapshot, etc.) are never blocked.
        Uses turns since last checkpoint, not total turns.
        """
        if tool_name in self.EXEMPT_TOOLS or tool_name in self.NEVER_REFUSED:
            return False
        cfg = self.config
        if not cfg.mandatory_stop_blocking:
            return False
        turns_since_checkpoint = self.turn_count - self.last_checkpoint_turn
        return turns_since_checkpoint > cfg.mandatory_stop_turns + cfg.mandatory_stop_grace

    def get_nudge(self, topic: str | None = None) -> str | None:
        """Generate a behavioral nudge based on current state, or None.

        Each fired nudge is tracked in ``pending_nudges`` so that
        ``record_call`` can detect when a nudge is ignored (the agent
        calls a non-resolving tool after a nudge fires).
        """
        # Each triggered nudge is a (type, message) pair so a repeat can be
        # suppressed by type while still counting toward escalation.
        typed: list[tuple[str, str]] = []
        turns_since_store = self.turn_count - self.last_store_turn
        turns_since_checkpoint = self.turn_count - self.last_checkpoint_turn
        cfg = self.config

        # Mandatory stop (based on turns since last checkpoint, not total)
        if turns_since_checkpoint >= cfg.mandatory_stop_turns:
            refusal = (
                f" After {cfg.mandatory_stop_turns + cfg.mandatory_stop_grace} the server refuses "
                "calls that write until there is a checkpoint."
            ) if cfg.mandatory_stop_blocking else ""
            typed.append(("mandatory_stop",
                f"CHECKPOINT: {turns_since_checkpoint} tool calls since last checkpoint, past the "
                f"limit of {cfg.mandatory_stop_turns}. What was done since then is only in this "
                "session's context, and a compaction can drop it. `session_handoff` saves it and "
                f"clears this note.{refusal}"))
        # Checkpoint (based on turns since last checkpoint)
        elif turns_since_checkpoint >= cfg.checkpoint_turns:
            typed.append(("checkpoint",
                f"CHECKPOINT: {turns_since_checkpoint} tool calls since last checkpoint. "
                "`session_handoff` or `save_snapshot` resets this. Both take "
                "`verified` (claim + evidence) and `unverified` (claim + how to check), "
                "so a compaction keeps which claims were checked. "
                "A bug that has outlasted 3 attempts can go to a sub-agent."))

        # Store reminder
        if turns_since_store >= cfg.store_reminder_turns:
            typed.append(("store_reminder",
                f"REMINDER: {turns_since_store} tool calls without storing findings. "
                "What was learned since then is only in this session's context. "
                "`add_knowledge` and `add_negative` store it."))

        # Hyper-focus detection
        if topic:
            key = topic.lower().strip()
            freq = self.topic_freq.get(key, 0)
            if freq >= cfg.hyper_focus_threshold:
                typed.append(("hyper_focus",
                    f"WARNING: '{topic}' has been queried {freq} times this session. "
                    "Findings so far can be stored, and the question can go to a sub-agent."))

        # Rules check
        if (
            cfg.rules_check_interval > 0
            and self.turn_count > 0
            and self.turn_count % cfg.rules_check_interval == 0
        ):
            typed.append(("rules_check",
                f"RULES CHECK: {self.turn_count} tool calls this session. Things that slip by this point: "
                "project instructions, findings left unstored, one approach tried for too long, "
                "work a sub-agent could take."))

        # Per-tool deficit nudges — each names the specific missing tool so the
        # agent can't satisfy it by calling some other store tool.
        for tool, threshold in self.config.periodic_tools.items():
            if self.calls_since.get(tool, 0) >= threshold:
                hint = self.PERIODIC_HINTS.get(
                    tool, f"`{tool}` resets this counter."
                )
                typed.append((f"periodic:{tool}",
                    f"PERIODIC: {self.calls_since[tool]} tool calls without "
                    f"`{tool}`. {hint}"))

        # Suppress repeats (a type already pending was shown once and not yet
        # resolved) and instrument. Every triggered type still enters `fired`
        # so escalation (driven by ignored_counts in record_call) is unchanged.
        messages: list[str] = []
        fired: list[str] = []
        for nudge_type, msg in typed:
            fired.append(nudge_type)
            # An escalated nudge is shown again: a read is answered, not
            # refused, so the text is the only pressure left (#245).
            escalated = (
                self.ignored_counts.get(nudge_type, 0) >= cfg.nudge_escalation_threshold
                and not self._is_advisory(nudge_type)
            )
            if (cfg.suppress_repeat_nudges and nudge_type in self.pending_nudges
                    and not escalated):
                self.nudge_suppressed[nudge_type] = (
                    self.nudge_suppressed.get(nudge_type, 0) + 1)
                continue
            self.nudge_fires[nudge_type] = self.nudge_fires.get(nudge_type, 0) + 1
            messages.append(msg)

        # Plugin nudges — never suppressed (no stable type to dedupe on).
        for fn in self._plugin_nudge_fns:
            try:
                nudge = fn(self)
                if nudge:
                    messages.append(nudge)
            except Exception:
                pass

        # Track fired nudges for escalation
        self.pending_nudges.update(fired)

        return "\n\n".join(messages) if messages else None


class ScopedTracker:
    """Per-session facade over ``SessionTracker`` (issue #83).

    One ``SessionTracker`` is process-global by construction, but the server
    process serves MANY client sessions. Sharing one tracker collapses every
    client's governance state onto a single set of counters, so one client's
    tool calls advance the nudge/escalation state that then blocks another
    client (and a ``session_handoff`` from one wipes the others' counters).

    This facade presents the exact same surface as ``SessionTracker`` but routes
    every call/attribute to a per-session tracker resolved from a caller-supplied
    ``key_provider``. Trackers are keyed in a ``WeakKeyDictionary`` on the session
    object (the FastMCP ``ServerSession`` — one stable, weak-referenceable object
    per connection, per the SDK), so they evict automatically when the session
    ends; no manual TTL. When ``key_provider`` yields ``None`` (stdio outside a
    request, tests, startup) a single shared default tracker is used.

    ``key_provider`` is injected (not hard-wired to the MCP SDK) so this module
    stays dependency-light and unit-testable: the server passes a closure that
    reads the FastMCP request context; tests pass a controllable one.
    """

    def __init__(self, config: NudgeConfig | None = None, *, key_provider=None) -> None:
        self._config = config
        self._key_provider = key_provider or (lambda: None)
        self._trackers: "WeakKeyDictionary[object, SessionTracker]" = WeakKeyDictionary()
        self._default_tracker: SessionTracker | None = None
        self._plugin_nudge_fns: list = []
        self._lock = threading.RLock()

    def _new_tracker(self) -> SessionTracker:
        t = SessionTracker(self._config)
        for fn in self._plugin_nudge_fns:
            t.register_plugin_nudge(fn)
        return t

    def _key(self):
        try:
            return self._key_provider()
        except Exception:
            return None

    def _current(self) -> SessionTracker:
        key = self._key()
        with self._lock:
            if key is None:
                if self._default_tracker is None:
                    self._default_tracker = self._new_tracker()
                return self._default_tracker
            t = self._trackers.get(key)
            if t is None:
                t = self._new_tracker()
                self._trackers[key] = t
            return t

    def register_plugin_nudge(self, fn) -> None:
        """Register a plugin nudge for EVERY session — the ones that already
        exist and any created later (fns are replayed into each new tracker)."""
        with self._lock:
            self._plugin_nudge_fns.append(fn)
            for t in list(self._trackers.values()):
                t.register_plugin_nudge(fn)
            if self._default_tracker is not None:
                self._default_tracker.register_plugin_nudge(fn)

    # --- delegate the mutating surface to the current session's tracker ---
    def record_call(self, *args, **kwargs):
        return self._current().record_call(*args, **kwargs)

    def record_store(self, *args, **kwargs):
        return self._current().record_store(*args, **kwargs)

    def record_coverage(self, *args, **kwargs):
        return self._current().record_coverage(*args, **kwargs)

    def reconcile_coverage(self, *args, **kwargs):
        return self._current().reconcile_coverage(*args, **kwargs)

    def is_covered(self, *args, **kwargs):
        return self._current().is_covered(*args, **kwargs)

    def get_nudge(self, *args, **kwargs):
        return self._current().get_nudge(*args, **kwargs)

    def reset_all(self, *args, **kwargs):
        return self._current().reset_all(*args, **kwargs)

    def is_blocked(self, *args, **kwargs):
        return self._current().is_blocked(*args, **kwargs)

    def elapsed_seconds(self, *args, **kwargs):
        return self._current().elapsed_seconds(*args, **kwargs)

    # --- delegate attribute reads/writes (turn_count, last_checkpoint_turn,
    #     topic_freq, config, ...) to the current session's tracker ---
    def __getattr__(self, name):
        # Only reached for names not found normally. Internal names must never
        # recurse here (they're all set in __init__).
        if name.startswith("_"):
            raise AttributeError(name)
        return getattr(self._current(), name)

    def __setattr__(self, name, value):
        if name.startswith("_"):
            object.__setattr__(self, name, value)
        else:
            setattr(self._current(), name, value)
