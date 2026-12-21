"""Public adapter contract for mcm-engine v2.

Third-party adapters implement the Protocol classes defined here:

    StorageBackend  — durable knowledge/rules/sessions persistence
    CounterStore    — hit/reinforcement/pinned counters (may be off-row)
    SearchBackend   — ranked lexical search across the stored entities
    SessionStore    — tracker/nudge persistence (optional)

Plus EmbeddingBackend in a future phase for vector search (deferred).

This module MUST NOT import any adapter-specific library (NG-8). The
only allowed imports are: typing, dataclasses, enum, datetime, pathlib.
The CI guard in tests/test_protocols.py asserts this.

Contract versioning lives in docs/contract-versioning.md.
"""
from __future__ import annotations

from contextlib import AbstractContextManager
from dataclasses import dataclass, field, fields
from datetime import datetime
from enum import StrEnum
from typing import Any, Iterator, Literal, Optional, Protocol, Sequence, get_args, runtime_checkable

#: Bumped on any breaking change to the Protocol classes or row dataclasses.
#: Adapters declare the version they were built against; mismatch raises at
#: registration time. See docs/contract-versioning.md.
CONTRACT_VERSION: int = 2


class MissingDependencyError(ImportError):
    """Raised when an adapter is instantiated without its optional client
    library installed.

    Importing the adapter module + class is always free — registry
    resolution must work on a bare `pip install mcm-engine`. The cost
    only lands when the adapter is actually constructed, and the error
    points at the right extras name (e.g. ``mcm-engine[postgres]``).
    """


def parse_valid_until(value: str) -> Optional[datetime]:
    """Parse a user-supplied ISO date/datetime string into a datetime for the
    ``valid_until`` field (v16). "" / None -> None (never expires). A date-only
    string ("2026-08-17") is accepted (midnight). Raises ValueError on anything
    else so the calling tool can reject it rather than silently drop it."""
    if not value:
        return None
    return datetime.fromisoformat(value.strip())


# ---------------------------------------------------------------------------
# Enums
# ---------------------------------------------------------------------------


class EntityType(StrEnum):
    """The four pin-able / cross-table entity kinds.

    Drives every "dynamic table name" call site identified in the seam
    inventory (knowledge.py pin/unpin, relations.py existence checks,
    session.py count loops).
    """

    KNOWLEDGE = "knowledge"
    NEGATIVE = "negative"
    ERROR = "error"
    RULE = "rule"


# The entity-kind vocabulary as a Literal, so tool params that take an entity
# type surface as an enum in the MCP schema instead of a bare `str` the caller
# has to guess at. Derived-and-guarded against EntityType so the schema and the
# runtime can never drift (mirrors relations.RelationType). Callers that accept
# all four kinds annotate with this; the few that accept a subset (e.g.
# promote_to_rule, which can't promote a rule to a rule) narrow it locally.
EntityTypeLiteral = Literal["knowledge", "negative", "error", "rule"]
assert set(get_args(EntityTypeLiteral)) == {e.value for e in EntityType}, (
    "EntityTypeLiteral drifted from EntityType"
)


class Capability(StrEnum):
    """Optional capabilities adapters may opt into.

    The escape hatch from docs/contract-versioning.md: a new method can be
    added without bumping CONTRACT_VERSION if it lives behind a capability
    flag. The engine probes `Capability.X in adapter.capabilities` before
    calling. Adapters without the capability fall back to the
    always-required methods.
    """

    #: Adapter supports dense-vector (embedding-based) similarity search.
    #: MCM2-16 / MCM2-17. Embedding model selection is a separate axis
    #: (see Capability.EMBEDDING_PROVIDER). Adapters without this flag
    #: serve lexical search only — callers requesting vector search
    #: degrade to lexical with a warning rather than failing.
    VECTOR_SEARCH = "vector_search"

    #: Adapter generates / accepts embedding vectors directly. Without
    #: this, callers must precompute embeddings and pass them in via
    #: VECTOR_SEARCH calls. Reserved — no adapter implements yet.
    EMBEDDING_PROVIDER = "embedding_provider"

    #: Adapter persists in-session tracker state across process restarts.
    #: Embedded InMemorySession does NOT have this; a Redis-backed
    #: SessionStore would.
    DURABLE_SESSION = "durable_session"

    #: Storage adapter implements list_sessions (#330).
    SESSION_HISTORY = "session_history"

    #: Storage adapter's relation reads take limit= and apply it in the query, lowest ids first (#330).
    RELATION_LIMIT = "relation_limit"

    #: Storage adapter records who made a relation and in which run, and deletes a run's relations (#404).
    RELATION_ORIGIN = "relation_origin"

    #: Storage adapter keeps what a judge answered for a pair of entries, one row per pair and judge (#404).
    RUMINATE_VERDICTS = "ruminate_verdicts"

    #: Storage adapter keeps enrolled clients by key pin and single-use pairing tokens (#438).
    CLIENT_REGISTRY = "client_registry"

    #: Storage adapter keeps bearer tokens and answers token_principal(plaintext) (#429).
    BEARER_TOKENS = "bearer_tokens"

    #: Storage adapter counts requests by the path they came in on (#455).
    LINK_USE = "link_use"


