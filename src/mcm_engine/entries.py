"""The entry model: projection between ``Entry`` and the typed rows the tools
take (issue #179).

One shape for every stored thing: ``(kind, id)`` identity, a headline
``title``, an optional one-line ``summary`` and long ``body``, common
lifecycle/telemetry columns, and ``facets`` for the kind-specific named fields.
The projection is lossless both ways. Table-driven on the kind string, so it
is not a kind policy.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import asdict
from datetime import datetime
from typing import Any, Callable, Optional

from .backends import (
    Entry,
    EntityType,
    ErrorRow,
    KnowledgeRow,
    NegativeRow,
    RuleRow,
)
from .schema import ENTRY_KINDS

KINDS: tuple[str, ...] = ENTRY_KINDS


def _dt(v: Any) -> Optional[str]:
    if v is None:
        return None
    return v.isoformat() if isinstance(v, datetime) else str(v)


# ---- legacy row -> Entry ------------------------------------------------------

def _knowledge_to_entry(r: KnowledgeRow) -> Entry:
    return Entry(
        kind="knowledge", id=r.id, subkind=r.kind, title=r.topic,
        summary=r.summary, body=r.detail, tags=r.tags, project=r.project,
        pinned=bool(r.pinned), status=r.status or "active",
        superseded_by=r.superseded_by, valid_until=r.valid_until,
        hit_count=r.hit_count or 0, last_hit_at=r.last_hit_at,
        reinforcement_count=r.reinforcement_count or 0,
        created_at=r.created_at, updated_at=r.updated_at,
        source_classification=r.source_classification,
        facets={k: v for k, v in {
            "rationale": r.rationale, "alternatives": r.alternatives,
            "references": r.references, "subject_keys": r.subject_keys,
            "governance_tags": r.governance_tags, "scope": r.scope,
            "provenance": r.provenance,
        }.items() if v is not None},
    )


def _negative_to_entry(r: NegativeRow) -> Entry:
    return Entry(
        kind="negative", id=r.id, title=r.category, summary=r.what_failed,
        project=r.project, pinned=bool(r.pinned), created_at=r.created_at,
        source_classification=r.source_classification,
        facets={k: v for k, v in {
            "why_failed": r.why_failed, "correct_approach": r.correct_approach,
            "severity": r.severity if r.severity not in ("", "normal") else None,
        }.items() if v is not None},
    )


def _error_to_entry(r: ErrorRow) -> Entry:
    return Entry(
        kind="error", id=r.id, title=r.pattern, tags=r.tags, project=r.project,
        pinned=bool(r.pinned), created_at=r.created_at,
        source_classification=r.source_classification,
        facets={k: v for k, v in {
            "context": r.context, "root_cause": r.root_cause, "fix": r.fix,
        }.items() if v is not None},
    )


def _rule_to_entry(r: RuleRow) -> Entry:
    facets: dict[str, Any] = {k: v for k, v in {
        "file_path": r.file_path, "category": r.category,
        "content_hash": r.content_hash, "created_by": r.created_by,
        "updated_by": r.updated_by, "archived_at": _dt(r.archived_at),
    }.items() if v is not None}
    if r.archived:
        facets["archived"] = True
    if r.correct_count:
        facets["correct_count"] = r.correct_count
    if r.incorrect_count:
        facets["incorrect_count"] = r.incorrect_count
    if r.importance:
        facets["importance"] = r.importance
    if r.scope and r.scope != "conditional":
        facets["scope"] = r.scope
    return Entry(
        kind="rule", id=r.id, subkind=r.kind, title=r.title,
        summary=r.description, body=r.content, tags=r.keywords, project=r.project,
        pinned=bool(r.pinned), status=r.status or "active",
        superseded_by=r.superseded_by, valid_until=r.valid_until,
        hit_count=r.hit_count or 0, last_hit_at=r.last_hit_at,
        reinforcement_count=r.reinforcement_count or 0,
        created_at=r.created_at, updated_at=r.updated_at,
        source_classification=r.source_classification, facets=facets,
    )


_TO_ENTRY: dict[str, Callable[[Any], Entry]] = {
    "knowledge": _knowledge_to_entry,
    "negative": _negative_to_entry,
    "error": _error_to_entry,
    "rule": _rule_to_entry,
}


def to_entry(etype: EntityType, row: Any) -> Entry:
    return _TO_ENTRY[etype.value](row)


# ---- Entry -> legacy row ------------------------------------------------------

def _parse_dt(v: Any) -> Optional[datetime]:
    if v is None or isinstance(v, datetime):
        return v
    try:
        return datetime.fromisoformat(str(v))
    except ValueError:
        return None


def _entry_to_knowledge(e: Entry) -> KnowledgeRow:
    f = e.facets
    return KnowledgeRow(
        id=e.id, topic=e.title, summary=e.summary or "", kind=e.subkind or "finding",
        detail=e.body, tags=e.tags, project=e.project,
        rationale=f.get("rationale"), alternatives=f.get("alternatives"),
        references=f.get("references"), hit_count=e.hit_count,
        last_hit_at=e.last_hit_at, reinforcement_count=e.reinforcement_count,
        pinned=e.pinned, created_at=e.created_at, updated_at=e.updated_at,
        source_classification=e.source_classification, status=e.status,
        superseded_by=e.superseded_by, valid_until=e.valid_until,
        subject_keys=f.get("subject_keys"), governance_tags=f.get("governance_tags"),
        scope=f.get("scope"), provenance=f.get("provenance"),
    )


def _entry_to_negative(e: Entry) -> NegativeRow:
    f = e.facets
    return NegativeRow(
        id=e.id, category=e.title, what_failed=e.summary or "",
        why_failed=f.get("why_failed"), correct_approach=f.get("correct_approach"),
        severity=f.get("severity") or "normal", project=e.project, pinned=e.pinned,
        created_at=e.created_at, source_classification=e.source_classification,
    )


def _entry_to_error(e: Entry) -> ErrorRow:
    f = e.facets
    return ErrorRow(
        id=e.id, pattern=e.title, context=f.get("context"),
        root_cause=f.get("root_cause"), fix=f.get("fix"), tags=e.tags,
        project=e.project, pinned=e.pinned, created_at=e.created_at,
        source_classification=e.source_classification,
    )


def _entry_to_rule(e: Entry) -> RuleRow:
    f = e.facets
    return RuleRow(
        id=e.id, title=e.title, keywords=e.tags or "", file_path=f.get("file_path"),
        description=e.summary, category=f.get("category"), hit_count=e.hit_count,
        last_hit_at=e.last_hit_at, reinforcement_count=e.reinforcement_count,
        pinned=e.pinned, content_hash=f.get("content_hash"),
        archived=bool(f.get("archived", False)), archived_at=_parse_dt(f.get("archived_at")),
        created_at=e.created_at, updated_at=e.updated_at, content=e.body,
        created_by=f.get("created_by"), updated_by=f.get("updated_by"),
        correct_count=int(f.get("correct_count", 0)),
        incorrect_count=int(f.get("incorrect_count", 0)),
        valid_until=e.valid_until, superseded_by=e.superseded_by, status=e.status,
        importance=int(f.get("importance", 0)), scope=f.get("scope") or "conditional",
        kind=e.subkind or "fact", source_classification=e.source_classification,
        project=e.project,
    )


_FROM_ENTRY: dict[str, Callable[[Entry], Any]] = {
    "knowledge": _entry_to_knowledge,
    "negative": _entry_to_negative,
    "error": _entry_to_error,
    "rule": _entry_to_rule,
}


def from_entry(e: Entry) -> Any:
    return _FROM_ENTRY[e.kind](e)


# ---- searchable facet text (issue #181) ----------------------------------------

# The legacy FTS indexes cover these named fields beyond title/summary/body/
# tags (negative why/fix, error context/root cause/fix, rule category, the
# knowledge kind). They are facets on an Entry, so the unified index carries
# them as one derived text column. Keys are disjoint across kinds.
_INDEXED_FACETS: tuple[str, ...] = (
    "why_failed", "correct_approach", "context", "root_cause", "fix", "category",
)


def facets_text(subkind: Optional[str], facets: Optional[dict], *, kind: str) -> str:
    # A finding's kind was searchable in the legacy index; a rule's hierarchy
    # kind (fact/directive) never was, and it matches every rule (#239).
    parts = [subkind] if subkind and kind == "knowledge" else []
    f = facets or {}
    parts.extend(str(f[k]) for k in _INDEXED_FACETS if f.get(k))
    return " ".join(parts)


# ---- content hash + backfill ---------------------------------------------------

def entry_hash(e: Entry) -> str:
    """Stable digest over every projected field (timestamps as ISO text, facets
    key-sorted). Equal hashes on both sides of a backfill prove the row moved
    losslessly."""
    d = asdict(e)
    for k in ("valid_until", "last_hit_at", "created_at", "updated_at"):
        d[k] = _dt(d[k])
    return hashlib.sha256(
        json.dumps(d, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()


class EntriesBackfillError(RuntimeError):
    """``entries`` does not reproduce the old tables exactly. The caller rolls
    back; the old tables are untouched either way."""


# Counters an entry holds as facets rather than columns.
FACET_COUNTERS = frozenset({"correct_count", "incorrect_count"})

ENTRY_COLUMNS: tuple[str, ...] = (
    "subkind", "title", "summary", "body", "tags", "project", "pinned", "status",
    "superseded_by", "valid_until", "hit_count", "last_hit_at",
    "reinforcement_count", "created_at", "updated_at", "source_classification",
    "facets",
)


def same_text(a: Any, b: Any, *, ignore: tuple[str, ...] = ()) -> bool:
    """Whether two typed rows say the same thing: every field equal, with an
    empty string and None counted as the same, apart from ``ignore``."""
    def norm(row):
        return {k: (None if v == "" else v) for k, v in asdict(row).items() if k not in ignore}
    return norm(a) == norm(b)


_TIMES = ("valid_until", "last_hit_at", "created_at", "updated_at")


def entry_to_doc(e: Entry) -> dict[str, Any]:
    """An entry as plain JSON values; ``entry_from_doc`` gives back an equal hash."""
    d = asdict(e)
    for k in _TIMES:
        d[k] = _dt(d[k])
    return d


def entry_from_doc(d: dict[str, Any]) -> Entry:
    d = dict(d)
    for k in _TIMES:
        if isinstance(d.get(k), str):
            d[k] = datetime.fromisoformat(d[k])
    return Entry(**d)


def entry_fields(e: Entry) -> dict[str, Any]:
    """Every column of ``e`` except its identity, as ``update_entry`` kwargs."""
    return {k: getattr(e, k) for k in ENTRY_COLUMNS}


# Columns update_entry may touch (#179); `facets` is stored as facets_json.
ENTRY_UPDATABLE = frozenset({
    "subkind", "title", "summary", "body", "tags", "project", "pinned", "status",
    "superseded_by", "valid_until", "hit_count", "last_hit_at",
    "reinforcement_count", "source_classification", "facets", "facets_json",
    "created_at", "updated_at", "facets_text",
})
