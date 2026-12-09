"""Unified entry model: projection between the four legacy row types and
``Entry`` (issue #179, 4.0 program #176).

One shape for every stored thing: ``(kind, id)`` identity, a headline
``title``, an optional one-line ``summary`` and long ``body``, common
lifecycle/telemetry columns, and ``facets`` for the kind-specific named fields.
The projection is lossless both ways; ``entry_hash`` lets a migration prove it
row by row. Table-driven on the kind string: this module is the adapter
between the legacy rows and the unified model and goes away at the 5.0
contract step, so it is not a kind policy.
"""
from __future__ import annotations

import functools
import hashlib
import inspect
import json
from dataclasses import asdict
from datetime import datetime
from typing import Any, Callable, Iterable, Optional

from .backends import (
    Entry,
    EntityType,
    ErrorRow,
    KnowledgeRow,
    NegativeRow,
    RuleRow,
)
from .refs import load_refs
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
        summary=r.description, body=r.content, tags=r.keywords,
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
    """The backfill did not reproduce the legacy tables exactly. The caller
    rolls back; the legacy tables are untouched either way."""


def backfill(storage, *, verify: bool = True) -> dict[str, dict[str, int]]:
    """Copy every legacy row into ``entries`` (ids preserved; existing
    ``(kind, id)`` rows are left alone so a rerun is a no-op) and, with
    ``verify``, prove per-kind counts agree and every raw legacy column comes
    back from its entries row (``lossy_columns``). Run
    inside ``storage.transaction()`` so a failed verify leaves nothing behind.
    Returns {kind: {legacy, entries, inserted}}."""
    report: dict[str, dict[str, int]] = {}
    for et in EntityType:
        kind = et.value
        inserted = 0
        for row in storage.iter_entries(et):
            if storage.insert_entry(to_entry(et, row), if_absent=True, keep_id=True) is not None:
                inserted += 1
        legacy = storage.count_by_type(et)
        unified = storage.count_entries(kind)
        report[kind] = {"legacy": legacy, "entries": unified, "inserted": inserted}
        if not verify:
            continue
        if legacy != unified:
            raise EntriesBackfillError(
                f"{kind}: legacy rows {legacy} != entries rows {unified}")
        for raw in storage.iter_legacy_raw(et):
            got = storage.find_entry(kind, raw["id"])
            lost = ["the whole row"] if got is None else lossy_columns(et, raw, got)
            if lost:
                raise EntriesBackfillError(
                    f"{kind} #{raw['id']}: entries row does not reproduce the legacy row"
                    f" ({', '.join(lost)})")
    for kind in KINDS:
        storage.seed_entry_ids(kind)
    return report


# ---- raw legacy row check (#240) -----------------------------------------------

# How the engine reads an absent ('' or NULL) legacy value. These, the two
# flag columns, timestamps (compared as instants; text that does not parse
# reads as none) and refs_json (anything but a JSON list reads as none) are
# the only coercions; every other column must come back exactly.
LEGACY_DEFAULTS: dict[str, dict[str, Any]] = {
    "knowledge": {"kind": "finding", "status": "active", "hit_count": 0,
                  "reinforcement_count": 0},
    "negative": {"severity": "normal"},
    "error": {},
    "rule": {"status": "active", "scope": "conditional", "kind": "fact",
             "hit_count": 0, "reinforcement_count": 0, "correct_count": 0,
             "incorrect_count": 0, "importance": 0},
}
_FLAG_COLUMNS = frozenset({"pinned", "archived"})
_TIMESTAMP_COLUMNS = frozenset({
    "valid_until", "last_hit_at", "created_at", "updated_at", "archived_at"})
# Built from the other columns, so there is nothing to carry.
_DERIVED_COLUMNS = frozenset({"tsv"})
# Stored as an array or JSON on Postgres and as JSON text on SQLite (#251).
_JSON_COLUMNS = frozenset({"subject_keys", "governance_tags", "provenance"})
# Legacy columns entries has no home for. None today.
UNCARRIED_COLUMNS: dict[str, frozenset] = {}