# ---------------------------------------------------------------------------
# Row dataclasses — the boundary shape between engine and adapter.
# ---------------------------------------------------------------------------
#
# These mirror the SQLite v6 schema (plus the v7 watcher additions on rules).
# Adapters convert their native row representation into these dataclasses on
# read and accept them on write.
#
# Counter columns (hit_count, reinforcement_count, pinned, last_hit_at) live
# on KnowledgeRow / RuleRow as a *flushed snapshot* of the CounterStore's
# state — read-only from the StorageBackend perspective. Live counter
# updates flow through CounterStore. See docs/seam-inventory.md.


@dataclass
class Entry:
    """Unified entry (issue #179, 4.0 program #176): one shape for every
    stored thing, identified by ``(kind, id)`` so every legacy reference keeps
    working. ``facets`` holds the kind-specific named fields (see
    ``mcm_engine.entries`` for the lossless projection)."""
    kind: str
    id: int
    title: str
    summary: Optional[str] = None
    body: Optional[str] = None
    tags: Optional[str] = None
    project: Optional[str] = None
    subkind: Optional[str] = None
    pinned: bool = False
    status: str = "active"
    superseded_by: Optional[int] = None
    valid_until: Optional[datetime] = None
    hit_count: int = 0
    last_hit_at: Optional[datetime] = None
    reinforcement_count: int = 0
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None
    source_classification: Optional[str] = None
    facets: dict = field(default_factory=dict)


@dataclass
class KnowledgeRow:
    id: int
    topic: str
    summary: str
    kind: str = "finding"
    detail: Optional[str] = None
    tags: Optional[str] = None
    project: Optional[str] = None
    rationale: Optional[str] = None
    alternatives: Optional[str] = None
    references: Optional[list] = None  # [{type, target, note?}]; stored as refs_json
    hit_count: int = 0
    last_hit_at: Optional[datetime] = None
    reinforcement_count: int = 0
    pinned: bool = False
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None
    # Issue #105 (v13): optional source-assigned data-classification label.
    # Free-form; carried, never interpreted by the engine.
    source_classification: Optional[str] = None
    # Issue #111 (v14): knowledge lifecycle. status 'active' | 'superseded';
    # superseded_by points at the replacement finding. Mirrors the rule
    # lifecycle so a knowledge finding can be soft-expired, not only deleted.
    status: str = "active"
    superseded_by: Optional[int] = None
    # v16: forward-dated validity, mirroring rules.valid_until. When set and in
    # the past, search tags the row [EXPIRED] and sinks its rank ("expired by
    # validity", distinct from the recency [STALE] tag). None = never expires.
    valid_until: Optional[datetime] = None
    # Claim axes (#251), written by POST /v1/claims. None = not a claim.
    subject_keys: Optional[list] = None
    governance_tags: Optional[list] = None
    scope: Optional[str] = None
    provenance: Optional[list] = None


@dataclass
class NegativeRow:
    id: int
    category: str
    what_failed: str
    why_failed: Optional[str] = None
    correct_approach: Optional[str] = None
    severity: str = "normal"
    project: Optional[str] = None
    pinned: bool = False
    created_at: Optional[datetime] = None
    source_classification: Optional[str] = None


@dataclass
class ErrorRow:
    id: int
    pattern: str
    context: Optional[str] = None
    root_cause: Optional[str] = None
    fix: Optional[str] = None
    tags: Optional[str] = None
    project: Optional[str] = None
    pinned: bool = False
    created_at: Optional[datetime] = None
    source_classification: Optional[str] = None


@dataclass
class RuleRow:
    id: int
    title: str
    keywords: str
    file_path: Optional[str] = None
    description: Optional[str] = None
    category: Optional[str] = None
    hit_count: int = 0
    last_hit_at: Optional[datetime] = None
    reinforcement_count: int = 0
    pinned: bool = False
    # MCM2-23 watcher cascade additions (v7 schema):
    content_hash: Optional[str] = None
    archived: bool = False
    archived_at: Optional[datetime] = None
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None
    # Issue #10 provenance additions (v8 schema): full rule body plus
    # actor attribution. `content` is the full markdown body (the row's
    # `description` remains the first-500-char leading-text FTS signal).
    content: Optional[str] = None
    created_by: Optional[str] = None
    updated_by: Optional[str] = None
    # Issue #21 (v9): correctness axis + supersession. correct/incorrect are
    # outcome-driven (distinct from popularity). status/valid_until/superseded_by
    # implement non-destructive supersession.
    correct_count: int = 0
    incorrect_count: int = 0
    valid_until: Optional[datetime] = None
    superseded_by: Optional[int] = None
    status: str = "active"
    # Issue #64 (v11): rule hierarchy axes — importance (ordinal blast-radius
    # rank), scope (universal/conditional), kind (directive/fact). Orthogonal to
    # the confidence/lifecycle columns above. See mcm_engine.hierarchy for the
    # vocab. Conservative defaults: a fresh rule is a low-importance fact.
    importance: int = 0
    scope: str = "conditional"
    kind: str = "fact"
    # Issue #105 (v13): optional source-assigned data-classification label.
    source_classification: Optional[str] = None
    project: Optional[str] = None  # #330: none means every project


