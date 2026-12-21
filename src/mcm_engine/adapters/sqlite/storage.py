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
    facets_text as _facets_text,
    from_entry,
)
from ...integrity import Report as _Report, enforce as _enforce, repair_log as _repair_log
from ...legacy import contract as _contract
from ...typed import TypedEntries
from .legacy import OldTables

import sqlite3
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator, Optional, Sequence

from ...backends import (
    CONTRACT_VERSION,
    Capability,
    EntityType,
    KnowledgeRow,
    RelationOriginRow,
    RelationRow,
    RuleEventRow,
    RuleRow,
    SessionMetricsRow,
    SessionRow,
    SnapshotRow,
    StorageIdentity,
    VerdictRow,
    ClientKeyKnown,
    ClientRow,
    LINK_PATHS,
    LinkUseRow,
    checked_link_counts,
    PairingRow,
)
from ...db import KnowledgeDB, atomic as _atomic, log
from ...schema import INTEGRITY_TRIGGERS, VERSION_SQL, migrate_core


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


def private_copy(path: str, to: str) -> Optional[int]:
    """Copy a store to ``to`` through a read-only connection (the source is
    not written, #272). Returns the source's schema version."""
    src = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        dst = sqlite3.connect(to)
        try:
            src.backup(dst)
        finally:
            dst.close()
        try:
            row = src.execute(VERSION_SQL).fetchone()
        except sqlite3.OperationalError:
            row = None
        return row[0] if row else None
    finally:
        src.close()


def _load_facets(raw: Any) -> dict:
    try:
        got = _json.loads(raw) if raw else {}
    except (TypeError, ValueError):
        return {}
    return got if isinstance(got, dict) else {}


def _entry_from_row(r: sqlite3.Row) -> Entry:
    facets = _load_facets(_col(r, "facets_json"))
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


def _col(r: sqlite3.Row, key: str, default: Any = None) -> Any:
    """Tolerant column access — returns default if the column is absent from
    the row (e.g. a query written before a migration added the column)."""
    try:
        return r[key]
    except (KeyError, IndexError):
        return default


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


