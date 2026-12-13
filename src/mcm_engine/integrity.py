"""What the database enforces about ``entries`` and ``relations`` (#272), and
the one start that brings an existing store under those rules.

A row the new rules would reject is repaired the way the rule's own action
would have done it, or, where there is no single right repair, stops the start
with nothing changed. ``preflight`` runs that start without keeping it.
"""
from __future__ import annotations

import json
import tempfile
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

from .schema import (
    CORE_VERSION, ENTRY_KINDS, ENTRY_STATUSES, INTEGRITY_ENTRIES_SQL as ENTRIES_SQL,
    INTEGRITY_RELATIONS_SQL as RELATIONS_SQL, VERSION_SQL,
)

STATUSES: tuple[str, ...] = ENTRY_STATUSES
RECALLED = "recalled"  # a status until #275; such a row is moved, not refused

class IntegrityRefused(Exception):
    """Rows with no single right repair. Nothing was changed."""

    def __init__(self, problems: list[str]):
        self.problems = problems
        shown = "\n  ".join(problems[:20])
        more = f"\n  and {len(problems) - 20} more" if len(problems) > 20 else ""
        super().__init__(
            f"{len(problems)} row(s) break a rule this version enforces and have no "
            f"single right repair; nothing was changed:\n  {shown}{more}")


@dataclass
class Report:
    repairs: list[str] = field(default_factory=list)
    refusals: list[str] = field(default_factory=list)
    summary: dict[str, int] = field(default_factory=dict)
    named: list[str] = field(default_factory=list)  # repairs that removed something


def _facets_ok(raw: Any) -> bool:
    if raw is None or isinstance(raw, dict):
        return True
    try:
        return isinstance(json.loads(raw), dict)
    except (TypeError, ValueError):
        return False


def inspect(storage) -> tuple[Report, list[Callable[[], None]]]:
    """Every row against every rule. Reads only; returns the report and the
    repairs as calls to make."""
    report, fixes, what = Report(), [], Counter()
    entries = storage._select(ENTRIES_SQL)
    # A row recalled before #275 moves to quarantine, so it counts as absent:
    # what points at it is repaired like any other dangling reference.
    recalled = [(e["kind"], e["id"]) for e in entries if e["status"] == RECALLED]
    keys = {(e["kind"], e["id"]) for e in entries} - set(recalled)

    def repair(label: str, text: str, fix: Callable[[], None], *, named: bool = False) -> None:
        report.repairs.append(text)
        if named:
            report.named.append(text)
        what[label] += 1
        fixes.append(fix)

    for kind, eid in recalled:
        repair("recalled rule moved to quarantine",
               f"{kind} #{eid}: recalled before this version; moved to quarantine",
               lambda k=kind, i=eid: storage.quarantine_entry(
                   k, i, by="upgrade", reason="recalled before the quarantine table existed"),
               named=True)

    for e in entries:
        kind, eid = e["kind"], e["id"]
        name = f"{kind} #{eid}"
        if (kind, eid) in recalled:
            continue
        if kind not in ENTRY_KINDS:
            report.refusals.append(f"{name}: kind {kind!r} is not one of {', '.join(ENTRY_KINDS)}")
            continue
        if e["status"] not in STATUSES:
            report.refusals.append(
                f"{name}: status {e['status']!r} is not one of {', '.join(STATUSES)}")
        if e["facets_json"] == "":
            repair("empty facets set to {}", f"{name}: facets empty; set to {{}}",
                   lambda k=kind, i=eid: storage.update_entry(k, i, touch=False, facets={}))
        elif not _facets_ok(e["facets_json"]):
            report.refusals.append(f"{name}: facets are not a JSON object")
        created, updated = e["created_at"], e["updated_at"]
        if created is None and updated is None:
            repair("created_at and updated_at set to the time of the upgrade",
                   f"{name}: no created_at and no updated_at; both set to the time of this upgrade",
                   lambda k=kind, i=eid: storage.update_entry(
                       k, i, touch=False, created_at=storage._now(), updated_at=storage._now()),
                   named=True)
        elif created is None:
            repair("created_at set to updated_at",
                   f"{name}: created_at missing; set to updated_at",
                   lambda k=kind, i=eid, v=updated: storage.update_entry(
                       k, i, touch=False, created_at=v))
        elif updated is None:
            repair("updated_at set to created_at",
                   f"{name}: updated_at missing; set to created_at",
                   lambda k=kind, i=eid, v=created: storage.update_entry(
                       k, i, touch=False, updated_at=v))
        target = e["superseded_by"]
        if target is not None and (kind, target) not in keys:
            repair("superseded_by cleared",
                   f"{name}: superseded_by {target} names no {kind}; cleared",
                   lambda k=kind, i=eid: storage.update_entry(
                       k, i, touch=False, superseded_by=None), named=True)

    for r in storage._select(RELATIONS_SQL):
        name = f"relation #{r['id']}"
        bad = [f"{end} type {r[end + '_type']!r}" for end in ("source", "target")
               if r[end + "_type"] not in ENTRY_KINDS]
        if bad:
            report.refusals.append(f"{name}: {' and '.join(bad)} is not an entry kind")
            continue
        gone = [f"{r[end + '_type']} #{r[end + '_id']}" for end in ("source", "target")
                if (r[end + "_type"], r[end + "_id"]) not in keys]
        if gone:
            repair("relation deleted",
                   f"{name}: {' and '.join(gone)} does not exist; relation deleted",
                   lambda i=r["id"]: storage._delete_relation_id(i), named=True)
    report.summary = dict(what)
    return report, fixes