@dataclass
class RuleEventRow:
    """One append-only audit row per state change on a rule (issue #10).

    `rule_id` is deliberately NOT a foreign key on either backend — events
    outlive the rule they describe, so a hard-deleted rule leaves its
    history intact. `actor` is `'nobody'` when a write is unattributed.
    """

    id: int
    rule_id: int
    event_type: str
    actor: str = "nobody"
    at: Optional[datetime] = None
    content_hash: Optional[str] = None
    source_repo: Optional[str] = None
    source_ref: Optional[str] = None
    source_commit: Optional[str] = None
    note: Optional[str] = None


@dataclass
class SessionRow:
    id: int
    status: str
    current_task: Optional[str] = None
    findings_summary: Optional[str] = None
    next_steps: Optional[str] = None
    blockers: Optional[str] = None
    context_snapshot: Optional[str] = None
    created_at: Optional[datetime] = None
    # issue #116: scoping keys so a shared store resumes the right session.
    # `principal` is the transport identity stamped at handoff; `workspace` is
    # an optional client-supplied label separating one principal's N projects.
    # Pre-migration rows have both NULL (a global/unscoped fallback).
    principal: Optional[str] = None
    workspace: Optional[str] = None
    # issue #206: JSON {"verified": [...], "unverified": [...]}; NULL when none given.
    claims: Optional[str] = None


@dataclass
class SnapshotRow:
    id: int
    sequence_num: int
    session_id: Optional[int] = None
    goal: Optional[str] = None
    progress: Optional[str] = None
    open_questions: Optional[str] = None
    blockers: Optional[str] = None
    next_steps: Optional[str] = None
    active_files: Optional[str] = None
    key_decisions: Optional[str] = None
    created_at: Optional[datetime] = None
    claims: Optional[str] = None


@dataclass
class SessionMetricsRow:
    """Per-session efficiency telemetry (v15). Keyed on the Claude Code session
    id (`cc_session_id`), since mcm has no session id until handoff. DIAGNOSTIC
    ONLY — never an optimization target. Token counts come from the transcript
    and are distinct from the token_ledger (a chars/4 KB-value heuristic)."""
    id: int
    cc_session_id: str
    project: Optional[str] = None
    first_seen_at: Optional[str] = None
    ended_at: Optional[datetime] = None
    out_tokens: int = 0
    in_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    loc_added: int = 0
    loc_removed: int = 0
    loc_churned: int = 0
    comment_lines_added: int = 0
    code_lines_added: int = 0
    edit_cycles_max: int = 0
    fixation_events: int = 0
    tool_failures: int = 0
    extras_json: Optional[str] = None
    created_at: Optional[datetime] = None


@dataclass
class RelationRow:
    id: int
    source_type: EntityType
    source_id: int
    target_type: EntityType
    target_id: int
    relation: str
    note: Optional[str] = None
    created_at: Optional[datetime] = None


@dataclass
class RelationOriginRow:
    """Who made a link and in which run (#404). The five link columns name the
    link, never a relation id; the row outlives its relation."""
    id: int
    source_type: str
    source_id: int
    target_type: str
    target_id: int
    relation: str
    origin: str
    run_id: str
    source_rev: Optional[str] = None
    target_rev: Optional[str] = None
    created_at: Optional[datetime] = None
    ended_reason: Optional[str] = None
    ended_at: Optional[datetime] = None
    answered_by: Optional[str] = None


@dataclass
class VerdictRow:
    """What a judge answered for a note (source) and a problem (target) (#404).
    The revs are digests of the text judged; the row names no entry by key."""
    source_type: str
    source_id: int
    target_type: str
    target_id: int
    judge: str
    verdict: str
    source_rev: str
    target_rev: str
    run_id: Optional[str] = None
    id: int = 0
    created_at: Optional[datetime] = None
    answered_by: Optional[str] = None


@dataclass
class ClientRow:
    """An enrolled client (#438). ``spki`` is the pin of its public key; times are seconds since 1970."""
    id: int
    name: str
    spki: str
    enrolled_at: int
    last_seen_at: Optional[int] = None
    revoked_at: Optional[int] = None
    #: May be shown the admin pages over the paired link (#475); off until set.
    admin: bool = False

    @classmethod
    def of(cls, row: Any) -> "ClientRow":
        return cls(**{**{f.name: row[f.name] for f in fields(cls)}, "admin": bool(row["admin"])})


#: The paths a request is counted under (#455): the paired link, plain HTTP from another machine, plain HTTP from this one.
LINK_PATHS = ("paired", "plain_remote", "plain_local")


def checked_link_counts(counts: dict) -> dict:
    unknown = [p for p in counts if p not in LINK_PATHS]
    if unknown:
        raise ValueError(f"not a path the server counts: {unknown[0]!r}")
    return {p: int(n) for p, n in counts.items() if int(n) > 0}


@dataclass
class LinkUseRow:
    """Requests counted on one path since ``since`` (#455); times are seconds since 1970."""
    path: str
    requests: int
    last_seen_at: Optional[int]
    since: int

    @classmethod
    def of(cls, row: Any) -> "LinkUseRow":
        return cls(**{f.name: row[f.name] for f in fields(cls)})


@dataclass
class PairingRow:
    """A pairing token as stored (#438): its public id and the hash of its secret, never the secret."""
    tid: str
    secret_hash: str
    name: str
    expires_at: int
    used_at: Optional[int] = None
    client_id: Optional[int] = None

    @classmethod
    def of(cls, row: Any) -> "PairingRow":
        return cls(**{f.name: row[f.name] for f in fields(cls)})


