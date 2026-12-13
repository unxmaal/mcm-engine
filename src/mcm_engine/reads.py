"""Row reads from ``entries``, handed back in the legacy Row shape the tools
still take. Storage's own methods of the same names read the legacy tables
(the mirror and the verify need that) until those tables are dropped (#193).
"""
from __future__ import annotations

from typing import Any, Iterator, Optional

from .backends import EntityType
from .entries import from_entry


def find_by_id(storage, etype: EntityType, entry_id: int) -> Optional[Any]:
    e = storage.find_entry(etype.value, entry_id)
    return None if e is None else from_entry(e)


def entry_exists(storage, etype: EntityType, entry_id: int) -> bool:
    return storage.find_entry(etype.value, entry_id) is not None


def iter_rows(storage, etype: EntityType) -> Iterator[Any]:
    for e in storage.iter_entries_unified(etype.value):
        yield from_entry(e)


def page_rows(storage, etype: EntityType, *, after_id: int = 0, limit: int = 100) -> list[Any]:
    return [from_entry(e) for e in
            storage.page_entries_unified(etype.value, after_id=after_id, limit=limit)]


def list_pinned(storage, etype: EntityType) -> list[Any]:
    return [from_entry(e) for e in storage.iter_entries_unified(etype.value, pinned=True)]


def count_by_type(
    storage, etype: EntityType, *,
    project: Optional[str] = None, pinned: Optional[bool] = None,
) -> int:
    return storage.count_entries(etype.value, project=project, pinned=pinned)
