"""Embedded SQLite SearchBackend.

FTS5 across the four searchable tables (knowledge, negative, errors,
rules) with a LIKE fallback per the existing engine behavior. Returns
SearchHit dataclasses; the Python composite scorer (engine-side) is the
caller's responsibility — this adapter only contributes the lexical
score per the inventory's high-priority finding.

Hit-counting (the inline UPDATE-after-SELECT pattern) does NOT happen
here. Counter writes are CounterStore's concern; this adapter is
read-only.
"""
from __future__ import annotations

import sqlite3
from typing import Any, Optional

from ...backends import (
    CONTRACT_VERSION,
    Capability,
    EntityType,
    SearchHit,
)
from ...db import KnowledgeDB, atomic as _atomic, build_fts_queries, build_like_patterns, sanitize_fts
from ...entries import KINDS
from ...schema import entries_fts_table

UNPARSED = ("fts5:", "no such column", "unterminated string", "unknown special query", "malformed match")


def _unparsed(e: sqlite3.OperationalError) -> bool:
    """Whether the index refused the query's wording; anything else is the store failing."""
    return any(s in str(e).lower() for s in UNPARSED)


class SqliteSearch:
    """SearchBackend on the embedded SQLite reference."""

    CONTRACT_VERSION: int = CONTRACT_VERSION
    capabilities: set[Capability] = set()

    def __init__(self, db_path: str | Any = ":memory:", db: Optional[KnowledgeDB] = None):
        self._db = db if db is not None else KnowledgeDB(db_path)

    def search_entries(
        self,
        query: str,
        *,
        kinds: Optional[set[str]] = None,
        limit: int = 10,
        project: Optional[str] = None,
        caller: Optional[str] = None,
    ) -> list[SearchHit]:
        """One FTS5 query per kind over that kind's entries index (#192)."""
        hits: list[SearchHit] = []
        for kind in (sorted(kinds) if kinds else list(KINDS)):
            hits.extend(self._search_kind(kind, query, limit=limit, project=project))
        if kinds is None or len(kinds) > 1:
            hits.sort(key=lambda h: h.score, reverse=True)
        return hits[:limit]

    def _search_kind(
        self, kind: str, query: str, *, limit: int, project: Optional[str],
    ) -> list[SearchHit]:
        fts = entries_fts_table(kind)
        proj_clause = ""
        proj_params: tuple = ()
        if project is not None:
            proj_clause = "AND (e.project = ? OR e.project IS NULL OR e.project = '')"
            proj_params = (project,)
        rows: list[sqlite3.Row] = []
        for fts_q in build_fts_queries(query):
            try:
                rows = self._db.execute(
                    "SELECT e.id AS id, e.pinned AS pinned, rank AS fts_rank, "
                    f"snippet({fts}, -1, '', '', '…', 10) AS snip "
                    f"FROM {fts} f JOIN entries e ON e.kind = ? AND e.id = f.rowid "
                    f"WHERE {fts} MATCH ? {proj_clause} "
                    "ORDER BY rank, e.id DESC LIMIT ?",
                    (kind, fts_q, *proj_params, limit),
                ).fetchall()
                if rows:
                    break
            except sqlite3.OperationalError as e:
                if not _unparsed(e):
                    raise
                continue
        like_patterns = build_like_patterns(query)
        if not rows and like_patterns:
            like_cols = ("title", "summary", "body", "tags", "facets_text")
            clauses: list[str] = []
            params: list[Any] = []
            for pat in like_patterns:
                clauses.append("(" + " OR ".join(f"e.{c} LIKE ?" for c in like_cols) + ")")
                params.extend([pat] * len(like_cols))
            rows = self._db.execute(
                "SELECT e.id AS id, e.pinned AS pinned, NULL AS fts_rank, "
                f"NULL AS snip FROM entries e WHERE ({' OR '.join(clauses)}) "
                f"AND e.kind = ? {proj_clause} ORDER BY e.id DESC LIMIT ?",
                (*params, kind, *proj_params, limit),
            ).fetchall()
        hits: list[SearchHit] = []
        for r in rows:
            raw_rank = r["fts_rank"]
            snip = r["snip"]
            hits.append(SearchHit(
                entity_type=EntityType(kind),
                entity_id=r["id"],
                score=(-float(raw_rank)) if raw_rank is not None else 0.5,
                is_pinned=bool(r["pinned"]),
                is_stale=False,
                counters_snapshot={},
                row=None,
                snippet=(snip.strip() or None) if snip else None,
            ))
        return hits

    @_atomic
    def reindex(self, entity_type: Optional[EntityType] = None) -> None:
        """Rebuild the FTS5 indexes over ``entries``."""
        kinds = [entity_type.value] if entity_type else list(KINDS)
        for kind in kinds:
            fts = entries_fts_table(kind)
            self._db.execute_write(f"INSERT INTO {fts}({fts}) VALUES('rebuild')")
        self._db.commit()

    def search_plugin(
        self,
        scope: Any,
        query: str,
        limit: int = 10,
        *,
        caller: Optional[str] = None,
    ) -> list[str]:
        """Search a plugin's table per the SearchScope descriptor.

        MCM2-07: this is the new home for what used to live as
        SearchScope.search. The plugin layer carries only metadata; this
        adapter owns the SQL.
        """
        fts_query = sanitize_fts(query)
        like_pattern = f"%{query}%"
        rows: list[sqlite3.Row] = []

        # Try FTS5 first when the scope declares one.
        if scope.fts_table and scope.fts_columns:
            try:
                cols = ", ".join(f"b.{c}" for c in scope.display_columns)
                rows = self._db.execute(
                    f"SELECT {cols} FROM {scope.fts_table} f "
                    f"JOIN {scope.base_table} b ON f.rowid = b.id "
                    f"WHERE {scope.fts_table} MATCH ? ORDER BY rank LIMIT ?",
                    (fts_query, limit),
                ).fetchall()
            except sqlite3.OperationalError as e:
                if not _unparsed(e):
                    raise
                rows = []

        # LIKE fallback.
        if not rows and scope.like_columns:
            conditions = " OR ".join(f"{c} LIKE ?" for c in scope.like_columns)
            cols = ", ".join(scope.display_columns)
            params = tuple(like_pattern for _ in scope.like_columns) + (limit,)
            rows = self._db.execute(
                f"SELECT {cols} FROM {scope.base_table} WHERE {conditions} LIMIT ?",
                params,
            ).fetchall()

        results: list[str] = []
        for r in rows:
            if scope.format_fn:
                results.append(scope.format_fn(r))
            else:
                vals = [str(r[c]) for c in scope.display_columns if r[c]]
                results.append(f"[{scope.label}] {' | '.join(vals)}")
        return results

    # ---- internals ----