class ClientKeyKnown(Exception):
    """The key asking to enroll is already in the registry; no token was used."""


@dataclass
class QuarantineRow:
    """A recalled entry, out of ``entries`` (#275). ``entry`` is None once erased."""
    kind: str
    id: int
    entry: Optional["Entry"]
    relations: list[dict]
    superseded: list[int]
    recalled_at: Optional[datetime] = None
    recalled_by: str = "nobody"
    reason: Optional[str] = None
    issue_ref: Optional[str] = None
    filed_at: Optional[datetime] = None
    erased_at: Optional[datetime] = None


@dataclass
class SearchHit:
    """A single search result returned by SearchBackend.

    `score` semantics: higher = better, across all adapters. SQLite's FTS5
    rank is negative-better; adapters convert at their boundary so the
    scorer doesn't need to know which adapter produced the hit.

    `counters_snapshot` is the row's flushed counter state at search time
    — distinct from CounterStore's live counts, which may have drifted by
    the documented staleness window (OQ-3: minutes).
    """

    entity_type: EntityType
    entity_id: int
    score: float
    is_pinned: bool = False
    is_stale: bool = False
    counters_snapshot: dict[str, Any] = field(default_factory=dict)
    #: The row itself, where the adapter has it cheaply. Optional —
    #: SearchBackend MAY return just the id+score pair and let the caller
    #: fetch via StorageBackend, or include the row to save a round trip.
    row: Optional[Any] = None
    #: A short highlight of WHY this row matched — the matched passage the
    #: backend already computes (FTS5 snippet(), Postgres ts_headline(),
    #: OpenSearch highlight). Optional (issue #135): a backend MAY leave it
    #: None and the caller renders exactly as before. Summary-mode rendering
    #: shows it so a hit's relevance is legible without fetching the body,
    #: which matters most under a semantic backend where the one-line summary
    #: need not reveal what matched.
    snippet: Optional[str] = None


# ---------------------------------------------------------------------------
# Protocol: StorageBackend
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class StorageIdentity:
    """What store a backend is actually bound to. ``kind`` is the adapter family
    ("sqlite" / "postgres"); ``location`` is the resolved, credential-free
    address (absolute db path, or host/dbname). Every backend self-reports one
    so that "which database did this write land in" is a mechanical fact, and so
    a configured authoritative store can be verified rather than assumed."""

    kind: str
    location: str

    def __str__(self) -> str:
        return f"{self.kind}:{self.location}"


