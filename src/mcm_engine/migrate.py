"""Adapter-agnostic storage migration (MCM2-11).

The migrator reads rows from a source StorageBackend and writes them to a
destination StorageBackend, preserving ids. After the bulk load, the
destination's ``bump_sequences()`` is called so future auto-generated ids
don't collide.

DSN format:
    sqlite:///path/to/knowledge.db
    postgres://user:pass@host:port/database
    postgresql://user:pass@host:port/database

The migrator is one-shot and refuses a non-empty destination by default
(use ``--force`` to override). On success, prints per-table counts.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from urllib.parse import urlparse

from .backends import Capability, EntityType, Entry, StorageBackend

_REPORT_FIELD: dict[str, str] = {
    "knowledge": "knowledge", "negative": "negative", "error": "errors", "rule": "rules",
}

_ENTITY_ORDER: tuple[EntityType, ...] = (
    # Order matters when foreign keys are enforced — independent tables
    # first. sessions before snapshots; everything before relations.
    EntityType.KNOWLEDGE,
    EntityType.NEGATIVE,
    EntityType.ERROR,
    EntityType.RULE,
)


@dataclass
class MigrationReport:
    """Per-table row counts of what was copied."""
    knowledge: int = 0
    negative: int = 0
    errors: int = 0
    rules: int = 0
    sessions: int = 0
    snapshots: int = 0
    relations: int = 0

    def total(self) -> int:
        return (self.knowledge + self.negative + self.errors + self.rules
                + self.sessions + self.snapshots + self.relations)


def open_storage(dsn: str) -> StorageBackend:
    """Resolve a DSN to a StorageBackend instance.

    SQLite: ``sqlite:///abs/path`` or ``sqlite:relative/path``.
    Postgres: ``postgresql://...`` (passed through to psycopg).
    """
    parsed = urlparse(dsn)
    scheme = parsed.scheme.lower()

    if scheme == "sqlite":
        # urlparse treats ``sqlite:///foo`` as netloc='' path='/foo' and
        # ``sqlite:foo`` as path='foo'. Both routes give us the path.
        path = parsed.path or parsed.netloc
        if dsn.startswith("sqlite:///"):
            # Absolute / leave as-is including leading /
            pass
        elif path.startswith("/"):
            # already absolute
            pass
        from .adapters.sqlite.storage import SqliteStorage
        return SqliteStorage(db_path=path)

    if scheme in ("postgres", "postgresql"):
        from .adapters.postgres.storage import PostgresStorage
        return PostgresStorage(dsn=dsn)

    raise ValueError(
        f"unknown DSN scheme '{scheme}' (expected sqlite:// or postgresql://)"
    )


def _is_destination_empty(dest: StorageBackend) -> bool:
    """True when every owned table has zero rows."""
    for et in EntityType:
        if dest.count_by_type(et) > 0:
            return False
    if dest.count_relations() > 0:
        return False
    if dest.count_snapshots() > 0:
        return False
    if dest.get_last_session() is not None:
        return False
    return True


class MigrationError(Exception):
    """The destination does not hold what the source held."""


def _comparable(e: Entry) -> dict:
    """An entry with an aware timestamp and a naive one for the same instant
    (Postgres and SQLite) made equal."""
    out = asdict(e)
    for k, v in out.items():
        if isinstance(v, datetime) and v.tzinfo is not None:
            out[k] = v.astimezone(timezone.utc).replace(tzinfo=None)
    return out


def _copy_kind(source: StorageBackend, dest: StorageBackend, et: EntityType) -> int:
    """Copy one kind's entries, ids kept, and compare every copy with its source."""
    kind = et.value
    n = 0
    for e in source.iter_entries_unified(kind):
        dest.insert_entry(e, keep_id=True)
        want = _comparable(e)
        got = dest.find_entry(kind, e.id)
        have = _comparable(got) if got is not None else {}
        lost = sorted(c for c in want if c not in have or have[c] != want[c])
        if lost:
            raise MigrationError(
                f"{kind} #{e.id}: the destination does not keep {', '.join(lost)}")
        n += 1
    return n


def migrate(
    source: StorageBackend,
    dest: StorageBackend,
    *,
    force: bool = False,
) -> MigrationReport:
    """Copy every row from ``source`` to ``dest`` with ids and every column
    preserved; each entry is read back and compared with its source row.

    Raises ValueError if dest is non-empty and force=False, MigrationError if
    a copied entry differs from its source.
    """
    source.ensure_schema()
    dest.ensure_schema()

    if not _is_destination_empty(dest):
        if not force:
            raise ValueError(
                "destination is non-empty; pass force=True to overwrite. "
                "WARNING: this implementation does not TRUNCATE the dest. "
                "To start fresh, drop and recreate the destination tables "
                "before invoking migrate()."
            )

    report = MigrationReport()

    for et in _ENTITY_ORDER:
        field = _REPORT_FIELD[et.value]
        setattr(report, field, _copy_kind(source, dest, et))

    # Sessions before snapshots (FK).
    for row in source.iter_sessions():
        dest.insert_session(row)
        report.sessions += 1

    for row in source.iter_snapshots():
        dest.insert_snapshot(row)
        report.snapshots += 1

    # Relations last — referenced rows must exist by the time we get here.
    for row in source.iter_relations():
        result = dest.insert_relation(row)
        # On UNIQUE collision insert_relation returns None; with a fresh
        # dest that shouldn't happen, but ignore quietly if it does.
        if result is not None:
            report.relations += 1

    # Who made which link (#404); ids kept, so bump_sequences below covers them.
    if all(Capability.RELATION_ORIGIN in getattr(s, "capabilities", ()) for s in (source, dest)):
        for origin in source.list_relation_origins():
            dest.copy_relation_origin(origin)

    # What the judge answered (#404), in id order; the destination numbers them again.
    if all(Capability.RUMINATE_VERDICTS in getattr(s, "capabilities", ()) for s in (source, dest)):
        dest.record_verdicts(source.list_verdicts())

    # Enrolled clients (#438), ids and revocations kept; pairing tokens are not carried.
    if all(Capability.CLIENT_REGISTRY in getattr(s, "capabilities", ()) for s in (source, dest)):
        for client in source.list_clients():
            dest.copy_client(client)

    # Advance every IDENTITY past MAX(id) so future inserts don't collide.
    dest.bump_sequences()
    return report


def format_report(report: MigrationReport) -> str:
    lines = [
        f"  knowledge:  {report.knowledge}",
        f"  negative:   {report.negative}",
        f"  errors:     {report.errors}",
        f"  rules:      {report.rules}",
        f"  sessions:   {report.sessions}",
        f"  snapshots:  {report.snapshots}",
        f"  relations:  {report.relations}",
        f"  ----------",
        f"  total:      {report.total()}",
    ]
    return "\n".join(lines)
