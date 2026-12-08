"""Postgres SearchBackend (MCM2-15a).

Uses the ``tsvector`` generated columns + GIN indexes from
PostgresStorage's DDL. Scoring via ``ts_rank_cd``. Returns SearchHit
dataclasses with score normalized higher-better (ts_rank_cd is already
non-negative-higher-better, so no flip needed at this boundary; see
``rules/mcm2/search-adapter-contract-normalize-composite-rank-sign-at-the-boundary.md``).

For LIKE fallback: when ``plainto_tsquery`` returns an empty tsquery
(e.g. the query is all stopwords or special characters), fall back to
an ILIKE scan across the natural-language columns.
"""
from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any, Optional

if TYPE_CHECKING:
    import psycopg

from ._pool import pooled_adapter, resolve_pool

from ...backends import (
    CONTRACT_VERSION,
    Capability,
    EntityType,
    MissingDependencyError,
    SearchHit,
)
from ...entries import KINDS


# Per-entity table + LIKE-fallback columns (mirrors SqliteSearch._FTS).
_QUERY_MODES = ("strict", "natural")

# Bare word tokens for the natural-mode OR fallback. Stripping to word chars
# keeps the OR string a valid `to_tsquery` input (no operator/special-char
# syntax errors); the 'english' config lowercases and stems each lexeme and
# drops stopwords, so a stopword-only OR string yields an empty tsquery that
# matches nothing (falling through to the LIKE fallback) rather than erroring.
_WORD_RE = re.compile(r"[A-Za-z0-9]+")


def _or_tsquery_text(query: str) -> str:
    """Build an OR-joined tsquery string ('a | b | c') from raw user input, or
    '' when there are no word tokens. Used only by natural mode's fallback."""
    return " | ".join(_WORD_RE.findall(query))


# ts_headline markers must be quoted empties: an unquoted `StartSel=,` reads
# the comma as the marker and every matched term comes back as `,term,` (#197).
_HL_OPTS = 'StartSel="", StopSel="", MaxFragments=1, MaxWords=14, MinWords=4'

_TABLES: dict[EntityType, dict[str, Any]] = {
    EntityType.KNOWLEDGE: {
        "table": "knowledge",
        "like_columns": ["topic", "summary", "detail", "tags"],
    },
    EntityType.NEGATIVE: {
        "table": "negative_knowledge",
        "like_columns": ["category", "what_failed", "why_failed"],
    },
    EntityType.ERROR: {
        "table": "errors",
        "like_columns": ["pattern", "context", "root_cause"],
    },
    EntityType.RULE: {
        "table": "rules",
        "like_columns": ["title", "keywords", "description", "category"],
    },
}


