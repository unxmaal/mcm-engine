"""The typed row API (``insert_rule``, ``update_knowledge``, ...) over
``entries`` (issue #193). One implementation for every storage adapter: a
change is read under a row lock, made on the typed row, projected back, and
only the columns and facets it moved are written, so what an entry holds that
its typed row has no field for is kept.
"""
from __future__ import annotations

import json
from dataclasses import replace
from datetime import datetime
from typing import Any, Callable, Iterator, Optional

from .backends import EntityType, Entry, QuarantineRow, RelationRow, RuleRow
from .entries import ENTRY_COLUMNS, FACET_COUNTERS, entry_from_doc, entry_to_doc, from_entry, to_entry
from .hierarchy import validated_metadata_updates
from .policies import policy_for
from .refs import load_refs
from . import schema as _sql

_UPDATABLE: dict[EntityType, frozenset] = {
    EntityType.KNOWLEDGE: frozenset({
        "topic", "kind", "summary", "detail", "tags", "project", "rationale",
        "alternatives", "refs_json", "valid_until"}),
    EntityType.NEGATIVE: frozenset({
        "category", "what_failed", "why_failed", "correct_approach", "severity", "project"}),
    EntityType.ERROR: frozenset({"pattern", "context", "root_cause", "fix", "tags", "project"}),
    EntityType.RULE: frozenset({
        "title", "keywords", "file_path", "description", "category", "content_hash",
        "content", "created_by", "updated_by"}),
}