class SqliteStorage(TypedEntries):
    """StorageBackend implementation against SQLite + FTS5."""

    CONTRACT_VERSION: int = CONTRACT_VERSION
    capabilities: set[Capability] = {
        Capability.SESSION_HISTORY, Capability.RELATION_LIMIT, Capability.RELATION_ORIGIN,
        Capability.RUMINATE_VERDICTS, Capability.CLIENT_REGISTRY, Capability.LINK_USE}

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
        # #193: a 4.x store is checked against its old tables one last time and
        # loses them; the views left in their place stop a 4.x build starting.
        old = OldTables(self._db)
        state = old.state()
        with self.transaction():
            if state == "tables":
                _contract(self, old)
            old.settle()
            # #272: rows the triggers would reject are repaired or stop the start.
            self.integrity_report = _Report()
            state = self._constrained()
            if state != "current":
                self.integrity_report = _enforce(self)
                for line in _repair_log(self.integrity_report):
                    log(line)
                for name, body in INTEGRITY_TRIGGERS.items():
                    self._db.execute_write(f"DROP TRIGGER IF EXISTS {name}")
                    self._db.execute_write(f"CREATE TRIGGER {name} {body}")

    def _select(self, sql: str, params: tuple = ()) -> list[dict]:
        return [dict(r) for r in self._db.execute(sql, params).fetchall()]

    @_atomic
    def _delete_relation_id(self, relation_id: int) -> None:
        self._db.execute_write("DELETE FROM relations WHERE id = ?", (relation_id,))

    @_atomic
    def _exec(self, sql: str, params: tuple = ()) -> None:
        self._db.execute_write(
            sql, tuple(_iso(v) if isinstance(v, datetime) else v for v in params))
        self._db.commit()

    _mark = "?"

    def _constrained(self) -> str:
        """``none`` (no triggers yet), ``old`` (triggers of an earlier version)
        or ``current``."""
        have = {r["name"]: r["sql"] for r in self._select(
            "SELECT name, sql FROM sqlite_master WHERE type = 'trigger'")}
        if "entries_check_bi" not in have:
            return "none"
        want = {name: f"CREATE TRIGGER {name} {body}" for name, body in INTEGRITY_TRIGGERS.items()}
        return "current" if all(have.get(n) == s for n, s in want.items()) else "old"

    def old_tables(self) -> Optional[OldTables]:
        """The reader for the four old tables, while a 4.x store still has them."""
        old = OldTables(self._db)
        return old if old.state() == "tables" else None

    def _now(self) -> datetime:
        return datetime.now(_timezone.utc).replace(microsecond=0, tzinfo=None)

    @_atomic
    def _insert_outcome(self, kind: str, entry_id: int, actor: str, passed: bool) -> None:
        self._db.execute_write(
            "INSERT INTO rule_outcomes (kind, rule_id, actor, passed) VALUES (?, ?, ?, ?)",
            (kind, entry_id, actor, 1 if passed else 0))
        self._db.commit()

    @_atomic
    def _one_timestamp_shape(self) -> None:
        # Entries copied before #240 hold 'T'-separated timestamps.
        for col in ("valid_until", "last_hit_at", "created_at", "updated_at"):
            self._db.execute_write(
                f"UPDATE entries SET {col} = replace({col}, 'T', ' ') "
                f"WHERE {col} LIKE '____-__-__T%'")
        self._db.commit()

    @_atomic
    def _backfill_facets_text(self) -> None:
        # facets_text is derived: re-derive any row that no longer matches, so a
        # change to the derivation reaches rows already stored (#181, #239). The
        # entries_au trigger re-indexes them.
        rows = self._db.execute(
            "SELECT rowid AS rid, kind, subkind, facets_json, facets_text FROM entries"
        ).fetchall()
        changed = False
        for r in rows:
            facets = _load_facets(r["facets_json"])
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

    # ---- entries lookups by a field other than id (#193) ----

    def _rows(self, kind: str, where: str, params: tuple = (), *,
              order: str = "id", limit: Optional[int] = None) -> list[Any]:
        sql = f"SELECT * FROM entries WHERE kind = ? AND {where} ORDER BY {order}"
        args: tuple = (kind, *params)
        if limit is not None:
            sql += " LIMIT ?"
            args += (limit,)
        return [from_entry(_entry_from_row(r)) for r in self._db.execute(sql, args).fetchall()]

    def _one_row(self, kind: str, where: str, params: tuple) -> Optional[Any]:
        rows = self._rows(kind, where, params, limit=1)
        return rows[0] if rows else None

    def _count(self, kind: str, where: str, params: tuple) -> int:
        return self._db.execute(
            f"SELECT COUNT(*) AS cnt FROM entries WHERE kind = ? AND {where}",
            (kind, *params)).fetchone()["cnt"]

    def find_knowledge_by_topic_kind(self, topic: str, kind: str, *, caller: Optional[str] = None) -> Optional[KnowledgeRow]:
        return self._one_row("knowledge", "title = ? AND subkind = ? AND status = 'active'", (topic, kind))

    def find_similar_knowledge(self, topic: str, *, caller: Optional[str] = None) -> Optional[KnowledgeRow]:
        from ...db import sanitize_fts
        from ...schema import entries_fts_table

        fts = entries_fts_table("knowledge")
        try:
            r = self._db.execute(
                f"SELECT e.* FROM {fts} f JOIN entries e ON e.kind = 'knowledge' AND e.id = f.rowid "
                f"WHERE {fts} MATCH ? ORDER BY rank, e.id DESC LIMIT 1",
                (sanitize_fts(topic),)).fetchone()
        except sqlite3.OperationalError as e:
            if not _is_fts_query_error(e):
                raise
            r = None
        return from_entry(_entry_from_row(r)) if r else None

    def list_unlinked_knowledge(
        self, limit: int = 5, *, caller: Optional[str] = None
    ) -> list[KnowledgeRow]:
        """Most-recent knowledge rows that take part in no relation: the
        `link_knowledge` candidates surfaced at session end."""
        return self._rows(
            "knowledge",
            "NOT EXISTS (SELECT 1 FROM relations r WHERE "
            "(r.source_type = 'knowledge' AND r.source_id = entries.id) OR "
            "(r.target_type = 'knowledge' AND r.target_id = entries.id))",
            order="created_at DESC, id DESC", limit=limit)

    def list_promotable_knowledge(
        self, min_hits: int = 5, limit: int = 5, *, caller: Optional[str] = None
    ) -> list[KnowledgeRow]:
        """Knowledge rows hit at least `min_hits` times, most-hit first: the
        `promote_to_rule` candidates."""
        return self._rows("knowledge", "hit_count >= ?", (min_hits,),
                          order="hit_count DESC, id DESC", limit=limit)

    # ---- Negative ----

    # ---- Errors ----

    # ---- Unified entries (issue #179) ----

    @_atomic
    def insert_entry(
        self, entry: Entry, *, if_absent: bool = False, keep_id: bool = False,
    ) -> Optional[int]:
        new = not keep_id and not (entry.id and entry.id > 0)
        eid = self.next_entry_id(entry.kind) if new else entry.id
        created = _iso(entry.created_at)
        updated = _iso(entry.updated_at)
        if not keep_id:  # keep_id carries a row over as it is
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
        if not new:
            self._db.execute_write(
                "INSERT INTO entry_ids (kind, next_id) VALUES (?, ?) "
                "ON CONFLICT(kind) DO UPDATE SET next_id = MAX(next_id, excluded.next_id)",
                (entry.kind, max(eid + 1, 1)))
        self._db.commit()
        return None if (if_absent and cur.rowcount == 0) else eid

    @_atomic
    def update_entry(self, kind: str, entry_id: int, *, touch: bool = True, **fields: Any) -> None:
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
        stamp = "" if ("updated_at" in fields or not touch) else ", updated_at = datetime('now')"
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

    def find_entry(self, kind: str, entry_id: int, *, lock: bool = False) -> Optional[Entry]:
        # `lock` is for adapters with row locks; here a transaction holds the connection.
        r = self._db.execute(
            "SELECT * FROM entries WHERE kind = ? AND id = ?", (kind, entry_id)
        ).fetchone()
        return _entry_from_row(r) if r else None

    @_atomic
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

    @_atomic
    def seed_entry_ids(self, kind: str) -> None:
        r = self._db.execute(
            "SELECT MAX(COALESCE(MAX(id), 0), 0) AS m FROM entries WHERE kind = ?", (kind,)).fetchone()
        self._db.execute_write(
            "INSERT INTO entry_ids (kind, next_id) VALUES (?, ?) "
            "ON CONFLICT(kind) DO UPDATE SET next_id = MAX(next_id, excluded.next_id)",
            (kind, int(r["m"]) + 1),
        )
        self._db.commit()

    def entries_facets_text(self, kind: str) -> dict[int, Optional[str]]:
        rows = self._db.execute(
            "SELECT id, facets_text FROM entries WHERE kind = ?", (kind,)).fetchall()
        return {r["id"]: r["facets_text"] for r in rows}

    # ---- Rules ----

    def find_rule_by_title(self, title: str, *, caller: Optional[str] = None) -> Optional[RuleRow]:
        return self._one_row("rule", "title = ? AND status = 'active'", (title,))

    def find_rule_by_file_path(self, file_path: str, *, caller: Optional[str] = None) -> Optional[RuleRow]:
        return self._one_row("rule", "json_extract(facets_json, '$.file_path') = ?", (file_path,))

    def find_rule_by_content_hash(self, content_hash: str, *, caller: Optional[str] = None) -> Optional[RuleRow]:
        """First active rule (not archived, not superseded) with this content hash (#54)."""
        if not content_hash:
            return None
        return self._one_row(
            "rule", "json_extract(facets_json, '$.content_hash') = ? AND NOT COALESCE(json_extract(facets_json, '$.archived'), 0) AND status = 'active'",
            (content_hash,))

    def list_rules_with_file_paths(self, *, caller: Optional[str] = None) -> list[RuleRow]:
        return self._rows("rule", "COALESCE(json_extract(facets_json, '$.file_path'), '') != ''")

    def list_rules(
        self, *, include_archived: bool = False, min_importance: int = 0,
        limit: Optional[int] = None, caller: Optional[str] = None,
    ) -> list[RuleRow]:
        """Rules for the hierarchy tuning surface (#64), highest importance first.
        A recalled rule is in quarantine, not here (#275)."""
        where = "COALESCE(json_extract(facets_json, '$.importance'), 0) >= ?"
        if not include_archived:
            where += " AND NOT COALESCE(json_extract(facets_json, '$.archived'), 0)"
        return self._rows("rule", where, (min_importance,),
                          order="COALESCE(json_extract(facets_json, '$.importance'), 0) DESC, id", limit=limit)

    def list_archived_rules(self, *, caller: Optional[str] = None) -> list[RuleRow]:
        return self._rows("rule", "COALESCE(json_extract(facets_json, '$.archived'), 0)")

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

    def list_outcomes(self, kind: str, entry_id: int) -> list:
        """(actor, passed) rows for one entry, oldest first (#36, #232)."""
        rows = self._db.execute(
            "SELECT actor, passed FROM rule_outcomes WHERE kind = ? AND rule_id = ? ORDER BY id",
            (kind, entry_id),
        ).fetchall()
        return [(r["actor"], bool(r["passed"])) for r in rows]

    @_atomic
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

    @_atomic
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
        except sqlite3.IntegrityError as e:
            if "UNIQUE" not in str(e):
                raise
            return None  # the relation already exists

    def delete_relation(
        self, source_type: EntityType, source_id: int,
        target_type: EntityType, target_id: int, relation: str,
        *, caller: Optional[str] = None,
    ) -> int:
        link = (source_type.value, source_id, target_type.value, target_id, relation)
        with self.transaction():
            n = self._db.execute_write(
                "DELETE FROM relations WHERE source_type = ? AND source_id = ? "
                "AND target_type = ? AND target_id = ? AND relation = ?", link).rowcount
            if n:  # #413: an inferred link someone removed is recorded as removed, then
                self._db.execute_write(
                    "UPDATE relation_origins SET ended_reason = 'removed', ended_at = datetime('now') "
                    "WHERE ended_reason IS NULL AND source_type = ? AND source_id = ? "
                    "AND target_type = ? AND target_id = ? AND relation = ?", link)
        return n

    def list_outgoing_relations(
        self, source_type: EntityType, source_id: int,
        *, caller: Optional[str] = None, limit: Optional[int] = None,
    ) -> list[RelationRow]:
        return self._relations("source", source_type, source_id, limit)

    def list_incoming_relations(
        self, target_type: EntityType, target_id: int,
        *, caller: Optional[str] = None, limit: Optional[int] = None,
    ) -> list[RelationRow]:
        return self._relations("target", target_type, target_id, limit)

    def _relations(self, end: str, etype: EntityType, entry_id: int, limit: Optional[int]) -> list[RelationRow]:
        if limit is not None and limit <= 0:
            return []
        sql = f"SELECT * FROM relations WHERE {end}_type = ? AND {end}_id = ?"
        params: tuple[Any, ...] = (etype.value, entry_id)
        if limit is not None:
            sql, params = sql + " ORDER BY id LIMIT ?", (*params, limit)
        return [_relation_from_row(r) for r in self._db.execute(sql, params).fetchall()]

    def insert_relation_with_origin(
        self, row: RelationRow, origin: str, run_id: str,
        source_rev: Optional[str], target_rev: Optional[str], answered_by: Optional[str] = None,
    ) -> Optional[int]:
        link = (row.source_type.value, row.source_id, row.target_type.value, row.target_id,
                row.relation)
        with self.transaction():
            try:
                new_id = self._db.execute_write(
                    "INSERT INTO relations (source_type, source_id, target_type, target_id, relation, note) VALUES (?, ?, ?, ?, ?, ?)",
                    (*link, row.note)).lastrowid
            except sqlite3.IntegrityError:
                return None  # it exists, or an end names no entry; the statement wrote nothing
            self._db.execute_write(
                "INSERT INTO relation_origins (source_type, source_id, target_type, target_id, relation, origin, run_id, source_rev, target_rev, "
                "answered_by) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (*link, origin, run_id, source_rev, target_rev, answered_by))
        return new_id

    def list_relation_origins(self, *, run_id: Optional[str] = None,
                              touching: Optional[tuple] = None) -> list[RelationOriginRow]:
        kind, eid = touching or (None, None)
        rows = self._db.execute(
            "SELECT * FROM relation_origins WHERE (? IS NULL OR run_id = ?) AND (? IS NULL "
            "OR (source_type = ? AND source_id = ?) OR (target_type = ? AND target_id = ?)) ORDER BY id",
            (run_id, run_id, kind, kind, eid, kind, eid)).fetchall()
        return [RelationOriginRow(
            id=r["id"], source_type=r["source_type"], source_id=r["source_id"],
            target_type=r["target_type"], target_id=r["target_id"], relation=r["relation"],
            origin=r["origin"], run_id=r["run_id"],
            source_rev=r["source_rev"], target_rev=r["target_rev"],
            created_at=_parse_dt(r["created_at"]), ended_reason=r["ended_reason"],
            ended_at=_parse_dt(r["ended_at"]), answered_by=r["answered_by"]) for r in rows]

    def end_relation_origins(self, origin_ids: Sequence[int], reason: str) -> int:
        ids = _json.dumps([int(i) for i in origin_ids])
        with self.transaction():
            self._db.execute_write(
                "DELETE FROM relations WHERE (source_type, source_id, target_type, target_id, relation) IN "
                "(SELECT source_type, source_id, target_type, target_id, relation FROM relation_origins WHERE ended_reason IS NULL "
                "AND id IN (SELECT value FROM json_each(?)))", (ids,))
            return self._db.execute_write(
                "UPDATE relation_origins SET ended_reason = ?, ended_at = datetime('now') "
                "WHERE ended_reason IS NULL AND id IN (SELECT value FROM json_each(?))",
                (reason, ids)).rowcount

    def delete_relations_by_run(self, run_id: str) -> int:
        with self.transaction():
            n = self._db.execute_write(
                "DELETE FROM relations WHERE (source_type, source_id, target_type, target_id, relation) IN "
                "(SELECT source_type, source_id, target_type, target_id, relation FROM relation_origins WHERE run_id = ? AND ended_reason IS NULL)",
                (run_id,)).rowcount
            self._db.execute_write("DELETE FROM relation_origins WHERE run_id = ?", (run_id,))
        return n

    @_atomic
    def copy_relation_origin(self, row: RelationOriginRow) -> None:
        self._db.execute_write(
            "INSERT INTO relation_origins (id, source_type, source_id, target_type, target_id, relation, origin, run_id, source_rev, target_rev, "
            "created_at, ended_reason, ended_at, answered_by) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, COALESCE(?, datetime('now')), ?, ?, ?)",
            (row.id or None, row.source_type, row.source_id, row.target_type, row.target_id,
             row.relation, row.origin, row.run_id, row.source_rev, row.target_rev,
             _iso(row.created_at), row.ended_reason, _iso(row.ended_at), row.answered_by))
        self._db.commit()

    def record_verdicts(self, rows: Sequence[VerdictRow]) -> int:
        rows = list(rows)
        if not rows:
            return 0
        with self.transaction():
            for r in rows:
                self._db.execute_write(
                    "INSERT INTO ruminate_verdicts (source_type, source_id, target_type, target_id, judge, verdict, source_rev, target_rev, "
                    "run_id, created_at, answered_by) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, COALESCE(?, datetime('now')), ?) "
                    "ON CONFLICT (source_type, source_id, target_type, target_id, judge) DO UPDATE SET "
                    "verdict = excluded.verdict, source_rev = excluded.source_rev, "
                    "target_rev = excluded.target_rev, run_id = excluded.run_id, "
                    "created_at = excluded.created_at, answered_by = excluded.answered_by",
                    (r.source_type, r.source_id, r.target_type, r.target_id, r.judge, r.verdict,
                     r.source_rev, r.target_rev, r.run_id, _iso(r.created_at), r.answered_by))
        return len(rows)

    def list_verdicts(self, *, judge: Optional[str] = None) -> list[VerdictRow]:
        rows = self._db.execute(
            "SELECT * FROM ruminate_verdicts WHERE (? IS NULL OR judge = ?) ORDER BY id",
            (judge, judge)).fetchall()
        return [VerdictRow(
            id=r["id"], source_type=r["source_type"], source_id=r["source_id"],
            target_type=r["target_type"], target_id=r["target_id"], judge=r["judge"],
            verdict=r["verdict"], source_rev=r["source_rev"], target_rev=r["target_rev"],
            run_id=r["run_id"], created_at=_parse_dt(r["created_at"]), answered_by=r["answered_by"]) for r in rows]

    # ---- Clients + pairing tokens (#438) ----

    def add_pairing(self, tid: str, secret_hash: str, name: str, now: int, expires_at: int) -> None:
        with self.transaction():
            self._db.execute_write("DELETE FROM pairing_tokens WHERE expires_at < ?", (now - 86400,))
            self._db.execute_write(
                "INSERT INTO pairing_tokens (tid, secret_hash, name, created_at, expires_at) VALUES (?, ?, ?, ?, ?)",
                (tid, secret_hash, name, now, expires_at))

    def get_pairing(self, tid: str) -> Optional[PairingRow]:
        r = self._db.execute("SELECT * FROM pairing_tokens WHERE tid = ?", (tid,)).fetchone()
        return PairingRow.of(r) if r else None

    def enroll_client(self, tid: str, secret_hash: str, now: int, name: str, spki: str) -> Optional[ClientRow]:
        with self.transaction():
            # The one statement a second caller loses on: it finds used_at already set.
            took = self._db.execute_write(
                "UPDATE pairing_tokens SET used_at = ? WHERE tid = ? AND secret_hash = ? "
                "AND used_at IS NULL AND expires_at > ?", (now, tid, secret_hash, now)).rowcount
            if took != 1:
                return None
            added = self._db.execute_write(
                "INSERT INTO clients (name, spki, enrolled_at) "
                "SELECT COALESCE(NULLIF(?, ''), NULLIF(name, ''), 'client'), ?, ? FROM pairing_tokens WHERE tid = ? "
                "ON CONFLICT (spki) DO NOTHING", (name, spki, now, tid)).rowcount
            if added != 1:
                raise ClientKeyKnown(spki)  # leaves the block, so the token is unused again
            self._db.execute_write(
                "UPDATE pairing_tokens SET client_id = (SELECT id FROM clients WHERE spki = ?) WHERE tid = ?",
                (spki, tid))
            return self.get_client(spki)

    def get_client(self, spki: str) -> Optional[ClientRow]:
        r = self._db.execute("SELECT * FROM clients WHERE spki = ?", (spki,)).fetchone()
        return ClientRow.of(r) if r else None

    def list_clients(self) -> list[ClientRow]:
        rows = self._db.execute("SELECT * FROM clients ORDER BY id").fetchall()
        return [ClientRow.of(r) for r in rows]

    def _client_write(self, sql: str, params: tuple) -> int:
        with self.transaction():  # the block's end is the commit; a bare execute_write leaves the store locked
            return self._db.execute_write(sql, params).rowcount

    def revoke_client(self, client_id: int, now: int) -> bool:
        return self._client_write(
            "UPDATE clients SET revoked_at = ? WHERE id = ? AND revoked_at IS NULL", (now, client_id)) == 1

    def rename_client(self, client_id: int, name: str) -> bool:
        return self._client_write("UPDATE clients SET name = ? WHERE id = ?", (name, client_id)) == 1

    def set_client_admin(self, client_id: int, on: bool) -> bool:
        return self._client_write(
            "UPDATE clients SET admin = ? WHERE id = ? AND admin <> ?", (int(on), client_id, int(on))) == 1

    def touch_client(self, client_id: int, now: int) -> None:
        self._client_write("UPDATE clients SET last_seen_at = ? WHERE id = ?", (now, client_id))

    def copy_client(self, row: ClientRow) -> None:
        self._client_write(
            "INSERT INTO clients (id, name, spki, enrolled_at, last_seen_at, revoked_at, admin) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (row.id, row.name, row.spki, row.enrolled_at, row.last_seen_at, row.revoked_at, int(row.admin)))

    # ---- Requests per path (#455) ----

    def add_link_use(self, counts: dict[str, int], now: int) -> None:
        counts = checked_link_counts(counts)
        with self.transaction():
            for path, n in counts.items():
                self._db.execute_write(
                    "INSERT INTO link_use (path, requests, last_seen_at, since) VALUES (?, ?, ?, ?) "
                    "ON CONFLICT(path) DO UPDATE SET requests = requests + excluded.requests, "
                    "last_seen_at = MAX(COALESCE(last_seen_at, 0), excluded.last_seen_at)", (path, n, now, now))

    def list_link_use(self) -> list[LinkUseRow]:
        rows = self._db.execute("SELECT path, requests, last_seen_at, since FROM link_use ORDER BY path").fetchall()
        return [LinkUseRow.of(r) for r in rows]

    def begin_link_use(self, now: int) -> None:
        with self.transaction():
            for path in LINK_PATHS:
                self._db.execute_write(
                    "INSERT INTO link_use (path, requests, last_seen_at, since) VALUES (?, 0, NULL, ?) "
                    "ON CONFLICT(path) DO NOTHING", (path, now))

    def reset_link_use(self, now: int) -> None:
        with self.transaction():
            for path in LINK_PATHS:
                self._db.execute_write(
                    "INSERT INTO link_use (path, requests, last_seen_at, since) VALUES (?, 0, NULL, ?) "
                    "ON CONFLICT(path) DO UPDATE SET requests = 0, last_seen_at = NULL, since = excluded.since",
                    (path, now))

    # ---- Sessions + snapshots ----

    @_atomic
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

    def list_sessions(
        self, *, principal: Optional[str], workspace: Optional[str], limit: int,
        caller: Optional[str] = None,
    ) -> list[SessionRow]:
        if limit <= 0:
            return []
        rows = self._db.execute(
            "SELECT * FROM sessions WHERE principal IS ? AND workspace IS ? ORDER BY id DESC LIMIT ?",
            (principal, workspace, limit),
        ).fetchall()
        return [_session_from_row(r) for r in rows]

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

    @_atomic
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

    @_atomic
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

    # ---- Bulk iteration (migrate CLI) ----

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

    def count_recent_knowledge(self, since_days: float, *, caller: Optional[str] = None) -> int:
        return self._count("knowledge", "julianday('now') - julianday(created_at) < ?", (float(since_days),))

    def count_stale_knowledge(self, threshold_days: float = 90.0, *, caller: Optional[str] = None) -> int:
        t = float(threshold_days)
        return self._count(
            "knowledge",
            "julianday('now') - julianday(created_at) > ? AND (last_hit_at IS NULL OR julianday('now') - julianday(last_hit_at) > ?) "
            "AND pinned = 0", (t, t))