def legacy_reading(kind: str, raw: dict) -> tuple[dict[str, Any], list[str]]:
    """A raw legacy row as the engine reads it, by the listed coercions and
    nothing else, plus the columns whose stored text it cannot read."""
    defaults = LEGACY_DEFAULTS[kind]
    out: dict[str, Any] = {}
    unread: list[str] = []
    for col, v in raw.items():
        if col in _DERIVED_COLUMNS or col in UNCARRIED_COLUMNS.get(kind, ()):
            continue
        if col == "refs_json":
            out["references"] = v if isinstance(v, list) else load_refs(v)
            if v and out["references"] is None:
                unread.append(col)
        elif col in _JSON_COLUMNS:
            out[col] = v
            if isinstance(v, str):
                try:
                    out[col] = json.loads(v)
                except ValueError:
                    out[col] = None
                    unread.append(col)
        elif col in _TIMESTAMP_COLUMNS:
            out[col] = _parse_dt(v)
            if v is not None and out[col] is None:
                unread.append(col)
        elif col in _FLAG_COLUMNS:
            out[col] = bool(v)
        elif col in defaults and v in (None, ""):
            out[col] = defaults[col]
        else:
            out[col] = v
    return out, unread


def lossy_columns(etype: EntityType, raw: dict, entry: Entry) -> list[str]:
    """Legacy columns of ``raw`` that do not come back from ``entry``."""
    kind = etype.value
    want, _ = legacy_reading(kind, raw)
    got = asdict(from_entry(entry))
    lost = []
    for col, v in want.items():
        name = "refs_json" if col == "references" else col
        if col not in got:
            lost.append(f"{name} (not carried)")
        elif got[col] != v:
            lost.append(name)
    lost.extend(f"{c} (not carried)" for c in sorted(UNCARRIED_COLUMNS.get(kind, ()))
                if raw.get(c) not in (None, "", [], {}))
    return lost


def unreadable(storage) -> list[str]:
    """Legacy values the engine has never been able to read (a timestamp that
    does not parse, a refs_json that is not a list). They read as none on both
    sides, so they are not a divergence; they would not survive #193."""
    out: list[str] = []
    for et in EntityType:
        for raw in storage.iter_legacy_raw(et):
            _, unread = legacy_reading(et.value, raw)
            if unread:
                out.append(f"{et.value} #{raw['id']}: {', '.join(unread)}")
    return out


def needs_backfill(storage) -> bool:
    """True when ``entries`` is empty while any legacy table has rows."""
    if any(storage.count_entries(k) for k in KINDS):
        return False
    return any(storage.count_by_type(et) for et in EntityType)


# ---- dual-write mirror (issue #180) -------------------------------------------

_ENTRY_COLUMNS: tuple[str, ...] = (
    "subkind", "title", "summary", "body", "tags", "project", "pinned", "status",
    "superseded_by", "valid_until", "hit_count", "last_hit_at",
    "reinforcement_count", "created_at", "updated_at", "source_classification",
    "facets",
)


def entry_fields(e: Entry) -> dict[str, Any]:
    """Every column of ``e`` except its identity, as ``update_entry`` kwargs."""
    return {k: getattr(e, k) for k in _ENTRY_COLUMNS}


# Columns update_entry may touch (#179); `facets` is stored as facets_json.
ENTRY_UPDATABLE = frozenset({
    "subkind", "title", "summary", "body", "tags", "project", "pinned", "status",
    "superseded_by", "valid_until", "hit_count", "last_hit_at",
    "reinforcement_count", "source_classification", "facets", "facets_json",
    "created_at", "updated_at", "facets_text",
})


def mirror_entry(storage, etype: EntityType, entry_id: int) -> str:
    """Re-project one legacy row into ``entries`` (legacy is authoritative in
    4.x). Idempotent. Call inside ``storage.transaction()`` so the legacy write
    and its mirror commit together. Returns inserted|updated|deleted|same."""
    kind = etype.value
    row = storage.find_by_id(etype, entry_id)
    if row is None:
        storage.delete_entry(kind, entry_id)
        return "deleted"
    want = to_entry(etype, row)
    got = storage.find_entry(kind, entry_id)
    if got is None:
        storage.insert_entry(want, keep_id=True)
        storage.seed_entry_ids(kind)
        return "inserted"
    if entry_hash(got) != entry_hash(want):
        storage.update_entry(kind, entry_id, **entry_fields(want))
        return "updated"
    return "same"