@pooled_adapter
class PostgresSearch:
    """SearchBackend on Postgres tsvector + ts_rank_cd.

    Each method borrows a connection from the pool for its duration (issue #83).
    ``self._conn`` resolves to the borrowed connection."""

    CONTRACT_VERSION: int = CONTRACT_VERSION
    capabilities: set[Capability] = set()

    def __init__(
        self,
        dsn: str,
        *,
        conn: Optional["psycopg.Connection"] = None,
        pool: Any = None,
        query_mode: str = "strict",
    ):
        try:
            import psycopg  # noqa: F401
        except ImportError as e:
            raise MissingDependencyError(
                "PostgresSearch requires psycopg. "
                "Install with: pip install 'mcm-engine[postgres]'"
            ) from e
        self._dsn = dsn
        self._pool = resolve_pool(dsn, conn=conn, pool=pool)
        # #107 query_mode (postgres-only, default 'strict'):
        #   strict  — plainto_tsquery AND-match, today's behavior. Every term
        #             must hit; a natural-language phrase returns nothing.
        #   natural — try strict first (precise queries stay precise), and ONLY
        #             when strict returns nothing, retry OR-ranked (a | b | c
        #             ordered by ts_rank_cd) so the phrase returns its best
        #             rows. Turning it on can only add results, never remove.
        # An unknown value coerces to 'strict' — a config typo fails safe.
        self._query_mode = query_mode if query_mode in _QUERY_MODES else "strict"

    @property
    def query_mode(self) -> str:
        return self._query_mode

    def search(
        self,
        query: str,
        *,
        entity_types: Optional[set[EntityType]] = None,
        limit: int = 10,
        project: Optional[str] = None,
        caller: Optional[str] = None,
        fallback: bool = True,
    ) -> list[SearchHit]:
        """``fallback=False`` holds natural mode's OR retry back, so a caller
        searching several scopes can loosen once for the whole query (#201)."""
        targets = entity_types if entity_types is not None else set(EntityType)
        hits: list[SearchHit] = []
        for etype in targets:
            hits.extend(self._search_one(etype, query, limit=limit, project=project, fallback=fallback))
        hits.sort(key=lambda h: h.score, reverse=True)
        return hits[:limit]

    def search_entries(
        self,
        query: str,
        *,
        kinds: Optional[set[str]] = None,
        limit: int = 10,
        project: Optional[str] = None,
        caller: Optional[str] = None,
        fallback: bool = True,
    ) -> list[SearchHit]:
        """Issue #181: one tsvector query over entries, kind-filtered. Same
        strict -> natural -> ILIKE ladder as the per-table path."""
        targets = sorted(kinds) if kinds else list(KINDS)
        proj_clause = ""
        proj_params: tuple = ()
        if project is not None:
            proj_clause = "AND (project = %s OR project IS NULL OR project = '')"
            proj_params = (project,)
        like_cols = ("title", "summary", "body", "tags", "facets_text")
        doc_expr = "concat_ws(' ', " + ", ".join(like_cols) + ")"
        hl_opts = _HL_OPTS
        with self._conn.cursor() as cur:
            cur.execute(
                "SELECT kind, id, pinned, "
                "  ts_rank_cd(tsv, plainto_tsquery('english', %s)) AS rank, "
                f"  ts_headline('english', {doc_expr}, "
                "              plainto_tsquery('english', %s), %s) AS snip "
                "FROM entries "
                f"WHERE tsv @@ plainto_tsquery('english', %s) AND kind = ANY(%s) {proj_clause} "
                "ORDER BY rank DESC LIMIT %s",
                (query, query, hl_opts, query, targets, *proj_params, limit),
            )
            rows = cur.fetchall()
        if not rows and fallback and self._query_mode == "natural":
            or_text = _or_tsquery_text(query)
            if or_text:
                with self._conn.cursor() as cur:
                    cur.execute(
                        "SELECT kind, id, pinned, "
                        "  ts_rank_cd(tsv, to_tsquery('english', %s)) AS rank, "
                        f"  ts_headline('english', {doc_expr}, "
                        "              to_tsquery('english', %s), %s) AS snip "
                        "FROM entries "
                        f"WHERE tsv @@ to_tsquery('english', %s) AND kind = ANY(%s) {proj_clause} "
                        "ORDER BY rank DESC LIMIT %s",
                        (or_text, or_text, hl_opts, or_text, targets, *proj_params, limit),
                    )
                    rows = cur.fetchall()
        if not rows:
            conditions = " OR ".join(f"{c} ILIKE %s" for c in like_cols)
            like_pattern = f"%{query}%"
            with self._conn.cursor() as cur:
                cur.execute(
                    "SELECT kind, id, pinned, 0.5::float8 AS rank, NULL::text AS snip "
                    f"FROM entries WHERE ({conditions}) AND kind = ANY(%s) {proj_clause} "
                    "ORDER BY id DESC LIMIT %s",
                    (*(like_pattern for _ in like_cols), targets, *proj_params, limit),
                )
                rows = cur.fetchall()
        return [
            SearchHit(
                entity_type=EntityType(r["kind"]),
                entity_id=r["id"],
                score=float(r["rank"]) if r["rank"] is not None else 0.5,
                is_pinned=bool(r["pinned"]),
                is_stale=False,
                counters_snapshot={},
                row=None,
                snippet=((r["snip"] or "").strip() or None),
            )
            for r in rows
        ]

    def reindex(self, entity_type: Optional[EntityType] = None) -> None:
        """Refresh the GIN indexes. tsvector generated columns auto-populate
        on INSERT/UPDATE, so the routine ``reindex`` here is a REINDEX of
        the named GIN indexes — rarely needed but cheap to expose."""
        names = {
            EntityType.KNOWLEDGE: "idx_knowledge_tsv",
            EntityType.NEGATIVE: "idx_negative_tsv",
            EntityType.ERROR: "idx_errors_tsv",
            EntityType.RULE: "idx_rules_tsv",
        }
        if entity_type is not None:
            targets = [names[entity_type]]
        else:
            targets = list(names.values()) + ["idx_entries_tsv"]
        with self._conn.cursor() as cur:
            for idx in targets:
                cur.execute(f"REINDEX INDEX {idx}")
        self._conn.commit()

    def search_plugin(
        self,
        scope: Any,
        query: str,
        limit: int = 10,
        *,
        caller: Optional[str] = None,
    ) -> list[str]:
        """Postgres-side plugin search.

        SearchScope.fts_table/fts_columns are FTS5-specific and ignored
        here. We use ILIKE across ``like_columns`` against
        ``base_table`` — plugin authors who want full tsvector ranking
        on Postgres should add tsvector columns in their own
        ``get_schema_sql`` and ship a backend-specific search hook in a
        future contract iteration.
        """
        if not scope.like_columns:
            return []
        conditions = " OR ".join(f"{c} ILIKE %s" for c in scope.like_columns)
        cols = ", ".join(scope.display_columns)
        like_pattern = f"%{query}%"
        params = tuple(like_pattern for _ in scope.like_columns) + (limit,)
        with self._conn.cursor() as cur:
            cur.execute(
                f"SELECT {cols} FROM {scope.base_table} "
                f"WHERE {conditions} LIMIT %s",
                params,
            )
            rows = cur.fetchall()

        results: list[str] = []
        for r in rows:
            if scope.format_fn:
                results.append(scope.format_fn(r))
            else:
                vals = [str(r[c]) for c in scope.display_columns if r[c]]
                results.append(f"[{scope.label}] {' | '.join(vals)}")
        return results

    # ---- internals ----

    def _search_one(
        self,
        etype: EntityType,
        query: str,
        *,
        limit: int,
        project: Optional[str],
        fallback: bool = True,
    ) -> list[SearchHit]:
        table = _TABLES[etype]["table"]

        proj_clause = ""
        proj_params: tuple = ()
        if project is not None and table != "rules":
            proj_clause = "AND (project = %s OR project IS NULL OR project = '')"
            proj_params = (project,)

        # ts_headline highlights WHY the row matched (issue #135), over the
        # table's text columns, with empty markers so nothing leaks into the
        # snippet; the tool layer caps the length.
        like_cols = _TABLES[etype]["like_columns"]
        doc_expr = "concat_ws(' ', " + ", ".join(like_cols) + ")"
        hl_opts = _HL_OPTS

        # Try the strict tsvector path first (AND-match). This is the whole of
        # strict mode, and the precise-first step of natural mode.
        rows: list[dict[str, Any]] = []
        with self._conn.cursor() as cur:
            cur.execute(
                f"SELECT id, pinned, "
                f"  ts_rank_cd(tsv, plainto_tsquery('english', %s)) AS rank, "
                f"  ts_headline('english', {doc_expr}, "
                f"              plainto_tsquery('english', %s), %s) AS snip "
                f"FROM {table} "
                f"WHERE tsv @@ plainto_tsquery('english', %s) {proj_clause} "
                f"ORDER BY rank DESC LIMIT %s",
                (query, query, hl_opts, query, *proj_params, limit),
            )
            rows = cur.fetchall()

        # Natural mode (#107): strict AND found nothing, so retry OR-ranked so a
        # phrase where not every term hits still returns its best rows. Only
        # reached when strict is empty, so precise queries are never loosened.
        if not rows and fallback and self._query_mode == "natural":
            or_text = _or_tsquery_text(query)
            if or_text:
                with self._conn.cursor() as cur:
                    cur.execute(
                        f"SELECT id, pinned, "
                        f"  ts_rank_cd(tsv, to_tsquery('english', %s)) AS rank, "
                        f"  ts_headline('english', {doc_expr}, "
                        f"              to_tsquery('english', %s), %s) AS snip "
                        f"FROM {table} "
                        f"WHERE tsv @@ to_tsquery('english', %s) {proj_clause} "
                        f"ORDER BY rank DESC LIMIT %s",
                        (or_text, or_text, hl_opts, or_text, *proj_params, limit),
                    )
                    rows = cur.fetchall()

        # LIKE fallback: empty query (all stopwords / hostile chars) won't
        # match anything via tsvector; pivot to ILIKE.
        if not rows:
            like_cols = _TABLES[etype]["like_columns"]
            conditions = " OR ".join(f"{c} ILIKE %s" for c in like_cols)
            like_pattern = f"%{query}%"
            like_params = tuple(like_pattern for _ in like_cols)
            with self._conn.cursor() as cur:
                cur.execute(
                    f"SELECT id, pinned, 0.5::float8 AS rank, NULL::text AS snip "
                    f"FROM {table} "
                    f"WHERE ({conditions}) {proj_clause} LIMIT %s",
                    (*like_params, *proj_params, limit),
                )
                rows = cur.fetchall()

        return [
            SearchHit(
                entity_type=etype,
                entity_id=r["id"],
                # ts_rank_cd is already higher-better and non-negative.
                # LIKE fallback uses the documented 0.5 baseline (matches
                # SqliteSearch's normalization).
                score=float(r["rank"]) if r["rank"] is not None else 0.5,
                is_pinned=bool(r["pinned"]),
                is_stale=False,
                counters_snapshot={},
                row=None,
                snippet=((r["snip"] or "").strip() or None),
            )
            for r in rows
        ]