class TypedEntries:
    """Mixin. The adapter supplies ``transaction``, ``find_entry(lock=)``,
    ``insert_entry``, ``update_entry(touch=)``, ``iter_entries_unified``,
    ``page_entries_unified``, ``count_entries``, ``insert_rule_event``,
    ``_insert_outcome``, ``list_outcomes``, ``_now``, and for the quarantine ``_select``,
    ``_exec`` and ``_mark`` (its parameter mark)."""

    # ---- one write path --------------------------------------------------------

    def _insert(self, etype: EntityType, row: Any) -> int:
        e = to_entry(etype, row)
        if e.created_at is None:
            e.created_at = self._now()
        if e.updated_at is None:
            e.updated_at = e.created_at
        return self.insert_entry(e, keep_id=bool(row.id))

    def _edit(
        self, etype: EntityType, entry_id: int, change: Callable[[Any], Any], *,
        touch: bool = True,
    ) -> Optional[Entry]:
        """Apply ``change`` (typed row in, typed row or None out) to one entry.
        None from ``change`` means the row is not in the state the move leaves,
        and nothing is written. Returns the entry as written, or None."""
        kind = etype.value
        with self.transaction():
            e = self.find_entry(kind, entry_id, lock=True)
            if e is None:
                return None
            before = from_entry(e)
            after = change(before)
            if after is None:
                return None
            e0, e1 = to_entry(etype, before), to_entry(etype, after)
            delta: dict[str, Any] = {
                c: getattr(e1, c) for c in ENTRY_COLUMNS
                if c != "facets" and getattr(e1, c) != getattr(e0, c)}
            if e1.facets != e0.facets:
                facets = dict(e.facets)
                for key in set(e0.facets) | set(e1.facets):
                    if e1.facets.get(key) != e0.facets.get(key):
                        if key in e1.facets:
                            facets[key] = e1.facets[key]
                        else:
                            facets.pop(key, None)
                delta["facets"] = facets
            if touch and "updated_at" not in delta:
                delta["updated_at"] = self._now()
            if delta:
                self.update_entry(kind, entry_id, touch=False, **delta)
            return self.find_entry(kind, entry_id)

    def _update(self, etype: EntityType, entry_id: int, fields: dict) -> None:
        if not fields:
            return
        bad = set(fields) - _UPDATABLE[etype]
        if bad:
            raise ValueError(f"unknown {etype.value} fields: {sorted(bad)}")
        fields = dict(fields)
        if "refs_json" in fields:
            v = fields.pop("refs_json")
            fields["references"] = v if isinstance(v, list) else load_refs(v)
        if isinstance(fields.get("valid_until"), str):
            fields["valid_until"] = datetime.fromisoformat(fields["valid_until"])
        self._edit(etype, entry_id, lambda row: replace(row, **fields))

    # ---- inserts and field updates ---------------------------------------------

    def insert_row(self, etype: EntityType, row: Any) -> int:
        """Insert a typed row of any kind (its id is kept when set)."""
        return self._insert(etype, row)

    def insert_knowledge(self, row) -> int:
        return self._insert(EntityType.KNOWLEDGE, row)

    def insert_negative(self, row) -> int:
        return self._insert(EntityType.NEGATIVE, row)

    def insert_error(self, row) -> int:
        return self._insert(EntityType.ERROR, row)

    def insert_rule(self, row) -> int:
        return self._insert(EntityType.RULE, row)

    def update_knowledge(self, knowledge_id: int, **fields: Any) -> None:
        self._update(EntityType.KNOWLEDGE, knowledge_id, fields)

    def update_negative(self, negative_id: int, **fields: Any) -> None:
        self._update(EntityType.NEGATIVE, negative_id, fields)

    def update_error(self, error_id: int, **fields: Any) -> None:
        self._update(EntityType.ERROR, error_id, fields)

    def update_rule(self, rule_id: int, **fields: Any) -> None:
        self._update(EntityType.RULE, rule_id, fields)

    # ---- a change is a new entry (#231) ------------------------------------------

    def revise(self, etype: EntityType, old_id: int, new_row: Any, *,
               actor: str = "nobody") -> int:
        """Insert ``new_row`` as a new entry that supersedes ``old_id``, whose
        text is left as it was. The pin, the counters and the relations follow
        the new entry, bar ``supersedes`` edges: one is written, new to old,
        for a kind with no events (#330). Raises ValueError unless ``old_id``
        is the current (active) entry. Atomic."""
        kind = etype.value
        with self.transaction():
            old = self.find_entry(kind, old_id, lock=True)
            if old is None or old.status != "active":
                raise ValueError(f"{kind} #{old_id} is not the current entry")
            now = self._now()
            e = to_entry(etype, replace(new_row, id=0))
            e.status, e.superseded_by = "active", None
            e.created_at = e.updated_at = now
            for count in FACET_COUNTERS:  # a new wording has not been judged yet
                e.facets.pop(count, None)
            e.pinned, e.hit_count = old.pinned, old.hit_count
            e.last_hit_at, e.reinforcement_count = old.last_hit_at, old.reinforcement_count
            new_id = self.insert_entry(e)
            for r in self._q(_sql.RELATIONS_OF_SQL, (kind, old_id, kind, old_id)):
                ends = [(r["source_type"], r["source_id"]), (r["target_type"], r["target_id"])]
                if ends[0] == ends[1] or r["relation"] == "supersedes":
                    continue
                (st, si), (tt, ti) = [(k, new_id if (k, i) == (kind, old_id) else i)
                                      for k, i in ends]
                self.insert_relation(RelationRow(
                    id=0, source_type=EntityType(st), source_id=si, target_type=EntityType(tt),
                    target_id=ti, relation=r["relation"], note=r.get("note")))
            moved: dict[str, Any] = {"status": "superseded", "superseded_by": new_id,
                                     "pinned": False}
            if policy_for(kind).governed:
                moved["valid_until"] = now
                self.insert_rule_event(old_id, "superseded", actor or "nobody",
                                       note=f"superseded_by:{new_id}")
            else:  # the edge is the only record of when (#330)
                self.insert_relation(RelationRow(
                    id=0, source_type=etype, source_id=new_id, target_type=etype,
                    target_id=old_id, relation="supersedes"))
            self.update_entry(kind, old_id, touch=False, **moved)
            return new_id

    # ---- lifecycle: each move is guarded by the state it leaves (#221) ---------

    def _supersede(self, etype: EntityType, old_id: int, new_id: int, **more) -> bool:
        return self._edit(etype, old_id, lambda r: replace(
            r, status="superseded", superseded_by=new_id, **more)
            if (r.status or "active") == "active" else None) is not None

    def _unsupersede(self, etype: EntityType, entry_id: int, **more) -> bool:
        return self._edit(etype, entry_id, lambda r: replace(
            r, status="active", superseded_by=None, **more)
            if r.status == "superseded" else None) is not None

    def supersede_knowledge(self, old_id: int, new_id: int) -> bool:
        return self._supersede(EntityType.KNOWLEDGE, old_id, new_id)

    def unsupersede_knowledge(self, knowledge_id: int) -> bool:
        with self.transaction():
            old = self.find_entry(EntityType.KNOWLEDGE.value, knowledge_id, lock=True)
            if not self._unsupersede(EntityType.KNOWLEDGE, knowledge_id):
                return False
            if old.superseded_by:
                self.delete_relation(EntityType.KNOWLEDGE, old.superseded_by,
                                     EntityType.KNOWLEDGE, knowledge_id, "supersedes")
        return True

    def supersede_rule(self, old_id: int, new_id: int, actor: str) -> bool:
        with self.transaction():
            if not self._supersede(EntityType.RULE, old_id, new_id, valid_until=self._now()):
                return False
            self.insert_rule_event(old_id, "superseded", actor or "nobody",
                                   note=f"superseded_by:{new_id}")
        return True

    def unsupersede_rule(self, rule_id: int, actor: str) -> bool:
        with self.transaction():
            if not self._unsupersede(EntityType.RULE, rule_id, valid_until=None):
                return False
            self.insert_rule_event(rule_id, "unsuperseded", actor or "nobody",
                                   note="supersede cleared")
        return True

    def soft_delete_rule(self, rule_id: int) -> None:
        self._edit(EntityType.RULE, rule_id,
                   lambda r: replace(r, archived=True, archived_at=self._now()))

    def restore_rule(self, rule_id: int) -> None:
        self._edit(EntityType.RULE, rule_id,
                   lambda r: replace(r, archived=False, archived_at=None))

    def set_rule_metadata(
        self, rule_id: int, *,
        importance: Optional[int] = None,
        scope: Optional[str] = None,
        kind: Optional[str] = None,
        category: Optional[str] = None,
        valid_until: Optional[datetime] = None,
        actor: str = "nobody",
    ) -> Optional[RuleRow]:
        """Set the hierarchy axes (#64) and/or a forward-dated ``valid_until``.
        The vocabulary is checked before any write; the change and its
        'metadata' event commit together. Returns the row, or None if absent."""
        updates = validated_metadata_updates(importance, scope, kind, category)
        if valid_until is not None:
            updates["valid_until"] = valid_until
        who = actor or "nobody"
        with self.transaction():
            if not updates:
                return self.find_by_id(EntityType.RULE, rule_id)
            e = self._edit(EntityType.RULE, rule_id,
                           lambda r: replace(r, updated_by=who, **updates))
            if e is None:
                return None
            note = ", ".join(
                f"{k}={v.isoformat() if isinstance(v, datetime) else v}"
                for k, v in updates.items())
            self.insert_rule_event(rule_id, "metadata", who, note=note)
            return from_entry(e)

    def record_outcome(
        self, entry_id: int, actor: str, passed: bool, *, count: bool = True,
        kind: str = "rule",
    ) -> None:
        """One outcome report on an entry of any kind (#21, #232): a ledger row
        always; the entry's correct/incorrect count only when ``count`` (a
        self-report is logged but does not move the signal); for a rule, an
        event too. Atomic. The entry's text and ``updated_at`` are untouched."""
        who = actor or "nobody"
        field = "correct_count" if passed else "incorrect_count"
        with self.transaction():
            e = self.find_entry(kind, entry_id, lock=True)
            if e is None:
                return
            self._insert_outcome(kind, entry_id, who, passed)
            if count:
                facets = dict(e.facets)
                facets[field] = int(facets.get(field) or 0) + 1
                self.update_entry(kind, entry_id, touch=False, facets=facets)
            if policy_for(kind).governed:
                note = ("passed" if passed else "failed") + (
                    "" if count else " (self-report, uncounted)")
                self.insert_rule_event(entry_id, "outcome", who, note=note)

    def list_rule_outcomes(self, rule_id: int) -> list:
        return self.list_outcomes("rule", rule_id)

    def set_pinned(self, entity_type: EntityType, entity_id: int, value: bool) -> None:
        self._edit(entity_type, entity_id, lambda r: replace(r, pinned=bool(value)), touch=False)

    # ---- typed reads -------------------------------------------------------------

    def find_by_id(self, entity_type: EntityType, entity_id: int, *,
                   caller: Optional[str] = None) -> Optional[Any]:
        e = self.find_entry(entity_type.value, entity_id)
        return None if e is None else from_entry(e)

    def entry_exists(self, entity_type: EntityType, entity_id: int, *,
                     caller: Optional[str] = None) -> bool:
        return self.find_entry(entity_type.value, entity_id) is not None

    def iter_entries(self, entity_type: EntityType, *,
                     caller: Optional[str] = None) -> Iterator[Any]:
        for e in self.iter_entries_unified(entity_type.value):
            yield from_entry(e)

    def page_entries(self, entity_type: EntityType, *, after_id: int = 0, limit: int = 100,
                     caller: Optional[str] = None) -> list[Any]:
        return [from_entry(e) for e in
                self.page_entries_unified(entity_type.value, after_id=after_id, limit=limit)]

    def list_pinned(self, entity_type: EntityType, *, caller: Optional[str] = None) -> list[Any]:
        return [from_entry(e) for e in
                self.iter_entries_unified(entity_type.value, pinned=True)]

    def count_by_type(
        self, entity_type: EntityType, *,
        project: Optional[str] = None, pinned: Optional[bool] = None,
        caller: Optional[str] = None,
    ) -> int:
        if project is not None and entity_type is EntityType.RULE:
            raise ValueError("rules has no project column; do not pass project=")
        return self.count_entries(entity_type.value, project=project, pinned=pinned)

    # ---- quarantine: a recalled entry leaves entries (#275) --------------------------

    def _q(self, sql: str, params: tuple = ()) -> list[dict]:
        with self.transaction():  # binds a connection where the adapter pools them
            return self._select(sql.format(p=self._mark), params)

    def _qx(self, sql: str, params: tuple) -> None:
        with self.transaction():
            self._exec(sql.format(p=self._mark), params)

    def predecessors(self, kind: str, entry_id: int) -> list[int]:
        """Ids of the entries this one superseded directly."""
        return [r["id"] for r in self._q(_sql.PREDECESSORS_SQL, (kind, entry_id))]

    def quarantine_entry(self, kind: str, entry_id: int, *, by: str,
                         reason: str = "") -> Optional[Entry]:
        """Move one entry, with its relations and the pointers to it, out of
        ``entries``. Returns the entry, or None if there is none. Atomic."""
        with self.transaction():
            e = self.find_entry(kind, entry_id, lock=True)
            if e is None:
                return None
            doc = {
                "entry": entry_to_doc(e),
                "relations": self._q(_sql.RELATIONS_OF_SQL, (kind, entry_id, kind, entry_id)),
                "superseded": self.predecessors(kind, entry_id),
            }
            self._qx(_sql.QUARANTINE_PUT, (kind, entry_id, json.dumps(doc, default=str),
                                           self._now(), by or "nobody", reason or None))
            self.delete_entry(kind, entry_id)
            return e

    @staticmethod
    def _quarantine_row(r: dict) -> QuarantineRow:
        doc = r["doc"]
        if isinstance(doc, str):
            doc = json.loads(doc)
        doc = doc or {}

        def when(v):
            return datetime.fromisoformat(v) if isinstance(v, str) else v

        return QuarantineRow(
            kind=r["kind"], id=r["id"],
            entry=entry_from_doc(doc["entry"]) if doc.get("entry") else None,
            relations=list(doc.get("relations") or []),
            superseded=list(doc.get("superseded") or []),
            recalled_at=when(r["recalled_at"]), recalled_by=r["recalled_by"], reason=r["reason"],
            issue_ref=r["issue_ref"], filed_at=when(r["filed_at"]), erased_at=when(r["erased_at"]))

    def find_quarantined(self, kind: str, entry_id: int) -> Optional[QuarantineRow]:
        rows = self._q(_sql.QUARANTINE_ONE, (kind, entry_id))
        return self._quarantine_row(rows[0]) if rows else None

    def list_quarantine(self, *, unfiled_only: bool = False,
                        limit: Optional[int] = None) -> list[QuarantineRow]:
        rows = [self._quarantine_row(r) for r in self._q(_sql.QUARANTINE_ALL)]
        if unfiled_only:
            rows = [r for r in rows if r.issue_ref is None]
        return rows if limit is None else rows[:limit]

    def mark_quarantine_filed(self, kind: str, entry_id: int, issue_ref: str, *,
                              erase: bool = True) -> Optional[QuarantineRow]:
        """Stamp the issue filed for a quarantined entry; with ``erase`` its
        text is dropped and only the audit fields stay. None if not quarantined."""
        with self.transaction():
            if self.find_quarantined(kind, entry_id) is None:
                return None
            now = self._now()
            self._qx(_sql.QUARANTINE_FILED, (issue_ref, now, kind, entry_id))
            if erase:
                self._qx(_sql.QUARANTINE_ERASE, (now, kind, entry_id))
            return self.find_quarantined(kind, entry_id)

    def restore_quarantined(self, kind: str, entry_id: int) -> Optional[Entry]:
        """Put a quarantined entry back under its id, with the relations and
        pointers whose other end still exists. None if not quarantined; raises
        ValueError if it was erased."""
        with self.transaction():
            q = self.find_quarantined(kind, entry_id)
            if q is None:
                return None
            if q.entry is None:
                raise ValueError(f"{kind} #{entry_id} was erased and cannot be restored")
            e = q.entry
            if e.superseded_by is not None and e.superseded_by != e.id \
                    and self.find_entry(kind, e.superseded_by) is None:
                e = replace(e, superseded_by=None)
            self.insert_entry(e, keep_id=True)
            for r in q.relations:
                ends = ((r["source_type"], r["source_id"]), (r["target_type"], r["target_id"]))
                if all(self.find_entry(k, i) is not None for k, i in ends):
                    self.insert_relation(RelationRow(
                        id=0, source_type=EntityType(r["source_type"]), source_id=r["source_id"],
                        target_type=EntityType(r["target_type"]), target_id=r["target_id"],
                        relation=r["relation"], note=r.get("note")))
            for pid in q.superseded:
                old = self.find_entry(kind, pid)
                if old is not None and old.status == "superseded" and old.superseded_by is None:
                    self.update_entry(kind, pid, touch=False, superseded_by=entry_id)
            self._qx(_sql.QUARANTINE_DROP, (kind, entry_id))
            return e
