"""Recall: move an entry, and optionally everything it superseded, to the
quarantine table (#275). Shared by ``recall_entry`` and ``kb_recall``."""
from __future__ import annotations

from typing import Callable, Optional

from .policies import policy_for


def chain_of(storage, kind: str, entry_id: int) -> list[int]:
    """Every entry ``entry_id`` superseded, directly or not, oldest first."""
    seen: list[int] = []
    frontier = [entry_id]
    while frontier:
        nxt = []
        for i in frontier:
            for p in storage.predecessors(kind, i):
                if p not in seen and p != entry_id:
                    seen.append(p)
                    nxt.append(p)
        frontier = nxt
    return list(reversed(seen))


def recall(
    storage, kind: str, entry_id: int, *, by: str, reason: str = "", chain: bool = False,
    audit: Optional[Callable[[int], None]] = None,
) -> tuple[str, list[int], list[int]]:
    """Returns (state, ids moved, ids of the chain). ``state`` is ``moved``,
    ``already`` (in quarantine) or ``not_found``. One transaction: a failure
    leaves every entry where it was. ``audit`` is called once per id moved."""
    who = by or "governance"
    with storage.transaction():
        if storage.find_entry(kind, entry_id, lock=True) is None:
            state = "already" if storage.find_quarantined(kind, entry_id) else "not_found"
            return state, [], []
        older = chain_of(storage, kind, entry_id)
        moved = (older if chain else []) + [entry_id]
        for i in moved:
            if audit is not None:
                audit(i)
            storage.quarantine_entry(kind, i, by=who, reason=reason)
            if policy_for(kind).governed:
                storage.insert_rule_event(i, "recalled", who, note=reason or None)
        return "moved", moved, older