def returned_id(bound: dict, ret: Any) -> tuple:
    return (ret,)


def arg_ids(*names: str) -> Callable[[dict, Any], tuple]:
    return lambda bound, ret: tuple(bound[n] for n in names)


def mirrored(etype: Optional[EntityType], ids: Callable[[dict, Any], Iterable]):
    """Decorate a storage mutation so the rows it touched are re-projected into
    ``entries`` within the same transaction. ``ids`` picks the affected ids from
    the bound arguments and the return value; ``etype=None`` reads the kind from
    the ``entity_type`` argument."""
    def deco(fn):
        sig = inspect.signature(fn)

        @functools.wraps(fn)
        def wrapper(self, *args, **kwargs):
            with self.transaction():
                ret = fn(self, *args, **kwargs)
                bound = sig.bind(self, *args, **kwargs).arguments
                et = etype if etype is not None else bound["entity_type"]
                for eid in ids(bound, ret):
                    if eid is not None:
                        mirror_entry(self, et, eid)
            return ret
        return wrapper
    return deco


_INSERT_LEGACY: dict[str, str] = {
    "knowledge": "insert_knowledge",
    "negative": "insert_negative",
    "error": "insert_error",
    "rule": "insert_rule",
}


def insert_legacy(storage, etype: EntityType, row: Any) -> int:
    """Insert a legacy row of any kind (ids preserved when set). The adapter's
    mirror populates ``entries``."""
    return getattr(storage, _INSERT_LEGACY[etype.value])(row)


def divergence(storage) -> list[str]:
    """Every way ``entries`` disagrees with the legacy tables; [] when the two
    sides are identical row for row: the entries row is the projection of the
    legacy row, the projection keeps every raw legacy column, and the indexed
    ``facets_text`` is the one derived from the row."""
    out: list[str] = []
    for et in EntityType:
        kind = et.value
        legacy = storage.count_by_type(et)
        unified = storage.count_entries(kind)
        if legacy != unified:
            out.append(f"{kind}: legacy rows {legacy} != entries rows {unified}")
        raws = {r["id"]: r for r in storage.iter_legacy_raw(et)}
        indexed = storage.entries_facets_text(kind)
        for row in storage.iter_entries(et):
            got = storage.find_entry(kind, row.id)
            if got is None:
                out.append(f"{kind} #{row.id}: missing from entries")
                continue
            if entry_hash(got) != entry_hash(to_entry(et, row)):
                out.append(f"{kind} #{row.id}: entries row differs")
            elif row.id in raws:
                lost = lossy_columns(et, raws[row.id], got)
                if lost:
                    out.append(f"{kind} #{row.id}: entries does not keep {', '.join(lost)}")
            if (indexed.get(row.id) or "") != facets_text(got.subkind, got.facets, kind=kind):
                out.append(f"{kind} #{row.id}: facets_text is stale")
    return out


def reconcile(storage) -> dict[str, int]:
    """Make ``entries`` agree with the legacy tables, row by row, in one
    transaction. Runs at boot after the backfill so a missed mirror never
    outlives a restart. Returns {checked, inserted, updated, deleted}."""
    report = {"checked": 0, "inserted": 0, "updated": 0, "deleted": 0}
    with storage.transaction():
        for et in EntityType:
            kind = et.value
            unified_ids = [e.id for e in storage.iter_entries_unified(kind)]
            legacy_ids: set[int] = set()
            for row in storage.iter_entries(et):
                legacy_ids.add(row.id)
                report["checked"] += 1
                outcome = mirror_entry(storage, et, row.id)
                if outcome != "same":
                    report[outcome] += 1
            for eid in unified_ids:
                if eid not in legacy_ids:
                    storage.delete_entry(kind, eid)
                    report["deleted"] += 1
    return report