@runtime_checkable
class StorageBackend(Protocol):
    """Durable persistence for knowledge, rules, sessions, and relations.

    Implementations: SQLite (embedded reference), Postgres (first-party
    extra), plus any third-party adapter that passes
    mcm_engine.testing.conformance.run_storage_conformance().
    """

    CONTRACT_VERSION: int
    capabilities: set[Capability]

    #: The store this backend is bound to (self-reported, credential-free).
    identity: StorageIdentity

    # ---- Schema management ----
    def ensure_schema(self) -> None:
        """Create or migrate the adapter's underlying schema to the
        current version. Idempotent. Called at composition-root startup."""
        ...

    # ---- Transactions ----
    def transaction(self) -> "AbstractContextManager[None]":
        """Group multiple writes into one atomic unit.

        Writes issued inside the block that would normally self-commit are
        deferred; the whole block commits once on clean exit and rolls back
        on any exception. Used by bulk paths (e.g. the import_rules tool) that
        need all-or-nothing across several rows and their audit events.

        Caveat — the embedded reference adapters use a single shared
        connection, so a block holds one connection-level transaction. Any
        write issued on the SAME connection by another thread while the block
        is open is folded into this block's commit/rollback. Call it for
        deploy-time / single-writer batches (its intended use), not while
        other tool writes are expected to race it on the same adapter.
        """
        ...

    # NOTE: every read method accepts `caller: Optional[str] = None` as a
    # MCM2-05 no-op pass-through. Today's embedded reference ignores it;
    # future multi-tenant adapters will filter on caller identity.

    # ---- Knowledge ----
    def find_knowledge_by_topic_kind(
        self, topic: str, kind: str, *, caller: Optional[str] = None
    ) -> Optional[KnowledgeRow]: ...
    def find_similar_knowledge(
        self, topic: str, *, caller: Optional[str] = None
    ) -> Optional[KnowledgeRow]: ...
    def insert_knowledge(self, row: KnowledgeRow) -> int: ...
    def update_knowledge(self, knowledge_id: int, **fields: Any) -> None: ...

    def supersede_knowledge(self, old_id: int, new_id: int) -> bool:
        """Soft-expire a knowledge finding in favor of another (issue #111):
        status 'superseded', superseded_by set. Drops out of default search but
        stays inspectable. Moves only an active row; returns whether it moved."""
        ...

    def unsupersede_knowledge(self, knowledge_id: int) -> bool:
        """Revive a superseded knowledge finding (issue #111): status back to
        'active', superseded_by cleared. Inverse of supersede_knowledge."""
        ...

    # ---- Negative ----
    def insert_negative(self, row: NegativeRow) -> int: ...
    def update_negative(self, negative_id: int, **fields: Any) -> None: ...

    # ---- Errors ----
    def insert_error(self, row: ErrorRow) -> int: ...
    def update_error(self, error_id: int, **fields: Any) -> None: ...

    # ---- Rules ----
    def find_rule_by_title(
        self, title: str, *, caller: Optional[str] = None
    ) -> Optional[RuleRow]: ...
    def find_rule_by_content_hash(
        self, content_hash: str, *, caller: Optional[str] = None
    ) -> Optional[RuleRow]: ...
    def find_rule_by_file_path(
        self, file_path: str, *, caller: Optional[str] = None
    ) -> Optional[RuleRow]: ...
    def insert_rule(self, row: RuleRow) -> int: ...
    def update_rule(self, rule_id: int, **fields: Any) -> None: ...
    def list_rules_with_file_paths(
        self, *, caller: Optional[str] = None
    ) -> list[RuleRow]: ...
    def list_rules(
        self, *, include_archived: bool = False, min_importance: int = 0,
        limit: Optional[int] = None, caller: Optional[str] = None,
    ) -> list[RuleRow]:
        """Full-column rule read for the hierarchy tuning surface (issue #64),
        ordered importance-first. RuleRow carries the hierarchy axes plus the
        derived signals the tuning UI shows."""
        ...
    def set_rule_metadata(
        self, rule_id: int, *,
        importance: Optional[int] = None,
        scope: Optional[str] = None,
        kind: Optional[str] = None,
        category: Optional[str] = None,
        valid_until: Optional[datetime] = None,
        actor: str = "nobody",
    ) -> Optional[RuleRow]:
        """Set the rule hierarchy axes (issue #64) and/or a forward-dated
        valid_until (v16, a non-vocab field). Validates the vocab axes, updates
        only the provided fields, stamps updated_by, and emits an audited
        'metadata' rule_events row. Returns the updated row, the unchanged row
        if nothing was provided, or None if the rule is absent."""
        ...
    def list_archived_rules(
        self, *, caller: Optional[str] = None
    ) -> list[RuleRow]:
        """All soft-deleted rules. Backs the restore_rule bulk-recovery tool
        (issue #16) — archived rows are invisible to search but recoverable."""
        ...
    def soft_delete_rule(self, rule_id: int) -> None: ...
    def restore_rule(self, rule_id: int) -> None: ...

    def record_outcome(
        self, entry_id: int, actor: str, passed: bool, *, count: bool = True,
        kind: str = "rule",
    ) -> None:
        """Record one outcome report for an entry of any kind (#21, #232): a
        ledger row always, the entry's correct/incorrect count only when
        ``count`` (author!=judge self-reports pass False), and for a rule an
        event."""
        ...

    def supersede_rule(self, old_id: int, new_id: int, actor: str) -> bool:
        """Soft-supersede a rule (issue #21): mark superseded, never delete.
        Moves only an active row; returns whether it moved."""
        ...

    def unsupersede_rule(self, rule_id: int, actor: str) -> bool:
        """Clear a rule's superseded state (issue #100): status back to active,
        superseded_by/valid_until cleared. The inverse of supersede_rule."""
        ...

    def record_token_event(self, kind: str, tokens: int) -> None:
        """Append a token-ledger row (issue #37): kind is 'saved'|'spent'."""
        ...

    def token_totals(self) -> dict:
        """Return {'saved': int, 'spent': int} from the token ledger (issue #37)."""
        ...

    def list_outcomes(self, kind: str, entry_id: int) -> list:
        """Return [(actor, passed_bool), ...] for one entry's outcome ledger
        (#36, #232) — used for late-binding trust-weighted correctness."""
        ...

    def list_rule_outcomes(self, rule_id: int) -> list:
        """``list_outcomes("rule", rule_id)``."""
        ...

    # ---- Rule provenance / audit log (issue #10) ----
    #
    # Events are emitted by the *tool layer* (add_rule / import_rules /
    # reinforce_rule / promote_to_rule), never implicitly by the write
    # methods above. Keeping emission in the tools means bulk paths that
    # call insert_rule directly (the migrate CLI) do
    # NOT invent history, which honours issue #10's "no backfilled events"
    # rule for free.
    def insert_rule_event(
        self,
        rule_id: int,
        event_type: str,
        actor: str,
        *,
        content_hash: Optional[str] = None,
        source_repo: Optional[str] = None,
        source_ref: Optional[str] = None,
        source_commit: Optional[str] = None,
        note: Optional[str] = None,
    ) -> int: ...

    def list_rule_events(
        self, rule_id: int, *, limit: Optional[int] = None,
        caller: Optional[str] = None,
    ) -> list[RuleEventRow]: ...

    # ---- Relations ----
    def insert_relation(self, row: RelationRow) -> Optional[int]:
        """Returns the new id, or None if the unique constraint was
        violated (relation already exists)."""
        ...

    def delete_relation(
        self,
        source_type: EntityType,
        source_id: int,
        target_type: EntityType,
        target_id: int,
        relation: str,
        *,
        caller: Optional[str] = None,
    ) -> int:
        """Remove one relationship, keyed on the full (source, target, relation)
        tuple. Returns the number of rows deleted (0 if absent) — idempotent."""
        ...

    def list_outgoing_relations(
        self, source_type: EntityType, source_id: int,
        *, caller: Optional[str] = None, limit: Optional[int] = None,
    ) -> list[RelationRow]:
        """limit= only with capability RELATION_LIMIT: at most that many rows, lowest ids first."""
        ...

    def list_incoming_relations(
        self, target_type: EntityType, target_id: int,
        *, caller: Optional[str] = None, limit: Optional[int] = None,
    ) -> list[RelationRow]: ...

    def insert_relation_with_origin(
        self, row: RelationRow, origin: str, run_id: str,
        source_rev: Optional[str], target_rev: Optional[str], answered_by: Optional[str] = None,
    ) -> Optional[int]:
        """Capability RELATION_ORIGIN: insert the relation and its origin row
        atomically. Returns the relation id, or None with nothing written if the
        relation exists or an end names no entry. ``row.id`` is not used.
        ``answered_by`` is the model that gave the judge's answer, None when unknown."""
        ...

    def list_relation_origins(self, *, run_id: Optional[str] = None,
                              touching: Optional[tuple] = None) -> list[RelationOriginRow]:
        """Capability RELATION_ORIGIN: ordered by origin id; includes ended rows and rows whose relation is gone.
        ``touching`` is a (kind, id) that must be one end."""
        ...

    def end_relation_origins(self, origin_ids: Sequence[int], reason: str) -> int:
        """Capability RELATION_ORIGIN: for each origin row not already ended,
        delete the relation with its five link columns if there is one and stamp
        the row, atomically. Returns the number of rows stamped."""
        ...

    def delete_relations_by_run(self, run_id: str) -> int:
        """Capability RELATION_ORIGIN: delete the relations whose link matches an
        un-ended origin row of the run, then all the run's origin rows,
        atomically. Returns the number of relations deleted."""
        ...

    def copy_relation_origin(self, row: RelationOriginRow) -> None:
        """Capability RELATION_ORIGIN: store one origin row as it is, id included, for a store copy."""
        ...

    def record_verdicts(self, rows: Sequence[VerdictRow]) -> int:
        """Capability RUMINATE_VERDICTS: store the rows in one transaction. A row
        whose source, target and judge are already stored replaces that row's
        verdict, revs, run_id and created_at. ``row.id`` is not used; a
        ``created_at`` of None is now. Returns the number of rows given."""
        ...

    def list_verdicts(self, *, judge: Optional[str] = None) -> list[VerdictRow]:
        """Capability RUMINATE_VERDICTS: ordered by id; includes rows whose entry is gone."""
        ...

    # ---- Clients + pairing tokens (capability CLIENT_REGISTRY, #438) ----
    def add_pairing(self, tid: str, secret_hash: str, name: str, now: int, expires_at: int) -> None:
        """Store a token by its id and the hash of its secret; tokens a day past their end are dropped."""
        ...

    def get_pairing(self, tid: str) -> Optional[PairingRow]: ...

    def enroll_client(self, tid: str, secret_hash: str, now: int, name: str, spki: str) -> Optional[ClientRow]:
        """Use the token up and add the client, both or neither. None when no unused,
        unexpired token has this id and hash: of two callers, one statement lets
        one through. ``ClientKeyKnown`` when ``spki`` is already a client; the
        token is then left unused. An empty ``name`` takes the token's."""
        ...

    def get_client(self, spki: str) -> Optional[ClientRow]: ...
    def list_clients(self) -> list[ClientRow]: ...

    def revoke_client(self, client_id: int, now: int) -> bool:
        """True when this call revoked it; False when it is unknown or already revoked."""
        ...

    def rename_client(self, client_id: int, name: str) -> bool: ...

    def set_client_admin(self, client_id: int, on: bool) -> bool:
        """True when this call changed the mark; False when it was already so or the client is unknown."""
        ...

    def touch_client(self, client_id: int, now: int) -> None: ...

    def copy_client(self, row: ClientRow) -> None:
        """Store a client as it is, id and revocation included (a copy between stores)."""
        ...

    # ---- Requests per path (capability LINK_USE, #455) ----
    def add_link_use(self, counts: dict[str, int], now: int) -> None:
        """Add to each path's count; ValueError for a path that is not in LINK_PATHS."""
        ...

    def list_link_use(self) -> list[LinkUseRow]: ...

    def begin_link_use(self, now: int) -> None:
        """Counting starts at ``now`` for each path with no row yet; a path already counted is left as it is."""
        ...

    def reset_link_use(self, now: int) -> None:
        """Every path in LINK_PATHS counts from zero again, from ``now``."""
        ...

    # ---- Sessions + snapshots ----
    def insert_session(self, row: SessionRow) -> int: ...
    def get_last_session(
        self, *, caller: Optional[str] = None,
        principal: Optional[str] = None, workspace: Optional[str] = None,
    ) -> Optional[SessionRow]: ...
    def list_sessions(
        self, *, principal: Optional[str], workspace: Optional[str], limit: int,
        caller: Optional[str] = None,
    ) -> list[SessionRow]:
        """Capability SESSION_HISTORY: newest first, exact scope only; None matches rows with no value, not every row."""
        ...
    def next_snapshot_seq(self, session_id: Optional[int]) -> int: ...
    def insert_snapshot(self, row: SnapshotRow) -> int: ...
    def get_last_snapshot(
        self, *, caller: Optional[str] = None,
        principal: Optional[str] = None, workspace: Optional[str] = None,
    ) -> Optional[SnapshotRow]:
        """Newest snapshot. With a scope key, the newest whose session matches
        it, falling back to one with no session or a NULL-scope session (#222)."""
        ...

    # ---- Session metrics (v15) ----
    def upsert_session_metrics(self, row: SessionMetricsRow) -> None:
        """Insert or update a per-session efficiency record, keyed on
        cc_session_id (a session ends once, but the hook may fire the write more
        than once — last write wins)."""
        ...

    def list_session_metrics(
        self, *, after_id: int = 0, limit: int = 20, project: Optional[str] = None,
        caller: Optional[str] = None,
    ) -> list[SessionMetricsRow]:
        """Recent session-metrics rows, newest first (for the read-only retro)."""
        ...

    # ---- Cross-entity (driven by dynamic-table sites in the inventory) ----
    def set_pinned(self, entity_type: EntityType, entity_id: int, value: bool) -> None: ...

    def count_by_type(
        self,
        entity_type: EntityType,
        *,
        project: Optional[str] = None,
        pinned: Optional[bool] = None,
        caller: Optional[str] = None,
    ) -> int: ...

    def list_pinned(
        self, entity_type: EntityType, *, caller: Optional[str] = None
    ) -> list[Any]: ...

    def entry_exists(
        self, entity_type: EntityType, entity_id: int,
        *, caller: Optional[str] = None,
    ) -> bool: ...

    def find_by_id(
        self, entity_type: EntityType, entity_id: int,
        *, caller: Optional[str] = None,
    ) -> Optional[Any]:
        """Generic entity lookup by (type, id). Returns the appropriate
        Row dataclass (KnowledgeRow / NegativeRow / ErrorRow / RuleRow),
        or None when absent. Used by tools that need an entry back for
        response formatting."""
        ...

    # ---- Bulk iteration (used by the migrate CLI) ----
    def iter_entries(
        self, entity_type: EntityType, *, caller: Optional[str] = None,
    ) -> Iterator[Any]:
        """Yield every row of an entity type in id-ascending order.

        Returns the same dataclass shape as ``find_by_id``. Used by the
        ``mcm-engine migrate`` CLI to walk a source store row-by-row.
        Adapters MAY stream (cursor-based) or batch.
        """
        ...

    def page_entries(
        self, entity_type: EntityType, *, after_id: int = 0,
        limit: int = 100, caller: Optional[str] = None,
    ) -> list[Any]:
        """One bounded keyset page of an entity type: rows with id >
        ``after_id`` in id-ascending order, at most ``limit`` of them.

        Same dataclass shape as ``find_by_id``. Powers the ``scroll_entries``
        corpus-audit tool (#104). Keyset (WHERE id > ?) rather than OFFSET so
        paging stays stable under concurrent writes; the caller pages by
        passing the last id it saw as the next ``after_id``.
        """
        ...

    # ---- Unified entries (issue #179; expand step of #176) ----
    def insert_entry(
        self, entry: Entry, *, if_absent: bool = False, keep_id: bool = False,
    ) -> Optional[int]:
        """Insert one unified entry. ``entry.id`` <= 0 draws the next id for
        its kind, unless ``keep_id`` (a copy of a legacy row keeps its id
        whatever it is). With ``if_absent`` an existing ``(kind, id)`` is left
        alone and None is returned (idempotent backfill); otherwise returns
        the id."""
        ...

    def update_entry(self, kind: str, entry_id: int, *, touch: bool = True, **fields: Any) -> None:
        """Set columns of one entry. ``updated_at`` is stamped unless it is
        among ``fields`` or ``touch`` is false (bookkeeping: a pin, a count)."""
        ...

    def find_entry(self, kind: str, entry_id: int, *, lock: bool = False) -> Optional[Entry]:
        """One entry. ``lock`` holds the row against other writers until the
        enclosing transaction ends, where the store has row locks."""
        ...

    def delete_entry(self, kind: str, entry_id: int) -> None: ...
    def count_entries(
        self, kind: Optional[str] = None, *,
        project: Optional[str] = None, pinned: Optional[bool] = None,
    ) -> int: ...

    def iter_entries_unified(
        self, kind: Optional[str] = None, *, pinned: Optional[bool] = None,
    ) -> Iterator[Entry]:
        """Every unified entry (optionally one kind, optionally by pinned),
        (kind, id) ascending."""
        ...

    def page_entries_unified(
        self, kind: str, *, after_id: int = 0, limit: int = 100,
    ) -> list[Entry]: ...

    def next_entry_id(self, kind: str) -> int:
        """Draw the next id for ``kind`` from the per-kind sequence."""
        ...

    def seed_entry_ids(self, kind: str) -> None:
        """Advance ``kind``'s id sequence past the highest id in ``entries``."""
        ...

    def old_tables(self) -> Optional[Any]:
        """The reader for the four old tables while a 4.x store still has
        them (``mcm_engine.legacy``), else None."""
        ...

    def entries_facets_text(self, kind: str) -> dict[int, Optional[str]]:
        """The stored ``facets_text`` of every entry of ``kind``, by id."""
        ...

    def iter_sessions(
        self, *, caller: Optional[str] = None,
    ) -> Iterator[SessionRow]: ...

    def iter_snapshots(
        self, *, caller: Optional[str] = None,
    ) -> Iterator[SnapshotRow]: ...

    def iter_relations(
        self, *, caller: Optional[str] = None,
    ) -> Iterator[RelationRow]: ...

    def bump_sequences(self) -> None:
        """After a bulk load that inserted explicit ids, advance the
        adapter's id generator past the maximum existing id. Postgres
        IDENTITY columns need this; SQLite ROWID does not (no-op there).
        """
        ...

    # ---- Engine-wide counters (session.py rewire) ----
    def count_relations(self, *, caller: Optional[str] = None) -> int: ...
    def count_snapshots(self, *, caller: Optional[str] = None) -> int: ...
    def count_recent_knowledge(
        self, since_days: float, *, caller: Optional[str] = None,
    ) -> int:
        """Count knowledge entries created within the last `since_days` days."""
        ...
    def count_stale_knowledge(
        self,
        threshold_days: float = 90.0,
        *,
        caller: Optional[str] = None,
    ) -> int:
        """Count un-pinned knowledge entries older than threshold_days
        with no hit within the same window."""
        ...


