"""The four old Postgres tables: read them for the one-time contract step and
drop them (issue #193).

Each old name is left as a read-only view of ``entries`` in the old column
shape, so a query written against an old table still reads. The views also
stop a 4.x build that is pointed at this store: its schema statements fail on
a view, before the start-up repair that would empty ``entries`` to match its
(now empty) tables.
Every method runs on the caller's transaction.
"""
from __future__ import annotations

from typing import Iterator

from ...entries import EntriesBackfillError
from ...legacy import OLD_TABLE as TABLES



VIEWS: dict[str, str] = {
    "knowledge": (
        "SELECT id, title AS topic, subkind AS kind, summary, body AS detail, tags, project, "
        "(NULLIF(facets_json, '')::jsonb ->> 'rationale') AS rationale, (NULLIF(facets_json, "
        "'')::jsonb ->> 'alternatives') AS alternatives, (NULLIF(facets_json, "
        "'')::jsonb -> 'references')::text AS refs_json, hit_count, last_hit_at, "
        "reinforcement_count, pinned, created_at, updated_at, source_classification, status, "
        "superseded_by, valid_until, (NULLIF(facets_json, "
        "'')::jsonb -> 'subject_keys') AS subject_keys, (NULLIF(facets_json, "
        "'')::jsonb -> 'governance_tags') AS governance_tags, (NULLIF(facets_json, "
        "'')::jsonb ->> 'scope') AS scope, (NULLIF(facets_json, "
        "'')::jsonb -> 'provenance') AS provenance FROM entries WHERE kind = 'knowledge'"
    ),
    "negative_knowledge": (
        "SELECT id, title AS category, summary AS what_failed, (NULLIF(facets_json, "
        "'')::jsonb ->> 'why_failed') AS why_failed, (NULLIF(facets_json, "
        "'')::jsonb ->> 'correct_approach') AS correct_approach, "
        "COALESCE(NULLIF(facets_json, '')::jsonb ->> 'severity', 'normal') AS severity, "
        "project, pinned, created_at, "
        "source_classification FROM entries WHERE kind = 'negative'"
    ),
    "errors": (
        "SELECT id, title AS pattern, (NULLIF(facets_json, "
        "'')::jsonb ->> 'context') AS context, (NULLIF(facets_json, "
        "'')::jsonb ->> 'root_cause') AS root_cause, (NULLIF(facets_json, "
        "'')::jsonb ->> 'fix') AS fix, tags, project, pinned, created_at, "
        "source_classification FROM entries WHERE kind = 'error'"
    ),
    "rules": (
        "SELECT id, title, tags AS keywords, (NULLIF(facets_json, "
        "'')::jsonb ->> 'file_path') AS file_path, summary AS description, "
        "(NULLIF(facets_json, '')::jsonb ->> 'category') AS category, hit_count, "
        "last_hit_at, reinforcement_count, pinned, (NULLIF(facets_json, "
        "'')::jsonb ->> 'content_hash') AS content_hash, COALESCE((NULLIF(facets_json, "
        "'')::jsonb ->> 'archived')::boolean, FALSE) AS archived, (NULLIF(facets_json, "
        "'')::jsonb ->> 'archived_at') AS archived_at, created_at, updated_at, "
        "body AS content, (NULLIF(facets_json, '')::jsonb ->> 'created_by') AS created_by, "
        "(NULLIF(facets_json, '')::jsonb ->> 'updated_by') AS updated_by, "
        "COALESCE((NULLIF(facets_json, '')::jsonb ->> 'correct_count')::int, "
        "0) AS correct_count, COALESCE((NULLIF(facets_json, "
        "'')::jsonb ->> 'incorrect_count')::int, 0) AS incorrect_count, valid_until, "
        "superseded_by, status, COALESCE((NULLIF(facets_json, "
        "'')::jsonb ->> 'importance')::int, 0) AS importance, COALESCE(NULLIF(facets_json, "
        "'')::jsonb ->> 'scope', 'conditional') AS scope, subkind AS kind, "
        "source_classification FROM entries WHERE kind = 'rule'"
    ),
}

class OldTables:
    def __init__(self, storage):
        self._s = storage

    def _run(self, sql: str, params: tuple = ()) -> list:
        with self._s._conn.cursor() as cur:
            cur.execute(sql, params)
            return cur.fetchall() if cur.description else []

    def state(self) -> str:
        """``tables`` (a 4.x store), ``views`` (already retired) or ``none`` (new)."""
        found = {r["relname"]: r["relkind"] for r in self._run(
            "SELECT c.relname, c.relkind FROM pg_class c "
            "JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname = current_schema() AND c.relname = ANY(%s)",
            (list(TABLES.values()),))}
        kinds = {found.get(t) for t in TABLES.values()}
        if kinds == {"r"}:
            return "tables"
        if kinds == {"v"}:
            return "views"
        if kinds == {None}:
            return "none"
        raise EntriesBackfillError(
            f"the old tables are in a mixed state ({found}); restore the backup")

    def lock(self) -> None:
        # Repair, check and drop read one state: no writer until commit (#240).
        self._run("LOCK TABLE " + ", ".join(TABLES.values()) + " IN ACCESS EXCLUSIVE MODE")

    def iter_raw(self, kind: str) -> Iterator[dict]:
        for r in self._run(f"SELECT * FROM {TABLES[kind]} ORDER BY id"):
            yield dict(r)

    def drop(self) -> None:
        for name in TABLES.values():
            self._run(f"DROP TABLE {name}")

    def settle(self) -> None:
        """Leave the views in place."""
        if self.state() == "views":
            return
        for name, select in VIEWS.items():
            # OFFSET 0 keeps Postgres from making the view writable.
            self._run(f"CREATE VIEW {name} AS {select} OFFSET 0")
