"""The four old tables (``knowledge``, ``negative_knowledge``, ``errors``,
``rules``) as 4.x left them, and the one step that retires them (issue #193).

Under 4.x the old tables were the truth and ``entries`` a checked copy. The
first start of a later build on such a store runs ``contract``: it repairs
``entries`` from the old rows one last time, proves every old column comes
back from its entry, and only then drops the tables. Nothing else in the
engine reads them. ``old`` below is the adapter's reader for its own tables
(``iter_raw``, ``drop``).
"""
from __future__ import annotations

import json
from dataclasses import asdict, fields
from typing import Any

from .backends import EntityType, Entry, ErrorRow, KnowledgeRow, NegativeRow, RuleRow
from .entries import (
    EntriesBackfillError, _parse_dt, entry_fields, entry_hash, facets_text, from_entry, to_entry,
)
from .refs import load_refs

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


# kind -> the old table that held it
OLD_TABLE: dict[str, str] = {
    "knowledge": "knowledge", "negative": "negative_knowledge",
    "error": "errors", "rule": "rules",
}

_ROW: dict[str, Any] = {
    "knowledge": KnowledgeRow, "negative": NegativeRow, "error": ErrorRow, "rule": RuleRow,
}


def row_from_raw(kind: str, raw: dict) -> Any:
    """The typed row 4.x read from a raw old row."""
    reading, _ = legacy_reading(kind, raw)
    cls = _ROW[kind]
    names = {f.name for f in fields(cls)}
    return cls(**{k: v for k, v in reading.items() if k in names})


def _unreproduced(etype: EntityType, raw: dict, got: Entry | None) -> list[str]:
    return ["the whole row"] if got is None else lossy_columns(etype, raw, got)


def unreadable(old) -> list[str]:
    """Old values the engine has never been able to read (a timestamp that
    does not parse, a refs_json that is not a list). They read as none on both
    sides, so they are not a divergence; they do not survive the drop."""
    out: list[str] = []
    for et in EntityType:
        for raw in old.iter_raw(et.value):
            _, unread = legacy_reading(et.value, raw)
            if unread:
                out.append(f"{et.value} #{raw['id']}: {', '.join(unread)}")
    return out


def divergence(storage, old) -> list[str]:
    """Every way ``entries`` disagrees with the old tables; [] when the two
    sides are identical row for row."""
    out: list[str] = []
    for et in EntityType:
        kind = et.value
        raws = list(old.iter_raw(kind))
        unified = storage.count_entries(kind)
        if len(raws) != unified:
            out.append(f"{kind}: legacy rows {len(raws)} != entries rows {unified}")
        indexed = storage.entries_facets_text(kind)
        for raw in raws:
            rid = raw["id"]
            got = storage.find_entry(kind, rid)
            if got is None:
                out.append(f"{kind} #{rid}: missing from entries")
                continue
            if entry_hash(got) != entry_hash(to_entry(et, row_from_raw(kind, raw))):
                out.append(f"{kind} #{rid}: entries row differs")
            else:
                lost = lossy_columns(et, raw, got)
                if lost:
                    out.append(f"{kind} #{rid}: entries does not keep {', '.join(lost)}")
            if (indexed.get(rid) or "") != facets_text(got.subkind, got.facets, kind=kind):
                out.append(f"{kind} #{rid}: facets_text is stale")
    return out


def contract(storage, old) -> dict[str, dict[str, int]]:
    """Repair ``entries`` from the old tables, prove it reproduces them, then
    drop them. Call inside ``storage.transaction()``: a failed check raises
    ``EntriesBackfillError`` and leaves the store exactly as it was."""
    report: dict[str, dict[str, int]] = {}
    for et in EntityType:
        kind = et.value
        n = {"rows": 0, "inserted": 0, "updated": 0, "deleted": 0}
        raws = list(old.iter_raw(kind))
        ids = set()
        for raw in raws:
            want = to_entry(et, row_from_raw(kind, raw))
            ids.add(want.id)
            n["rows"] += 1
            got = storage.find_entry(kind, want.id)
            if got is None:
                storage.insert_entry(want, keep_id=True)
                n["inserted"] += 1
            elif entry_hash(got) != entry_hash(want):
                storage.update_entry(kind, want.id, touch=False, **entry_fields(want))
                n["updated"] += 1
        for eid in [e.id for e in storage.iter_entries_unified(kind)]:
            if eid not in ids:
                storage.delete_entry(kind, eid)
                n["deleted"] += 1
        unified = storage.count_entries(kind)
        if unified != len(raws):
            raise EntriesBackfillError(f"{kind}: legacy rows {len(raws)} != entries rows {unified}")
        for raw in raws:
            lost = _unreproduced(et, raw, storage.find_entry(kind, raw["id"]))
            if lost:
                raise EntriesBackfillError(
                    f"{kind} #{raw['id']}: entries row does not reproduce the legacy row"
                    f" ({', '.join(lost)})")
        storage.seed_entry_ids(kind)
        report[kind] = n
    old.drop()
    return report