def enforce(storage) -> Report:
    """Inside ``storage.transaction()``: refuse, or repair and report."""
    report, fixes = inspect(storage)
    if report.refusals:
        raise IntegrityRefused(report.refusals)
    for fix in fixes:
        fix()
    return report


def repair_log(report: Report) -> list[str]:
    """Start-up lines: a count per kind of repair, and by name each repair
    that removed or invented something."""
    return ([f"integrity (#272): {n} x {what}" for what, n in sorted(report.summary.items())]
            + [f"integrity (#272): {r}" for r in report.named])


def schema_version(storage) -> Optional[int]:
    """The schema version a store says it has, or None if it has none."""
    try:
        with storage.transaction():
            rows = storage._select(VERSION_SQL)
    except Exception:
        return None
    return rows[0]["version"] if rows else None


# ---- the dry run ------------------------------------------------------------------

@dataclass
class Preflight:
    ok: bool = False
    from_version: Optional[int] = None
    to_version: int = CORE_VERSION
    repairs: list[str] = field(default_factory=list)
    refusals: list[str] = field(default_factory=list)
    summary: dict[str, int] = field(default_factory=dict)
    named: list[str] = field(default_factory=list)
    counts: dict[str, int] = field(default_factory=dict)
    error: Optional[str] = None
    seconds: float = 0.0


def _counts(storage) -> dict[str, int]:
    return {k: storage.count_entries(k) for k in ENTRY_KINDS}


def _ran(out: Preflight, start: Callable[[], tuple[Report, dict[str, int]]]) -> None:
    import time
    t0 = time.monotonic()
    try:
        report, out.counts = start()
        out.repairs, out.summary = list(report.repairs), dict(report.summary)
        out.named = list(report.named)
        out.ok = True
    except IntegrityRefused as e:
        out.refusals = list(e.problems)
    except Exception as e:  # any other reason the start would fail is the answer
        out.error = f"{type(e).__name__}: {e}"
    out.seconds = round(time.monotonic() - t0, 2)


def _preflight_sqlite(path: str) -> Preflight:
    from .adapters.sqlite.storage import SqliteStorage, private_copy

    out = Preflight()
    with tempfile.TemporaryDirectory(prefix="mcm-preflight-") as tmp:
        copy = str(Path(tmp) / "store.sqlite")
        out.from_version = private_copy(path, copy)
        storage = SqliteStorage(db_path=copy)

        def start():
            storage.ensure_schema()
            return storage.integrity_report, _counts(storage)

        try:
            _ran(out, start)
        finally:
            storage._db.close()
    return out


def _preflight_postgres(dsn: str) -> Preflight:
    from .adapters.postgres._pool import make_pool
    from .adapters.postgres.storage import PostgresStorage

    out = Preflight()
    storage = PostgresStorage(dsn=dsn, pool=make_pool(dsn))
    try:
        out.from_version = schema_version(storage)

        def start():
            seen: dict[str, Any] = {}
            storage.ensure_schema(dry_run=lambda: seen.update(counts=_counts(storage)))
            return storage.integrity_report, seen["counts"]

        _ran(out, start)
    finally:
        storage.close()
    return out


def preflight(store: str) -> Preflight:
    """Run the start this version would make on ``store`` and keep none of it:
    Postgres in one transaction that is rolled back, SQLite on a private copy."""
    if store.startswith(("postgres://", "postgresql://")):
        return _preflight_postgres(store)
    path = store[len("sqlite:///"):] if store.startswith("sqlite:///") else store
    return _preflight_sqlite(path)
