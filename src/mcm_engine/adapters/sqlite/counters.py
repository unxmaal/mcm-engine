"""Embedded SQLite CounterStore.

In the embedded reference, counters live on the entry row itself —
matching today's mcm-engine behavior. `increment` does UPDATE col = col + 1
on the entity table; `get` reads the snapshot back. Adapters that want
to live off-row (Redis, dedicated Postgres table) implement their own
flush semantics.
"""
from __future__ import annotations

from typing import Any, Optional

from ...backends import CONTRACT_VERSION, Capability, EntityType
from ...db import KnowledgeDB
from ...entries import FACET_COUNTERS as _FACET_COUNTERS


_TABLE: dict[EntityType, str] = {
    EntityType.KNOWLEDGE: "knowledge",
    EntityType.NEGATIVE:  "negative_knowledge",
    EntityType.ERROR:     "errors",
    EntityType.RULE:      "rules",
}

# Which counter columns each table actually exposes. negative + errors
# only have `pinned`; knowledge + rules have the full set.
_COUNTER_COLUMNS: dict[str, set[str]] = {
    "knowledge":          {"hit_count", "reinforcement_count", "pinned", "last_hit_at"},
    "rules":              {"hit_count", "reinforcement_count", "pinned", "last_hit_at",
                           "correct_count", "incorrect_count"},
    "negative_knowledge": {"pinned"},
    "errors":             {"pinned"},
}


def _value_sql(col: str) -> str:
    if col in _FACET_COUNTERS:
        return f"COALESCE(json_extract(facets_json, '$.{col}'), 0)"
    return col


class SqliteCounters:
    """CounterStore on the embedded SQLite reference.

    Counters are columns on the entry row; writes are synchronous
    (write-through). last_flushed_snapshot is identical to live data
    because there is no flush window in this adapter.
    """

    CONTRACT_VERSION: int = CONTRACT_VERSION
    capabilities: set[Capability] = set()

    def __init__(self, db_path: str | Any = ":memory:", db: Optional[KnowledgeDB] = None):
        self._db = db if db is not None else KnowledgeDB(db_path)

    def _resolve_column(self, entity_type: EntityType, counter_name: str) -> str:
        table = _TABLE[entity_type]
        cols = _COUNTER_COLUMNS[table]
        if counter_name not in cols:
            raise ValueError(
                f"{table} has no counter column {counter_name!r}. "
                f"Valid for this entity_type: {sorted(cols)}"
            )
        return counter_name

    def increment(
        self,
        entity_type: EntityType,
        entity_id: int,
        counter_name: str,
        by: int = 1,
    ) -> None:
        col = self._resolve_column(entity_type, counter_name)
        key = (entity_type.value, entity_id)
        with self._db.transaction():
            if col == "last_hit_at":
                self._db.execute_write(
                    "UPDATE entries SET last_hit_at = datetime('now') WHERE kind = ? AND id = ?", key)
            elif col == "pinned":
                self._db.execute_write(
                    "UPDATE entries SET pinned = 1 WHERE kind = ? AND id = ?", key)
            elif col in _FACET_COUNTERS:
                self._db.execute_write(
                    "UPDATE entries SET facets_json = json_set(COALESCE(facets_json, '{}'), ?, "
                    f"{_value_sql(col)} + ?) WHERE kind = ? AND id = ?",
                    (f"$.{col}", by, *key))
            else:
                self._db.execute_write(
                    f"UPDATE entries SET {col} = COALESCE({col}, 0) + ? WHERE kind = ? AND id = ?",
                    (by, *key))

    def get(self, entity_type: EntityType, entity_id: int) -> dict[str, Any]:
        cols = sorted(_COUNTER_COLUMNS[_TABLE[entity_type]])
        select = ", ".join(f"{_value_sql(c)} AS {c}" for c in cols)
        row = self._db.execute(
            f"SELECT {select} FROM entries WHERE kind = ? AND id = ?",
            (entity_type.value, entity_id)).fetchone()
        if row is None:
            return {}
        return {c: bool(row[c]) if c == "pinned" else row[c] for c in cols}

    def top_by(
        self,
        entity_type: EntityType,
        counter_name: str,
        k: int,
    ) -> list[tuple[int, float]]:
        col = self._resolve_column(entity_type, counter_name)
        rows = self._db.execute(
            f"SELECT id, {_value_sql(col)} AS value FROM entries WHERE kind = ? "
            "ORDER BY value DESC, id LIMIT ?",
            (entity_type.value, k),
        ).fetchall()
        return [(r["id"], float(r["value"] or 0)) for r in rows]

    def flush(self) -> None:
        # Write-through; no buffered state.
        return None

    def last_flushed_snapshot(
        self, entity_type: EntityType, entity_id: int
    ) -> dict[str, Any]:
        # Identical to live for the embedded reference.
        return self.get(entity_type, entity_id)
