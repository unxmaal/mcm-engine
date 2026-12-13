"""Row reads that follow MCM_ENTRY_MODEL (issue #192): under ``unified`` a row
is read from ``entries`` and handed back in its legacy Row shape; under
``legacy`` it comes from the kind's own table. Storage's own methods of the
same names always read the legacy tables (the mirror and the verify need that).
"""
from __future__ import annotations

from typing import Any, Iterator, Optional

from .backends import EntityType
from .entries import from_entry
from .policies import use_unified

# Lookups by a field other than id still read the legacy tables under either
# model; they move to entries when the legacy tables go (#193).
LEGACY_ONLY_READS: tuple[str, ...] = (
    "find_knowledge_by_topic_kind", "find_similar_knowledge",
    "find_rule_by_title", "find_rule_by_content_hash", "find_rule_by_file_path",
    "list_rules", "list_rules_with_file_paths", "list_archived_rules",
    "count_recent_knowledge", "count_stale_knowledge",
)


def find_by_id(storage, etype: EntityType, entry_id: int) -> Optional[Any]:
    if not use_unified():
        return storage.find_by_id(etype, entry_id)
    e = storage.find_entry(etype.value, entry_id)
    return None if e is None else from_entry(e)


def entry_exists(storage, etype: EntityType, entry_id: int) -> bool:
    if not use_unified():
        return storage.entry_exists(etype, entry_id)
    return storage.find_entry(etype.value, entry_id) is not None


def iter_rows(storage, etype: EntityType) -> Iterator[Any]:
    if not use_unified():
        yield from storage.iter_entries(etype)
        return
    for e in storage.iter_entries_unified(etype.value):
        yield from_entry(e)


def page_rows(storage, etype: EntityType, *, after_id: int = 0, limit: int = 100) -> list[Any]:
    if not use_unified():
        return storage.page_entries(etype, after_id=after_id, limit=limit)
    return [from_entry(e) for e in
            storage.page_entries_unified(etype.value, after_id=after_id, limit=limit)]


def list_pinned(storage, etype: EntityType) -> list[Any]:
    if not use_unified():
        return storage.list_pinned(etype)
    return [from_entry(e) for e in storage.iter_entries_unified(etype.value, pinned=True)]


def count_by_type(
    storage, etype: EntityType, *,
    project: Optional[str] = None, pinned: Optional[bool] = None,
) -> int:
    if not use_unified():
        return storage.count_by_type(etype, project=project, pinned=pinned)
    return storage.count_entries(etype.value, project=project, pinned=pinned)