# ---------------------------------------------------------------------------
# Protocol: CounterStore
# ---------------------------------------------------------------------------


@runtime_checkable
class CounterStore(Protocol):
    """Hit / reinforcement / pinned counters.

    May be in-process (embedded reference: dict + write-through to
    StorageBackend), Redis (sorted-set backed), or a separate Postgres
    counter table. Splitting these off the entry row is what relieves
    write pressure on the durable store and lets ranked reads be served
    cheaply.

    Per OQ-3: adapters MAY batch writes with a staleness window not
    exceeding a few minutes. The embedded reference writes through
    synchronously.
    """

    CONTRACT_VERSION: int
    capabilities: set[Capability]

    def increment(
        self, entity_type: EntityType, entity_id: int, counter_name: str, by: int = 1
    ) -> None: ...

    def get(self, entity_type: EntityType, entity_id: int) -> dict[str, Any]: ...

    def top_by(
        self,
        entity_type: EntityType,
        counter_name: str,
        k: int,
    ) -> list[tuple[int, float]]:
        """Return up to k (entity_id, counter_value) pairs, descending."""
        ...

    def flush(self) -> None:
        """Force any batched writes to land. No-op for write-through
        adapters."""
        ...

    def last_flushed_snapshot(
        self, entity_type: EntityType, entity_id: int
    ) -> dict[str, Any]:
        """Return the counter values as of the last flush — used by
        SearchBackend.search_entries() to compose the rank without a round-trip
        to live counts."""
        ...


