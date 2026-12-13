"""Postgres CounterStore (MCM2-13b).

Same shape as SqliteCounters: write-through to entry-row columns on the
six entity tables. Demonstrates that the CounterStore contract is
product-agnostic by reusing the same single-row-update strategy against
a different durable store.

Counter shape per entity type matches SqliteCounters exactly. The only
real difference is timestamps (Postgres ``TIMESTAMPTZ now()`` vs SQLite
``datetime('now')``) and booleans (real ``BOOLEAN`` vs ``INTEGER 0/1``).
"""
from __future__ import annotations

from typing import TYPE_CHECKING, Any, Optional

if TYPE_CHECKING:
    import psycopg

from ._pool import pooled_adapter, resolve_pool

from ...backends import (
    CONTRACT_VERSION,
    Capability,
    EntityType,
    MissingDependencyError,
)
from ...entries import FACET_COUNTERS as _FACET_COUNTERS


# The name each kind's counters were documented under; kept for error text.
_TABLE: dict[EntityType, str] = {
    EntityType.KNOWLEDGE: "knowledge",
    EntityType.NEGATIVE:  "negative_knowledge",
    EntityType.ERROR:     "errors",
    EntityType.RULE:      "rules",
}

_COUNTER_COLUMNS: dict[str, set[str]] = {
    "knowledge":          {"hit_count", "reinforcement_count", "pinned", "last_hit_at"},
    "rules":              {"hit_count", "reinforcement_count", "pinned", "last_hit_at",
                           "correct_count", "incorrect_count"},
    "negative_knowledge": {"pinned"},
    "errors":             {"pinned"},
}
_FACETS = "COALESCE(NULLIF(facets_json, ''), '{}')::jsonb"


def _value_sql(col: str) -> str:
    return f"COALESCE(({_FACETS} ->> '{col}')::int, 0)" if col in _FACET_COUNTERS else col


@pooled_adapter
class PostgresCounters:
    """CounterStore on Postgres — write-through to entry-row columns.

    Each method borrows a connection from the pool for its duration (issue #83),
    so the connection is never driven by two threads at once and increments run
    concurrently. ``self._conn`` resolves to the borrowed connection."""

    CONTRACT_VERSION: int = CONTRACT_VERSION
    capabilities: set[Capability] = set()

    def __init__(
        self,
        dsn: str,
        *,
        conn: Optional["psycopg.Connection"] = None,
        pool: Any = None,
    ):
        try:
            import psycopg  # noqa: F401
        except ImportError as e:
            raise MissingDependencyError(
                "PostgresCounters requires psycopg. "
                "Install with: pip install 'mcm-engine[postgres]'"
            ) from e
        self._dsn = dsn
        self._pool = resolve_pool(dsn, conn=conn, pool=pool)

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
        with self._conn.cursor() as cur:
            if col == "last_hit_at":
                cur.execute("UPDATE entries SET last_hit_at = now() WHERE kind = %s AND id = %s", key)
            elif col == "pinned":
                # pinned is BOOLEAN: increment-by-1 is "set true".
                cur.execute("UPDATE entries SET pinned = TRUE WHERE kind = %s AND id = %s", key)
            elif col in _FACET_COUNTERS:
                cur.execute(
                    f"UPDATE entries SET facets_json = jsonb_set({_FACETS}, %s, "
                    f"to_jsonb({_value_sql(col)} + %s))::text WHERE kind = %s AND id = %s",
                    ([col], by, *key))
            else:
                cur.execute(
                    f"UPDATE entries SET {col} = {col} + %s WHERE kind = %s AND id = %s",
                    (by, *key))
        self._conn.commit()

    def get(self, entity_type: EntityType, entity_id: int) -> dict[str, Any]:
        cols = sorted(_COUNTER_COLUMNS[_TABLE[entity_type]])
        select = ", ".join(f"{_value_sql(c)} AS {c}" for c in cols)
        with self._conn.cursor() as cur:
            cur.execute(f"SELECT {select} FROM entries WHERE kind = %s AND id = %s",
                        (entity_type.value, entity_id))
            row = cur.fetchone()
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
        with self._conn.cursor() as cur:
            cur.execute(
                f"SELECT id, {_value_sql(col)} AS value FROM entries WHERE kind = %s "
                "ORDER BY value DESC NULLS LAST, id LIMIT %s",
                (entity_type.value, k))
            rows = cur.fetchall()
        return [(r["id"], float(r["value"] or 0)) for r in rows]

    def flush(self) -> None:
        # Write-through, no buffered state.
        return None

    def last_flushed_snapshot(
        self, entity_type: EntityType, entity_id: int,
    ) -> dict[str, Any]:
        return self.get(entity_type, entity_id)
