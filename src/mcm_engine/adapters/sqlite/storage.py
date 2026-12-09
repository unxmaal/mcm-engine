"""Embedded SQLite StorageBackend.

The reference implementation. SQL is centralized here — tool functions
will call into this via the wired Context (MCM2-02 follow-up step that
refactors tools/*.py to use ctx.storage instead of db.execute directly).
"""
from __future__ import annotations

import json as _json
from datetime import timezone as _timezone

from ...backends import Entry
from ...entries import (
    ENTRY_UPDATABLE as _ENTRY_UPDATABLE,
    arg_ids as _arg_ids,
    facets_text as _facets_text,
    backfill as _backfill_entries,
    mirrored as _mirrored,
    needs_backfill as _needs_backfill,
    reconcile as _reconcile,
    returned_id as _returned_id,
)

import sqlite3
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator, Optional

from ...backends import (
    CONTRACT_VERSION,
    Capability,
    EntityType,
    ErrorRow,
    KnowledgeRow,
    NegativeRow,
    RelationRow,
    RuleEventRow,
    RuleRow,
    SessionMetricsRow,
    SessionRow,
    SnapshotRow,
    StorageIdentity,
)
from ...db import KnowledgeDB
from ...hierarchy import validated_metadata_updates
from ...refs import dump_refs, load_refs
from ...schema import migrate_core


# ---- table mappings -----------------------------------------------------

_ENTITY_TABLE: dict[EntityType, str] = {
    EntityType.KNOWLEDGE: "knowledge",
    EntityType.NEGATIVE:  "negative_knowledge",
    EntityType.ERROR:     "errors",
    EntityType.RULE:      "rules",
}


def _parse_dt(s: Optional[str]) -> Optional[datetime]:
    if s is None:
        return None
    try:
        return datetime.fromisoformat(s)
    except ValueError:
        return None


# ---- unified entries helpers (issue #179) ----

_FTS_QUERY_ERRORS = ("fts5:", "syntax error", "malformed match", "no such column",
                     "unterminated string", "unknown special query")


def _is_fts_query_error(e: sqlite3.OperationalError) -> bool:
    msg = str(e).lower()
    return any(s in msg for s in _FTS_QUERY_ERRORS)


def _iso(v: Any) -> Optional[str]:
    if v is None:
        return None
    # A space, like the legacy tables' datetime('now'): one text shape (#240).
    return v.isoformat(sep=" ") if isinstance(v, datetime) else str(v)