# ---------------------------------------------------------------------------
# Protocol: SearchBackend
# ---------------------------------------------------------------------------


@runtime_checkable
class SearchBackend(Protocol):
    """Ranked lexical (and eventually vector) search across stored entities.

    Returns SearchHit dataclasses. The Python composite scorer combines
    these with live CounterStore values to produce the final ordering, so
    SearchBackend does NOT promise consistent ordering across adapters —
    it promises a normalized score (higher = better).

    Capability flag (future): Capability.VECTOR_SEARCH.
    """

    CONTRACT_VERSION: int
    capabilities: set[Capability]

    def search_entries(
        self,
        query: str,
        *,
        kinds: Optional[set[str]] = None,
        limit: int = 10,
        project: Optional[str] = None,
        caller: Optional[str] = None,
    ) -> list[SearchHit]:
        """One query over the ``entries`` index, filtered to ``kinds`` (entry
        kind strings; None = all). Scores are normalized, higher is better."""
        ...

    def reindex(self, entity_type: Optional[EntityType] = None) -> None:
        """Rebuild the search index from the current StorageBackend
        state. Required when the durable store has changed outside the
        normal write path (e.g., a bulk migration)."""
        ...

    def search_plugin(
        self,
        scope: Any,
        query: str,
        limit: int = 10,
        *,
        caller: Optional[str] = None,
    ) -> list[str]:
        """Search a plugin-defined table described by `scope` and return
        formatted result strings.

        `scope` is a structural descriptor (the plugin layer's SearchScope
        dataclass) carrying table/column metadata. The adapter decides how
        to translate that into its own index — SQLite uses the named FTS5
        virtual table + LIKE fallback; Postgres adapters can interpret the
        same descriptor against their own tsvector index.

        MCM2-07: this replaced SearchScope.search so plugin code holds no
        SQL of its own.
        """
        ...


# ---------------------------------------------------------------------------
# Protocol: SessionStore
# ---------------------------------------------------------------------------


@runtime_checkable
class SessionStore(Protocol):
    """Persistence for in-session tracker state.

    Per OQ-5: in-memory is the default; SessionStore exists as an
    extension point. Embedded reference is in-process (today's behavior:
    state lives in SessionTracker and is lost on restart). Third-party
    adapters MAY persist state to Redis, SQLite, etc.
    """

    CONTRACT_VERSION: int
    capabilities: set[Capability]

    def load_state(self, key: str) -> Optional[dict[str, Any]]:
        """Return the previously-saved state under `key`, or None."""
        ...

    def save_state(self, key: str, state: dict[str, Any]) -> None:
        """Persist `state` under `key`. Overwrites any prior value."""
        ...
