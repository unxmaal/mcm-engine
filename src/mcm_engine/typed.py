"""The typed row API (``insert_rule``, ``update_knowledge``, ...) over
``entries`` (issue #193). One implementation for every storage adapter: a
change is read under a row lock, made on the typed row, projected back, and
only the columns and facets it moved are written, so what an entry holds that
its typed row has no field for is kept.
"""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime
from typing import Any, Callable, Iterator, Optional

from .backends import EntityType, Entry, RuleRow
from .entries import ENTRY_COLUMNS, from_entry, to_entry
from .hierarchy import validated_metadata_updates
from .refs import load_refs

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
    ``_insert_rule_outcome`` and ``_now``."""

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
        return self._unsupersede(EntityType.KNOWLEDGE, knowledge_id)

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
        self, rule_id: int, actor: str, passed: bool, *, count: bool = True,
    ) -> None:
        """One outcome report (#21): a ledger row and an event always; the
        correct/incorrect count only when ``count`` (a self-report is logged
        but does not move the signal). Atomic."""
        who = actor or "nobody"
        field = "correct_count" if passed else "incorrect_count"
        with self.transaction():
            self._insert_rule_outcome(rule_id, who, passed)
            if count:
                self._edit(EntityType.RULE, rule_id,
                           lambda r: replace(r, **{field: getattr(r, field) + 1}), touch=False)
            note = ("passed" if passed else "failed") + (
                "" if count else " (self-report, uncounted)")
            self.insert_rule_event(rule_id, "outcome", who, note=note)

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