def _now_text() -> str:
    # Same shape as the legacy tables' datetime('now') default.
    return datetime.now(_timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _dump_facets(facets: Any) -> str:
    return _json.dumps(facets or {}, sort_keys=True, default=str)


def _entries_where(kind, project, pinned, mark: str) -> tuple[str, tuple]:
    clauses: list[str] = []
    params: list[Any] = []
    for col, val in (("kind", kind), ("project", project),
                     ("pinned", None if pinned is None else int(pinned))):
        if val is not None:
            clauses.append(f"{col} = {mark}")
            params.append(val)
    return (" WHERE " + " AND ".join(clauses)) if clauses else "", tuple(params)


def _entry_from_row(r: sqlite3.Row) -> Entry:
    raw = _col(r, "facets_json")
    try:
        facets = _json.loads(raw) if raw else {}
    except ValueError:
        facets = {}
    return Entry(
        kind=r["kind"], id=r["id"], subkind=r["subkind"], title=r["title"],
        summary=r["summary"], body=r["body"], tags=r["tags"], project=r["project"],
        pinned=bool(r["pinned"]), status=r["status"] or "active",
        superseded_by=r["superseded_by"], valid_until=_parse_dt(r["valid_until"]),
        hit_count=r["hit_count"] or 0, last_hit_at=_parse_dt(r["last_hit_at"]),
        reinforcement_count=r["reinforcement_count"] or 0,
        created_at=_parse_dt(r["created_at"]), updated_at=_parse_dt(r["updated_at"]),
        source_classification=_col(r, "source_classification"), facets=facets,
    )


def _knowledge_from_row(r: sqlite3.Row) -> KnowledgeRow:
    return KnowledgeRow(
        id=r["id"],
        topic=r["topic"],
        summary=r["summary"],
        kind=r["kind"],
        detail=r["detail"],
        tags=r["tags"],
        project=r["project"],
        rationale=r["rationale"],
        alternatives=r["alternatives"],
        references=load_refs(r["refs_json"] if "refs_json" in r.keys() else None),
        hit_count=r["hit_count"] or 0,
        last_hit_at=_parse_dt(r["last_hit_at"]),
        reinforcement_count=r["reinforcement_count"] or 0,
        pinned=bool(r["pinned"]),
        created_at=_parse_dt(r["created_at"]),
        updated_at=_parse_dt(r["updated_at"]),
        source_classification=_col(r, "source_classification"),
        status=_col(r, "status", "active") or "active",
        superseded_by=_col(r, "superseded_by"),
        valid_until=_parse_dt(_col(r, "valid_until")),
        subject_keys=_from_json(_col(r, "subject_keys")),
        governance_tags=_from_json(_col(r, "governance_tags")),
        scope=_col(r, "scope"),
        provenance=_from_json(_col(r, "provenance")),
    )


def _from_json(v: Any) -> Any:
    if v is None or v == "":
        return None
    try:
        return _json.loads(v)
    except ValueError:
        return None


def _claim_axes(row: KnowledgeRow) -> tuple:
    """The four claim columns as SQLite stores them: JSON text (#251)."""
    j = lambda v: None if v is None else _json.dumps(v)  # noqa: E731
    return (j(row.subject_keys), j(row.governance_tags), row.scope, j(row.provenance))


def _negative_from_row(r: sqlite3.Row) -> NegativeRow:
    return NegativeRow(
        id=r["id"],
        category=r["category"],
        what_failed=r["what_failed"],
        why_failed=r["why_failed"],
        correct_approach=r["correct_approach"],
        severity=r["severity"],
        project=r["project"],
        pinned=bool(r["pinned"]),
        created_at=_parse_dt(r["created_at"]),
        source_classification=_col(r, "source_classification"),
    )


def _error_from_row(r: sqlite3.Row) -> ErrorRow:
    return ErrorRow(
        id=r["id"],
        pattern=r["pattern"],
        context=r["context"],
        root_cause=r["root_cause"],
        fix=r["fix"],
        tags=r["tags"],
        project=r["project"],
        pinned=bool(r["pinned"]),
        created_at=_parse_dt(r["created_at"]),
        source_classification=_col(r, "source_classification"),
    )


def _col(r: sqlite3.Row, key: str, default: Any = None) -> Any:
    """Tolerant column access — returns default if the column is absent from
    the row (e.g. a query written before a migration added the column)."""
    try:
        return r[key]
    except (KeyError, IndexError):
        return default


def _rule_from_row(r: sqlite3.Row) -> RuleRow:
    return RuleRow(
        id=r["id"],
        title=r["title"],
        keywords=r["keywords"],
        file_path=r["file_path"],
        description=r["description"],
        category=r["category"],
        hit_count=r["hit_count"] or 0,
        last_hit_at=_parse_dt(r["last_hit_at"]),
        reinforcement_count=r["reinforcement_count"] or 0,
        pinned=bool(r["pinned"]),
        content_hash=r["content_hash"],
        archived=bool(r["archived"]),
        archived_at=_parse_dt(r["archived_at"]),
        created_at=_parse_dt(r["created_at"]),
        updated_at=_parse_dt(r["updated_at"]),
        content=r["content"],
        created_by=r["created_by"],
        updated_by=r["updated_by"],
        correct_count=_col(r, "correct_count", 0) or 0,
        incorrect_count=_col(r, "incorrect_count", 0) or 0,
        valid_until=_parse_dt(_col(r, "valid_until")),
        superseded_by=_col(r, "superseded_by"),
        status=_col(r, "status", "active") or "active",
        importance=_col(r, "importance", 0) or 0,
        scope=_col(r, "scope", "conditional") or "conditional",
        kind=_col(r, "kind", "fact") or "fact",
        source_classification=_col(r, "source_classification"),
    )


def _rule_event_from_row(r: sqlite3.Row) -> RuleEventRow:
    return RuleEventRow(
        id=r["id"],
        rule_id=r["rule_id"],
        event_type=r["event_type"],
        actor=r["actor"],
        at=_parse_dt(r["at"]),
        content_hash=r["content_hash"],
        source_repo=r["source_repo"],
        source_ref=r["source_ref"],
        source_commit=r["source_commit"],
        note=r["note"],
    )


def _session_from_row(r: sqlite3.Row) -> SessionRow:
    return SessionRow(
        id=r["id"],
        status=r["status"],
        current_task=r["current_task"],
        findings_summary=r["findings_summary"],
        next_steps=r["next_steps"],
        blockers=r["blockers"],
        context_snapshot=r["context_snapshot"],
        created_at=_parse_dt(r["created_at"]),
        principal=_col(r, "principal"),
        workspace=_col(r, "workspace"),
        claims=_col(r, "claims"),
    )


def _snapshot_from_row(r: sqlite3.Row) -> SnapshotRow:
    return SnapshotRow(
        id=r["id"],
        sequence_num=r["sequence_num"],
        session_id=r["session_id"],
        goal=r["goal"],
        progress=r["progress"],
        open_questions=r["open_questions"],
        blockers=r["blockers"],
        next_steps=r["next_steps"],
        active_files=r["active_files"],
        key_decisions=r["key_decisions"],
        created_at=_parse_dt(r["created_at"]),
        claims=_col(r, "claims"),
    )


def _session_metrics_from_row(r: sqlite3.Row) -> SessionMetricsRow:
    return SessionMetricsRow(
        id=r["id"],
        cc_session_id=r["cc_session_id"],
        project=r["project"],
        first_seen_at=r["first_seen_at"],
        ended_at=_parse_dt(r["ended_at"]),
        out_tokens=r["out_tokens"] or 0,
        in_tokens=r["in_tokens"] or 0,
        cache_read_tokens=r["cache_read_tokens"] or 0,
        cache_write_tokens=r["cache_write_tokens"] or 0,
        loc_added=r["loc_added"] or 0,
        loc_removed=r["loc_removed"] or 0,
        loc_churned=r["loc_churned"] or 0,
        comment_lines_added=r["comment_lines_added"] or 0,
        code_lines_added=r["code_lines_added"] or 0,
        edit_cycles_max=r["edit_cycles_max"] or 0,
        fixation_events=r["fixation_events"] or 0,
        tool_failures=r["tool_failures"] or 0,
        extras_json=_col(r, "extras_json"),
        created_at=_parse_dt(r["created_at"]),
    )


def _relation_from_row(r: sqlite3.Row) -> RelationRow:
    return RelationRow(
        id=r["id"],
        source_type=EntityType(r["source_type"]),
        source_id=r["source_id"],
        target_type=EntityType(r["target_type"]),
        target_id=r["target_id"],
        relation=r["relation"],
        note=r["note"],
        created_at=_parse_dt(r["created_at"]),
    )


# ---- SqliteStorage ------------------------------------------------------


class SqliteStorage:
    """StorageBackend implementation against SQLite + FTS5."""

    CONTRACT_VERSION: int = CONTRACT_VERSION
    capabilities: set[Capability] = set()

    def __init__(self, db_path: str | Any = ":memory:", db: Optional[KnowledgeDB] = None):
        # Either share a KnowledgeDB instance with sibling adapters, or
        # open our own from db_path.
        self._db = db if db is not None else KnowledgeDB(db_path)

    @property
    def identity(self) -> StorageIdentity:
        p = str(self._db.db_path)
        location = p if p == ":memory:" else str(Path(p).resolve())
        return StorageIdentity("sqlite", location)

    # ---- Schema management ----

    def ensure_schema(self) -> None:
        migrate_core(self._db)
        # Issue #179 expand step: populate entries from the legacy tables once,
        # verified row by row; a mismatch raises (legacy tables untouched).
        self._backfill_facets_text()
        self._one_timestamp_shape()
        if _needs_backfill(self):
            self.backfill_entries()
        else:
            _reconcile(self)

    def _one_timestamp_shape(self) -> None:
        # Entries copied before #240 hold 'T'-separated timestamps.
        for col in ("valid_until", "last_hit_at", "created_at", "updated_at"):
            self._db.execute_write(
                f"UPDATE entries SET {col} = replace({col}, 'T', ' ') "
                f"WHERE {col} LIKE '____-__-__T%'")
        self._db.commit()

    def _backfill_facets_text(self) -> None:
        # facets_text is derived: re-derive any row that no longer matches, so a
        # change to the derivation reaches rows already stored (#181, #239). The
        # entries_au trigger re-indexes them.
        rows = self._db.execute(
            "SELECT rowid AS rid, kind, subkind, facets_json, facets_text FROM entries"
        ).fetchall()
        changed = False
        for r in rows:
            try:
                facets = _json.loads(r["facets_json"]) if r["facets_json"] else {}
            except ValueError:
                facets = {}
            want = _facets_text(r["subkind"], facets, kind=r["kind"])
            if r["facets_text"] != want:
                self._db.execute_write(
                    "UPDATE entries SET facets_text = ? WHERE rowid = ?", (want, r["rid"]))
                changed = True
        if changed:
            self._db.commit()

    # ---- Transactions ----

    @contextmanager
    def transaction(self) -> Iterator[None]:
        """Group writes into one atomic unit. The per-method commits that
        normally fire after each write are deferred; the whole block commits
        once on clean exit and rolls back on any exception. Delegates to
        ``KnowledgeDB.transaction`` so the connection lock is held across the
        whole block (issue #83 — no sibling thread can interleave a write)."""
        with self._db.transaction():
            yield

    # ---- Knowledge ----

    def find_knowledge_by_topic_kind(
        self, topic: str, kind: str, *, caller: Optional[str] = None
    ) -> Optional[KnowledgeRow]:
        # `caller` accepted as no-op pass-through (MCM2-05).
        row = self._db.execute(
            "SELECT * FROM knowledge WHERE topic = ? AND kind = ?",
            (topic, kind),
        ).fetchone()
        return _knowledge_from_row(row) if row else None

    def find_similar_knowledge(
        self, topic: str, *, caller: Optional[str] = None
    ) -> Optional[KnowledgeRow]:
        from ...db import sanitize_fts

        try:
            fts_query = sanitize_fts(topic)
            r = self._db.execute(
                "SELECT k.* FROM knowledge_fts f JOIN knowledge k ON f.rowid = k.id "
                "WHERE knowledge_fts MATCH ? ORDER BY rank LIMIT 1",
                (fts_query,),
            ).fetchone()
        except sqlite3.OperationalError as e:
            if not _is_fts_query_error(e):
                raise
            r = None
        return _knowledge_from_row(r) if r else None

    def list_unlinked_knowledge(
        self, limit: int = 5, *, caller: Optional[str] = None
    ) -> list[KnowledgeRow]:
        """Most-recent knowledge rows that participate in no relation (neither
        source nor target). These are `link_knowledge` candidates surfaced at
        session end. `caller` accepted as no-op pass-through (MCM2-05)."""
        rows = self._db.execute(
            "SELECT k.* FROM knowledge k WHERE NOT EXISTS ("
            "  SELECT 1 FROM relations r WHERE "
            "  (r.source_type = 'knowledge' AND r.source_id = k.id) OR "
            "  (r.target_type = 'knowledge' AND r.target_id = k.id)) "
            "ORDER BY k.created_at DESC, k.id DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [_knowledge_from_row(r) for r in rows]

    def list_promotable_knowledge(
        self, min_hits: int = 5, limit: int = 5, *, caller: Optional[str] = None
    ) -> list[KnowledgeRow]:
        """Knowledge rows hit at least `min_hits` times, most-hit first. These
        are `promote_to_rule` candidates: repeatedly-useful findings that have
        earned a place as a rule. `caller` accepted as no-op pass-through."""
        rows = self._db.execute(
            "SELECT * FROM knowledge WHERE hit_count >= ? "
            "ORDER BY hit_count DESC, id DESC LIMIT ?",
            (min_hits, limit),
        ).fetchall()
        return [_knowledge_from_row(r) for r in rows]

    @_mirrored(EntityType.KNOWLEDGE, _returned_id)
    def insert_knowledge(self, row: KnowledgeRow) -> int:
        # valid_until is a TEXT column; bind ISO text (never a datetime object —
        # sqlite3's datetime adapter is deprecated in 3.12).
        vu = row.valid_until.isoformat() if row.valid_until else None
        if row.id:
            cur = self._db.execute_write(
                "INSERT INTO knowledge "
                "(id, topic, kind, summary, detail, tags, project, rationale, alternatives, refs_json, source_classification, valid_until, status, "
                "subject_keys, governance_tags, scope, provenance) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (row.id, row.topic, row.kind, row.summary, row.detail, row.tags,
                 row.project, row.rationale, row.alternatives, dump_refs(row.references),
                 row.source_classification, vu, row.status or "active", *_claim_axes(row)),
            )
        else:
            cur = self._db.execute_write(
                "INSERT INTO knowledge "
                "(topic, kind, summary, detail, tags, project, rationale, alternatives, refs_json, source_classification, valid_until, status, "
                "subject_keys, governance_tags, scope, provenance) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (row.topic, row.kind, row.summary, row.detail, row.tags,
                 row.project, row.rationale, row.alternatives, dump_refs(row.references),
                 row.source_classification, vu, row.status or "active", *_claim_axes(row)),
            )
        self._db.commit()
        return cur.lastrowid

    @_mirrored(EntityType.KNOWLEDGE, _arg_ids("knowledge_id"))
    def update_knowledge(self, knowledge_id: int, **fields: Any) -> None:
        if not fields:
            return
        allowed = {"topic", "kind", "summary", "detail", "tags", "project",
                   "rationale", "alternatives", "refs_json", "valid_until"}
        bad = set(fields) - allowed
        if bad:
            raise ValueError(f"unknown knowledge fields: {sorted(bad)}")
        cols = ", ".join(f"{k} = ?" for k in fields)
        # Bind any datetime (valid_until) as ISO text, per insert_knowledge.
        values = tuple(
            v.isoformat() if isinstance(v, datetime) else v
            for v in fields.values()
        ) + (knowledge_id,)
        self._db.execute_write(
            f"UPDATE knowledge SET {cols}, updated_at = datetime('now') WHERE id = ?",
            values,
        )
        self._db.commit()

    @_mirrored(EntityType.KNOWLEDGE, _arg_ids("old_id", "new_id"))
    def supersede_knowledge(self, old_id: int, new_id: int) -> bool:
        """Soft-expire a knowledge finding (issue #111): mark superseded and
        point at its replacement, rather than deleting. It drops out of default
        search but stays inspectable (get_entry / include_archived)."""
        cur = self._db.execute_write(
            "UPDATE knowledge SET status = 'superseded', superseded_by = ?, "
            "updated_at = datetime('now') WHERE id = ? AND COALESCE(status, 'active') = 'active'",
            (new_id, old_id),
        )
        self._db.commit()
        return cur.rowcount > 0

    @_mirrored(EntityType.KNOWLEDGE, _arg_ids("knowledge_id"))
    def unsupersede_knowledge(self, knowledge_id: int) -> bool:
        """Clear a knowledge finding's superseded state (issue #111): status
        back to active, superseded_by cleared. The inverse of
        supersede_knowledge and the recovery path for an accidental supersede."""
        cur = self._db.execute_write(
            "UPDATE knowledge SET status = 'active', superseded_by = NULL, "
            "updated_at = datetime('now') WHERE id = ? AND status = 'superseded'",
            (knowledge_id,),
        )
        self._db.commit()
        return cur.rowcount > 0

    # ---- Negative ----

    @_mirrored(EntityType.NEGATIVE, _returned_id)
    def insert_negative(self, row: NegativeRow) -> int:
        if row.id:
            cur = self._db.execute_write(
                "INSERT INTO negative_knowledge "
                "(id, category, what_failed, why_failed, correct_approach, severity, project, source_classification) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (row.id, row.category, row.what_failed, row.why_failed,
                 row.correct_approach, row.severity, row.project,
                 row.source_classification),
            )
        else:
            cur = self._db.execute_write(
                "INSERT INTO negative_knowledge "
                "(category, what_failed, why_failed, correct_approach, severity, project, source_classification) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (row.category, row.what_failed, row.why_failed,
                 row.correct_approach, row.severity, row.project,
                 row.source_classification),
            )
        self._db.commit()
        return cur.lastrowid

    @_mirrored(EntityType.NEGATIVE, _arg_ids("negative_id"))
    def update_negative(self, negative_id: int, **fields: Any) -> None:
        if not fields:
            return
        allowed = {"category", "what_failed", "why_failed", "correct_approach",
                   "severity", "project"}
        bad = set(fields) - allowed
        if bad:
            raise ValueError(f"unknown negative fields: {sorted(bad)}")
        cols = ", ".join(f"{k} = ?" for k in fields)
        values = tuple(fields.values()) + (negative_id,)
        self._db.execute_write(
            f"UPDATE negative_knowledge SET {cols} WHERE id = ?", values,
        )
        self._db.commit()

    # ---- Errors ----

    @_mirrored(EntityType.ERROR, _returned_id)
    def insert_error(self, row: ErrorRow) -> int:
        if row.id:
            cur = self._db.execute_write(
                "INSERT INTO errors (id, pattern, context, root_cause, fix, tags, project, source_classification) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (row.id, row.pattern, row.context, row.root_cause, row.fix, row.tags,
                 row.project, row.source_classification),
            )
        else:
            cur = self._db.execute_write(
                "INSERT INTO errors (pattern, context, root_cause, fix, tags, project, source_classification) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (row.pattern, row.context, row.root_cause, row.fix, row.tags,
                 row.project, row.source_classification),
            )
        self._db.commit()
        return cur.lastrowid

    @_mirrored(EntityType.ERROR, _arg_ids("error_id"))
    def update_error(self, error_id: int, **fields: Any) -> None:
        if not fields:
            return
        allowed = {"pattern", "context", "root_cause", "fix", "tags", "project"}
        bad = set(fields) - allowed
        if bad:
            raise ValueError(f"unknown error fields: {sorted(bad)}")
        cols = ", ".join(f"{k} = ?" for k in fields)
        values = tuple(fields.values()) + (error_id,)
        self._db.execute_write(
            f"UPDATE errors SET {cols} WHERE id = ?", values,
        )
        self._db.commit()

    # ---- Unified entries (issue #179) ----

    def insert_entry(
        self, entry: Entry, *, if_absent: bool = False, keep_id: bool = False,
    ) -> Optional[int]:
        new = not keep_id and not (entry.id and entry.id > 0)
        eid = self.next_entry_id(entry.kind) if new else entry.id
        created = _iso(entry.created_at)
        updated = _iso(entry.updated_at)
        if new:
            created = created or _now_text()
            updated = updated or created
        verb = "INSERT OR IGNORE" if if_absent else "INSERT"
        cur = self._db.execute_write(
            f"{verb} INTO entries (kind, id, subkind, title, summary, body, tags, "
            "project, pinned, status, superseded_by, valid_until, hit_count, "
            "last_hit_at, reinforcement_count, created_at, updated_at, "
            "source_classification, facets_json, facets_text) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (entry.kind, eid, entry.subkind, entry.title, entry.summary, entry.body,
             entry.tags, entry.project, 1 if entry.pinned else 0, entry.status or "active",
             entry.superseded_by, _iso(entry.valid_until), entry.hit_count or 0,
             _iso(entry.last_hit_at), entry.reinforcement_count or 0, created, updated,
             entry.source_classification, _dump_facets(entry.facets),
             _facets_text(entry.subkind, entry.facets, kind=entry.kind)),
        )
        self._db.commit()
        return None if (if_absent and cur.rowcount == 0) else eid

    def update_entry(self, kind: str, entry_id: int, **fields: Any) -> None:
        if not fields:
            return
        bad = set(fields) - _ENTRY_UPDATABLE
        if bad:
            raise ValueError(f"unknown entry fields: {sorted(bad)}")
        if "facets" in fields or "subkind" in fields:
            cur = None
            if "facets" not in fields or "subkind" not in fields:
                cur = self.find_entry(kind, entry_id)
            facets = fields["facets"] if "facets" in fields else (cur.facets if cur else {})
            subkind = fields["subkind"] if "subkind" in fields else (cur.subkind if cur else None)
            fields["facets_text"] = _facets_text(subkind, facets, kind=kind)
        if "facets" in fields:
            fields["facets_json"] = _dump_facets(fields.pop("facets"))
        stamp = "" if "updated_at" in fields else ", updated_at = datetime('now')"
        cols = ", ".join(f"{k} = ?" for k in fields)
        values = tuple(
            (1 if v else 0) if k == "pinned" else _iso(v) if isinstance(v, datetime) else v
            for k, v in fields.items()
        ) + (kind, entry_id)
        self._db.execute_write(
            f"UPDATE entries SET {cols}{stamp} "
            f"WHERE kind = ? AND id = ?", values,
        )
        self._db.commit()

    def find_entry(self, kind: str, entry_id: int) -> Optional[Entry]:
        r = self._db.execute(
            "SELECT * FROM entries WHERE kind = ? AND id = ?", (kind, entry_id)
        ).fetchone()
        return _entry_from_row(r) if r else None

    def delete_entry(self, kind: str, entry_id: int) -> None:
        self._db.execute_write(
            "DELETE FROM entries WHERE kind = ? AND id = ?", (kind, entry_id)
        )
        self._db.commit()

    def count_entries(
        self, kind: Optional[str] = None, *,
        project: Optional[str] = None, pinned: Optional[bool] = None,
    ) -> int:
        where, params = _entries_where(kind, project, pinned, "?")
        r = self._db.execute(f"SELECT COUNT(*) AS cnt FROM entries{where}", params).fetchone()
        return r["cnt"]

    def iter_entries_unified(
        self, kind: Optional[str] = None, *, pinned: Optional[bool] = None,
    ) -> Iterator[Entry]:
        where, params = _entries_where(kind, None, pinned, "?")
        rows = self._db.execute(
            f"SELECT * FROM entries{where} ORDER BY kind, id", params
        ).fetchall()
        for r in rows:
            yield _entry_from_row(r)

    def page_entries_unified(
        self, kind: str, *, after_id: int = 0, limit: int = 100,
    ) -> list[Entry]:
        rows = self._db.execute(
            "SELECT * FROM entries WHERE kind = ? AND id > ? ORDER BY id LIMIT ?",
            (kind, after_id, limit),
        ).fetchall()
        return [_entry_from_row(r) for r in rows]

    def next_entry_id(self, kind: str) -> int:
        # Read-then-bump under the connection lock so two writers never draw
        # the same id.
        with self._db.transaction():
            r = self._db.execute(
                "SELECT next_id FROM entry_ids WHERE kind = ?", (kind,)
            ).fetchone()
            if r is None:
                self.seed_entry_ids(kind)
                r = self._db.execute(
                    "SELECT next_id FROM entry_ids WHERE kind = ?", (kind,)
                ).fetchone()
            nid = int(r["next_id"])
            self._db.execute_write(
                "UPDATE entry_ids SET next_id = ? WHERE kind = ?", (nid + 1, kind)
            )
        return nid

    def seed_entry_ids(self, kind: str) -> None:
        table = _ENTITY_TABLE[EntityType(kind)]
        r = self._db.execute(
            f"SELECT MAX(COALESCE((SELECT MAX(id) FROM {table}), 0), "
            f"COALESCE((SELECT MAX(id) FROM entries WHERE kind = ?), 0)) AS m",
            (kind,),
        ).fetchone()
        nxt = int(r["m"]) + 1
        self._db.execute_write(
            "INSERT INTO entry_ids (kind, next_id) VALUES (?, ?) "
            "ON CONFLICT(kind) DO UPDATE SET next_id = MAX(next_id, excluded.next_id)",
            (kind, nxt),
        )
        self._db.commit()

    def backfill_entries(self) -> dict:
        with self.transaction():
            return _backfill_entries(self)

    @_mirrored(None, _arg_ids("entry_id"))
    def set_legacy_columns(self, entity_type: EntityType, entry_id: int, values: dict) -> None:
        table = _ENTITY_TABLE[entity_type]
        have = {r["name"] for r in self._db.execute(f"PRAGMA table_info({table})").fetchall()}
        cols = [c for c in values if c in have and c != "id"]
        if not cols:
            return
        bound = tuple(
            _iso(v) if isinstance(v, datetime) else int(v) if isinstance(v, bool) else v
            for v in (values[c] for c in cols))
        self._db.execute_write(
            f"UPDATE {table} SET {', '.join(f'{c} = ?' for c in cols)} WHERE id = ?",
            bound + (entry_id,))
        self._db.commit()

    def iter_legacy_raw(self, entity_type: EntityType) -> Iterator[dict]:
        rows = self._db.execute(
            f"SELECT * FROM {_ENTITY_TABLE[entity_type]} ORDER BY id").fetchall()
        for r in rows:
            yield dict(r)

    def entries_facets_text(self, kind: str) -> dict[int, Optional[str]]:
        rows = self._db.execute(
            "SELECT id, facets_text FROM entries WHERE kind = ?", (kind,)).fetchall()
        return {r["id"]: r["facets_text"] for r in rows}

    # ---- Rules ----

    def find_rule_by_title(
        self, title: str, *, caller: Optional[str] = None
    ) -> Optional[RuleRow]:
        r = self._db.execute(
            "SELECT * FROM rules WHERE title = ?", (title,)
        ).fetchone()
        return _rule_from_row(r) if r else None

    def find_rule_by_file_path(
        self, file_path: str, *, caller: Optional[str] = None
    ) -> Optional[RuleRow]:
        r = self._db.execute(
            "SELECT * FROM rules WHERE file_path = ?", (file_path,)
        ).fetchone()
        return _rule_from_row(r) if r else None

    def find_rule_by_content_hash(
        self, content_hash: str, *, caller: Optional[str] = None
    ) -> Optional[RuleRow]:
        """First ACTIVE rule (not archived, not superseded) with this exact
        content hash — the net-new guard for ingest (issue #54): same content,
        even under a different title, is a duplicate, not a new rule."""
        if not content_hash:
            return None
        r = self._db.execute(
            "SELECT * FROM rules WHERE content_hash = ? "
            "AND NOT COALESCE(archived, 0) "
            "AND COALESCE(status, 'active') = 'active' LIMIT 1",
            (content_hash,),
        ).fetchone()
        return _rule_from_row(r) if r else None

    @_mirrored(EntityType.RULE, _returned_id)
    def insert_rule(self, row: RuleRow) -> int:
        if row.id:
            cur = self._db.execute_write(
                "INSERT INTO rules "
                "(id, title, keywords, file_path, description, category, content_hash, "
                " content, created_by, updated_by, source_classification, status) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (row.id, row.title, row.keywords, row.file_path, row.description,
                 row.category, row.content_hash, row.content, row.created_by,
                 row.updated_by, row.source_classification, row.status or "active"),
            )
        else:
            cur = self._db.execute_write(
                "INSERT INTO rules "
                "(title, keywords, file_path, description, category, content_hash, "
                " content, created_by, updated_by, source_classification) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (row.title, row.keywords, row.file_path, row.description,
                 row.category, row.content_hash, row.content, row.created_by,
                 row.updated_by, row.source_classification),
            )
        self._db.commit()
        return cur.lastrowid

    @_mirrored(EntityType.RULE, _arg_ids("rule_id"))
    def update_rule(self, rule_id: int, **fields: Any) -> None:
        if not fields:
            return
        allowed = {"title", "keywords", "file_path", "description", "category",
                   "content_hash", "content", "created_by", "updated_by"}
        bad = set(fields) - allowed
        if bad:
            raise ValueError(f"unknown rule fields: {sorted(bad)}")
        cols = ", ".join(f"{k} = ?" for k in fields)
        values = tuple(fields.values()) + (rule_id,)
        self._db.execute_write(
            f"UPDATE rules SET {cols}, updated_at = datetime('now') WHERE id = ?",
            values,
        )
        self._db.commit()

    def list_rules_with_file_paths(
        self, *, caller: Optional[str] = None
    ) -> list[RuleRow]:
        rows = self._db.execute(
            "SELECT * FROM rules WHERE file_path IS NOT NULL AND file_path != ''"
        ).fetchall()
        return [_rule_from_row(r) for r in rows]

    def list_rules(
        self, *, include_archived: bool = False, min_importance: int = 0,
        limit: Optional[int] = None, caller: Optional[str] = None,
    ) -> list[RuleRow]:
        """Full-column rule read for the hierarchy tuning surface (issue #64).
        Ordered importance-first so the highest-binding rules — and any tier
        inflation — sort to the top. RuleRow already carries the derived
        signals (hit_count/reinforcement_count/correct/incorrect)."""
        clauses = ["COALESCE(importance, 0) >= ?"]
        params: list[Any] = [min_importance]
        # Recalled rules (#103) are terminally removed — never listed (they must
        # not reach session_start's invariant injection), even with archived.
        clauses.append("COALESCE(status, 'active') != 'recalled'")
        if not include_archived:
            clauses.append("NOT COALESCE(archived, 0)")
        sql = (
            f"SELECT * FROM rules WHERE {' AND '.join(clauses)} "
            f"ORDER BY COALESCE(importance, 0) DESC, id ASC"
        )
        if limit is not None:
            sql += " LIMIT ?"
            params.append(limit)
        rows = self._db.execute(sql, tuple(params)).fetchall()
        return [_rule_from_row(r) for r in rows]

    @_mirrored(EntityType.RULE, _arg_ids("rule_id"))
    def set_rule_metadata(
        self, rule_id: int, *,
        importance: Optional[int] = None,
        scope: Optional[str] = None,
        kind: Optional[str] = None,
        category: Optional[str] = None,
        valid_until: Optional[datetime] = None,
        actor: str = "nobody",
    ) -> Optional[RuleRow]:
        """Set the hierarchy axes (issue #64) and/or a forward-dated
        valid_until (v16). Validates the vocab axes (raising ValueError before
        any write), updates only the provided fields, stamps updated_by, and
        emits an audited 'metadata' rule_events row. Atomic. Returns the updated
        row, the unchanged row if nothing was provided, or None if absent."""
        updates = validated_metadata_updates(importance, scope, kind, category)
        if valid_until is not None:
            # Not a vocab axis; bind ISO text (TEXT column, no datetime adapter).
            updates["valid_until"] = valid_until.isoformat()
        if self.find_by_id(EntityType.RULE, rule_id) is None:
            return None
        if not updates:
            return self.find_by_id(EntityType.RULE, rule_id)
        cols = ", ".join(f"{k} = ?" for k in updates)
        note = ", ".join(f"{k}={v}" for k, v in updates.items())
        values = tuple(updates.values()) + (actor or "nobody", rule_id)
        with self.transaction():
            self._db.execute_write(
                f"UPDATE rules SET {cols}, updated_by = ?, "
                f"updated_at = datetime('now') WHERE id = ?",
                values,
            )
            self._db.execute_write(
                "INSERT INTO rule_events (rule_id, event_type, actor, note) "
                "VALUES (?, ?, ?, ?)",
                (rule_id, "metadata", actor or "nobody", note),
            )
        return self.find_by_id(EntityType.RULE, rule_id)

    def list_archived_rules(
        self, *, caller: Optional[str] = None
    ) -> list[RuleRow]:
        rows = self._db.execute(
            "SELECT * FROM rules WHERE archived = 1"
        ).fetchall()
        return [_rule_from_row(r) for r in rows]

    @_mirrored(EntityType.RULE, _arg_ids("rule_id"))
    def soft_delete_rule(self, rule_id: int) -> None:
        self._db.execute_write(
            "UPDATE rules SET archived = 1, archived_at = datetime('now'), "
            "updated_at = datetime('now') WHERE id = ?",
            (rule_id,),
        )
        self._db.commit()

    @_mirrored(EntityType.RULE, _arg_ids("rule_id"))
    def restore_rule(self, rule_id: int) -> None:
        self._db.execute_write(
            "UPDATE rules SET archived = 0, archived_at = NULL, "
            "updated_at = datetime('now') WHERE id = ?",
            (rule_id,),
        )
        self._db.commit()

    @_mirrored(EntityType.RULE, _arg_ids("rule_id"))
    def record_outcome(
        self, rule_id: int, actor: str, passed: bool, *, count: bool = True
    ) -> None:
        """Record one outcome report (issue #21). Always appends a rule_outcomes
        ledger row + a rule_events row; bumps correct/incorrect only when
        ``count`` — the author!=judge guard passes count=False for self-reports
        so they are logged but do not move the correctness signal. Atomic."""
        p = 1 if passed else 0
        with self.transaction():
            self._db.execute_write(
                "INSERT INTO rule_outcomes (rule_id, actor, passed) VALUES (?, ?, ?)",
                (rule_id, actor or "nobody", p),
            )
            if count:
                col = "correct_count" if passed else "incorrect_count"
                self._db.execute_write(
                    f"UPDATE rules SET {col} = {col} + 1 WHERE id = ?", (rule_id,)
                )
            note = ("passed" if passed else "failed") + (
                "" if count else " (self-report, uncounted)"
            )
            self._db.execute_write(
                "INSERT INTO rule_events (rule_id, event_type, actor, note) "
                "VALUES (?, ?, ?, ?)",
                (rule_id, "outcome", actor or "nobody", note),
            )

    def record_token_event(self, kind: str, tokens: int) -> None:
        """Issue #37 — append one token-ledger row (best-effort telemetry)."""
        with self.transaction():
            self._db.execute_write(
                "INSERT INTO token_ledger (kind, tokens) VALUES (?, ?)",
                (kind, int(tokens)),
            )

    def token_totals(self) -> dict:
        """Issue #37 — {'saved': int, 'spent': int} from the token ledger."""
        totals = {"saved": 0, "spent": 0}
        rows = self._db.execute(
            "SELECT kind, COALESCE(SUM(tokens), 0) AS total "
            "FROM token_ledger GROUP BY kind"
        ).fetchall()
        for r in rows:
            totals[r["kind"]] = int(r["total"])
        return totals

    def list_rule_outcomes(self, rule_id: int) -> list:
        """Issue #36 — (actor, passed) rows for a rule, oldest first."""
        rows = self._db.execute(
            "SELECT actor, passed FROM rule_outcomes WHERE rule_id = ? ORDER BY id",
            (rule_id,),
        ).fetchall()
        return [(r["actor"], bool(r["passed"])) for r in rows]

    @_mirrored(EntityType.RULE, _arg_ids("old_id", "new_id"))
    def supersede_rule(self, old_id: int, new_id: int, actor: str) -> bool:
        """Soft-supersede a rule (issue #21): mark superseded rather than
        deleting, so it drops out of default retrieval but stays inspectable."""
        with self.transaction():
            cur = self._db.execute_write(
                "UPDATE rules SET valid_until = datetime('now'), superseded_by = ?, "
                "status = 'superseded', updated_at = datetime('now') "
                "WHERE id = ? AND COALESCE(status, 'active') = 'active'",
                (new_id, old_id),
            )
            if cur.rowcount == 0:
                return False
            self._db.execute_write(
                "INSERT INTO rule_events (rule_id, event_type, actor, note) "
                "VALUES (?, ?, ?, ?)",
                (old_id, "superseded", actor or "nobody", f"superseded_by:{new_id}"),
            )
        return True

    @_mirrored(EntityType.RULE, _arg_ids("rule_id"))
    def unsupersede_rule(self, rule_id: int, actor: str) -> bool:
        """Clear a rule's superseded state (issue #100): status back to active,
        superseded_by/valid_until cleared, emit an audited event. Atomic."""
        with self.transaction():
            cur = self._db.execute_write(
                "UPDATE rules SET status = 'active', superseded_by = NULL, "
                "valid_until = NULL, updated_at = datetime('now') "
                "WHERE id = ? AND status = 'superseded'",
                (rule_id,),
            )
            if cur.rowcount == 0:
                return False
            self._db.execute_write(
                "INSERT INTO rule_events (rule_id, event_type, actor, note) "
                "VALUES (?, ?, ?, ?)",
                (rule_id, "unsuperseded", actor or "nobody", "supersede cleared"),
            )
        return True

    def insert_rule_event(
        self,
        rule_id: int,
        event_type: str,
        actor: str,
        *,
        content_hash: Optional[str] = None,
        source_repo: Optional[str] = None,
        source_ref: Optional[str] = None,
        source_commit: Optional[str] = None,
        note: Optional[str] = None,
    ) -> int:
        cur = self._db.execute_write(
            "INSERT INTO rule_events "
            "(rule_id, event_type, actor, content_hash, source_repo, source_ref, "
            " source_commit, note) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (rule_id, event_type, actor or "nobody", content_hash, source_repo,
             source_ref, source_commit, note),
        )
        self._db.commit()
        return cur.lastrowid

    def list_rule_events(
        self, rule_id: int, *, limit: Optional[int] = None,
        caller: Optional[str] = None,
    ) -> list[RuleEventRow]:
        sql = (
            "SELECT * FROM rule_events WHERE rule_id = ? "
            "ORDER BY at DESC, id DESC"
        )
        params: tuple[Any, ...] = (rule_id,)
        if limit is not None:
            sql += " LIMIT ?"
            params = (rule_id, limit)
        rows = self._db.execute(sql, params).fetchall()
        return [_rule_event_from_row(r) for r in rows]

    # ---- Relations ----

    def insert_relation(self, row: RelationRow) -> Optional[int]:
        try:
            if row.id:
                cur = self._db.execute_write(
                    "INSERT INTO relations "
                    "(id, source_type, source_id, target_type, target_id, relation, note) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (row.id, row.source_type.value, row.source_id,
                     row.target_type.value, row.target_id, row.relation, row.note),
                )
            else:
                cur = self._db.execute_write(
                    "INSERT INTO relations "
                    "(source_type, source_id, target_type, target_id, relation, note) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (row.source_type.value, row.source_id, row.target_type.value,
                     row.target_id, row.relation, row.note),
                )
            self._db.commit()
            return cur.lastrowid
        except sqlite3.IntegrityError:
            # UNIQUE constraint violation — relation already exists.
            return None

    def delete_relation(
        self, source_type: EntityType, source_id: int,
        target_type: EntityType, target_id: int, relation: str,
        *, caller: Optional[str] = None,
    ) -> int:
        cur = self._db.execute_write(
            "DELETE FROM relations WHERE source_type = ? AND source_id = ? "
            "AND target_type = ? AND target_id = ? AND relation = ?",
            (source_type.value, source_id, target_type.value, target_id, relation),
        )
        self._db.commit()
        return cur.rowcount

    def list_outgoing_relations(
        self, source_type: EntityType, source_id: int,
        *, caller: Optional[str] = None,
    ) -> list[RelationRow]:
        rows = self._db.execute(
            "SELECT * FROM relations WHERE source_type = ? AND source_id = ?",
            (source_type.value, source_id),
        ).fetchall()
        return [_relation_from_row(r) for r in rows]

    def list_incoming_relations(
        self, target_type: EntityType, target_id: int,
        *, caller: Optional[str] = None,
    ) -> list[RelationRow]:
        rows = self._db.execute(
            "SELECT * FROM relations WHERE target_type = ? AND target_id = ?",
            (target_type.value, target_id),
        ).fetchall()
        return [_relation_from_row(r) for r in rows]

    # ---- Sessions + snapshots ----

    def insert_session(self, row: SessionRow) -> int:
        if row.id:
            cur = self._db.execute_write(
                "INSERT INTO sessions "
                "(id, status, current_task, findings_summary, next_steps, blockers, context_snapshot, principal, workspace, claims) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (row.id, row.status, row.current_task, row.findings_summary,
                 row.next_steps, row.blockers, row.context_snapshot,
                 row.principal, row.workspace, row.claims),
            )
        else:
            cur = self._db.execute_write(
                "INSERT INTO sessions "
                "(status, current_task, findings_summary, next_steps, blockers, context_snapshot, principal, workspace, claims) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (row.status, row.current_task, row.findings_summary,
                 row.next_steps, row.blockers, row.context_snapshot,
                 row.principal, row.workspace, row.claims),
            )
        self._db.commit()
        return cur.lastrowid

    def get_last_session(
        self, *, caller: Optional[str] = None,
        principal: Optional[str] = None, workspace: Optional[str] = None,
    ) -> Optional[SessionRow]:
        # issue #116: with a scope key, prefer the latest row for THIS
        # principal/workspace, falling back to a NULL-scope (pre-migration /
        # unscoped) row — scoped sorts first, NULL last. With no scope key
        # (local/unauthenticated), keep the original global-latest behavior.
        if principal is None and workspace is None:
            r = self._db.execute(
                "SELECT * FROM sessions ORDER BY id DESC LIMIT 1"
            ).fetchone()
            return _session_from_row(r) if r else None
        conds, where_params, order, order_params = [], [], [], []
        # COALESCE(.. , 0): a NULL-scope (fallback) row makes `col = ?` evaluate
        # to NULL. SQLite happens to sort NULL LAST under DESC (so the exact
        # match already wins here), but Postgres sorts it FIRST — fold NULL to a
        # concrete 0 so BOTH dialects rank the exact match over the fallback and
        # cannot drift (issue #116 cross-adapter bug; kept identical to the PG
        # adapter's COALESCE(.., FALSE)).
        if principal is not None:
            conds.append("(principal = ? OR principal IS NULL)")
            where_params.append(principal)
            order.append("COALESCE(principal = ?, 0) DESC")
            order_params.append(principal)
        if workspace is not None:
            conds.append("(workspace = ? OR workspace IS NULL)")
            where_params.append(workspace)
            order.append("COALESCE(workspace = ?, 0) DESC")
            order_params.append(workspace)
        where = " AND ".join(conds)
        order_sql = ", ".join(order + ["id DESC"])  # exact-scope match first, newest within
        r = self._db.execute(
            f"SELECT * FROM sessions WHERE {where} ORDER BY {order_sql} LIMIT 1",
            (*where_params, *order_params),
        ).fetchone()
        return _session_from_row(r) if r else None

    def next_snapshot_seq(self, session_id: Optional[int]) -> int:
        if session_id is None:
            r = self._db.execute(
                "SELECT COALESCE(MAX(sequence_num), 0) + 1 AS next_seq "
                "FROM snapshots WHERE session_id IS NULL"
            ).fetchone()
        else:
            r = self._db.execute(
                "SELECT COALESCE(MAX(sequence_num), 0) + 1 AS next_seq "
                "FROM snapshots WHERE session_id = ?",
                (session_id,),
            ).fetchone()
        return r["next_seq"]

    def insert_snapshot(self, row: SnapshotRow) -> int:
        if row.id:
            cur = self._db.execute_write(
                "INSERT INTO snapshots "
                "(id, session_id, sequence_num, goal, progress, open_questions, blockers, "
                " next_steps, active_files, key_decisions, claims) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (row.id, row.session_id, row.sequence_num, row.goal, row.progress,
                 row.open_questions, row.blockers, row.next_steps,
                 row.active_files, row.key_decisions, row.claims),
            )
        else:
            cur = self._db.execute_write(
                "INSERT INTO snapshots "
                "(session_id, sequence_num, goal, progress, open_questions, blockers, "
                " next_steps, active_files, key_decisions, claims) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (row.session_id, row.sequence_num, row.goal, row.progress,
                 row.open_questions, row.blockers, row.next_steps,
                 row.active_files, row.key_decisions, row.claims),
            )
        self._db.commit()
        return cur.lastrowid

    def get_last_snapshot(
        self, *, caller: Optional[str] = None,
        principal: Optional[str] = None, workspace: Optional[str] = None,
    ) -> Optional[SnapshotRow]:
        if principal is None and workspace is None:
            r = self._db.execute(
                "SELECT * FROM snapshots ORDER BY id DESC LIMIT 1"
            ).fetchone()
            return _snapshot_from_row(r) if r else None
        # Same ranking as get_last_session: exact scope first, NULL scope as fallback.
        conds, where_params, order, order_params = [], [], [], []
        for col, value in (("principal", principal), ("workspace", workspace)):
            if value is not None:
                conds.append(f"(s.{col} = ? OR s.{col} IS NULL)")
                where_params.append(value)
                order.append(f"COALESCE(s.{col} = ?, 0) DESC")
                order_params.append(value)
        r = self._db.execute(
            "SELECT sn.* FROM snapshots sn LEFT JOIN sessions s ON s.id = sn.session_id "
            f"WHERE {' AND '.join(conds)} ORDER BY {', '.join(order + ['sn.id DESC'])} LIMIT 1",
            (*where_params, *order_params),
        ).fetchone()
        return _snapshot_from_row(r) if r else None

    # ---- Session metrics (v15) ----

    def upsert_session_metrics(self, row: SessionMetricsRow) -> None:
        self._db.execute_write(
            "INSERT INTO session_metrics "
            "(cc_session_id, project, first_seen_at, ended_at, out_tokens, "
            " in_tokens, cache_read_tokens, cache_write_tokens, loc_added, "
            " loc_removed, loc_churned, comment_lines_added, code_lines_added, "
            " edit_cycles_max, fixation_events, tool_failures, extras_json) "
            "VALUES (?, ?, ?, COALESCE(?, datetime('now')), ?, ?, ?, ?, ?, ?, ?, "
            " ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(cc_session_id) DO UPDATE SET "
            " project=excluded.project, first_seen_at=excluded.first_seen_at, "
            " ended_at=excluded.ended_at, out_tokens=excluded.out_tokens, "
            " in_tokens=excluded.in_tokens, cache_read_tokens=excluded.cache_read_tokens, "
            " cache_write_tokens=excluded.cache_write_tokens, loc_added=excluded.loc_added, "
            " loc_removed=excluded.loc_removed, loc_churned=excluded.loc_churned, "
            " comment_lines_added=excluded.comment_lines_added, "
            " code_lines_added=excluded.code_lines_added, "
            " edit_cycles_max=excluded.edit_cycles_max, "
            " fixation_events=excluded.fixation_events, "
            " tool_failures=excluded.tool_failures, extras_json=excluded.extras_json",
            (row.cc_session_id, row.project, row.first_seen_at, row.ended_at,
             row.out_tokens, row.in_tokens, row.cache_read_tokens,
             row.cache_write_tokens, row.loc_added, row.loc_removed, row.loc_churned,
             row.comment_lines_added, row.code_lines_added, row.edit_cycles_max,
             row.fixation_events, row.tool_failures, row.extras_json),
        )
        self._db.commit()

    def list_session_metrics(
        self, *, after_id: int = 0, limit: int = 20, project: Optional[str] = None,
        caller: Optional[str] = None,
    ) -> list[SessionMetricsRow]:
        if project:
            rows = self._db.execute(
                "SELECT * FROM session_metrics WHERE id > ? AND project = ? "
                "ORDER BY id DESC LIMIT ?",
                (after_id, project, limit),
            ).fetchall()
        else:
            rows = self._db.execute(
                "SELECT * FROM session_metrics WHERE id > ? ORDER BY id DESC LIMIT ?",
                (after_id, limit),
            ).fetchall()
        return [_session_metrics_from_row(r) for r in rows]

    # ---- Cross-entity (enum-driven) ----

    @_mirrored(None, _arg_ids("entity_id"))
    def set_pinned(self, entity_type: EntityType, entity_id: int, value: bool) -> None:
        table = _ENTITY_TABLE[entity_type]
        self._db.execute_write(
            f"UPDATE {table} SET pinned = ? WHERE id = ?",
            (1 if value else 0, entity_id),
        )
        self._db.commit()

    def count_by_type(
        self,
        entity_type: EntityType,
        *,
        project: Optional[str] = None,
        pinned: Optional[bool] = None,
        caller: Optional[str] = None,
    ) -> int:
        table = _ENTITY_TABLE[entity_type]
        clauses: list[str] = []
        params: list[Any] = []
        if project is not None:
            # `project` column doesn't exist on rules — caller error if requested.
            if table == "rules":
                raise ValueError("rules has no project column; do not pass project=")
            # Strict equality: this is the count_by_type contract. Search uses
            # the legacy OR-with-NULL semantics in its own filter.
            clauses.append("project = ?")
            params.append(project)
        if pinned is not None:
            clauses.append("pinned = ?")
            params.append(1 if pinned else 0)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        r = self._db.execute(
            f"SELECT COUNT(*) AS cnt FROM {table}{where}",
            tuple(params),
        ).fetchone()
        return r["cnt"]

    def list_pinned(
        self, entity_type: EntityType, *, caller: Optional[str] = None
    ) -> list[Any]:
        table = _ENTITY_TABLE[entity_type]
        rows = self._db.execute(
            f"SELECT * FROM {table} WHERE pinned = 1 ORDER BY id"
        ).fetchall()
        # Hydrate to the appropriate dataclass.
        if entity_type is EntityType.KNOWLEDGE:
            return [_knowledge_from_row(r) for r in rows]
        if entity_type is EntityType.NEGATIVE:
            return [_negative_from_row(r) for r in rows]
        if entity_type is EntityType.ERROR:
            return [_error_from_row(r) for r in rows]
        if entity_type is EntityType.RULE:
            return [_rule_from_row(r) for r in rows]
        raise ValueError(f"unknown EntityType {entity_type}")

    def entry_exists(
        self, entity_type: EntityType, entity_id: int,
        *, caller: Optional[str] = None,
    ) -> bool:
        table = _ENTITY_TABLE[entity_type]
        r = self._db.execute(
            f"SELECT 1 FROM {table} WHERE id = ? LIMIT 1",
            (entity_id,),
        ).fetchone()
        return r is not None

    def find_by_id(
        self, entity_type: EntityType, entity_id: int,
        *, caller: Optional[str] = None,
    ) -> Optional[Any]:
        table = _ENTITY_TABLE[entity_type]
        row = self._db.execute(
            f"SELECT * FROM {table} WHERE id = ?",
            (entity_id,),
        ).fetchone()
        if row is None:
            return None
        if entity_type is EntityType.KNOWLEDGE:
            return _knowledge_from_row(row)
        if entity_type is EntityType.NEGATIVE:
            return _negative_from_row(row)
        if entity_type is EntityType.ERROR:
            return _error_from_row(row)
        if entity_type is EntityType.RULE:
            return _rule_from_row(row)
        raise ValueError(f"unknown EntityType {entity_type}")

    # ---- Bulk iteration (migrate CLI) ----

    def iter_entries(
        self, entity_type: EntityType, *, caller: Optional[str] = None,
    ) -> Iterator[Any]:
        table = _ENTITY_TABLE[entity_type]
        hydrate = {
            EntityType.KNOWLEDGE: _knowledge_from_row,
            EntityType.NEGATIVE:  _negative_from_row,
            EntityType.ERROR:     _error_from_row,
            EntityType.RULE:      _rule_from_row,
        }[entity_type]
        rows = self._db.execute(
            f"SELECT * FROM {table} ORDER BY id"
        ).fetchall()
        for r in rows:
            yield hydrate(r)

    def page_entries(
        self, entity_type: EntityType, *, after_id: int = 0,
        limit: int = 100, caller: Optional[str] = None,
    ) -> list[Any]:
        """One keyset page of an entity type: rows with id > after_id in
        id-ascending order, capped at `limit`. Powers scroll_entries (#104).
        Keyset (not OFFSET) so paging stays stable while the corpus mutates."""
        table = _ENTITY_TABLE[entity_type]
        hydrate = {
            EntityType.KNOWLEDGE: _knowledge_from_row,
            EntityType.NEGATIVE:  _negative_from_row,
            EntityType.ERROR:     _error_from_row,
            EntityType.RULE:      _rule_from_row,
        }[entity_type]
        rows = self._db.execute(
            f"SELECT * FROM {table} WHERE id > ? ORDER BY id LIMIT ?",
            (after_id, limit),
        ).fetchall()
        return [hydrate(r) for r in rows]

    def iter_sessions(
        self, *, caller: Optional[str] = None,
    ) -> Iterator[SessionRow]:
        rows = self._db.execute(
            "SELECT * FROM sessions ORDER BY id"
        ).fetchall()
        for r in rows:
            yield _session_from_row(r)

    def iter_snapshots(
        self, *, caller: Optional[str] = None,
    ) -> Iterator[SnapshotRow]:
        rows = self._db.execute(
            "SELECT * FROM snapshots ORDER BY id"
        ).fetchall()
        for r in rows:
            yield _snapshot_from_row(r)

    def iter_relations(
        self, *, caller: Optional[str] = None,
    ) -> Iterator[RelationRow]:
        rows = self._db.execute(
            "SELECT * FROM relations ORDER BY id"
        ).fetchall()
        for r in rows:
            yield _relation_from_row(r)

    def bump_sequences(self) -> None:
        """No-op on SQLite — ROWID auto-advances past any explicit id."""
        return None

    # ---- Engine-wide counters ----

    def count_relations(self, *, caller: Optional[str] = None) -> int:
        r = self._db.execute("SELECT COUNT(*) AS cnt FROM relations").fetchone()
        return r["cnt"]

    def count_snapshots(self, *, caller: Optional[str] = None) -> int:
        r = self._db.execute("SELECT COUNT(*) AS cnt FROM snapshots").fetchone()
        return r["cnt"]

    def count_recent_knowledge(
        self, since_days: float, *, caller: Optional[str] = None,
    ) -> int:
        # julianday-based to match SQLite's recency model exactly.
        r = self._db.execute(
            "SELECT COUNT(*) AS cnt FROM knowledge "
            "WHERE julianday('now') - julianday(created_at) < ?",
            (float(since_days),),
        ).fetchone()
        return r["cnt"]

    def count_stale_knowledge(
        self,
        threshold_days: float = 90.0,
        *,
        caller: Optional[str] = None,
    ) -> int:
        r = self._db.execute(
            "SELECT COUNT(*) AS cnt FROM knowledge "
            "WHERE julianday('now') - julianday(created_at) > ? "
            "AND (last_hit_at IS NULL "
            "     OR julianday('now') - julianday(last_hit_at) > ?) "
            "AND pinned = 0",
            (float(threshold_days), float(threshold_days)),
        ).fetchone()
        return r["cnt"]
