"""Seed rows for tests in states the tools never produce directly (an old
``created_at``, a set ``last_hit_at``)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from ..adapters.sqlite.storage import SqliteStorage
from ..backends import KnowledgeRow


def _ago(days: float) -> datetime:
    return (datetime.now(timezone.utc) - timedelta(days=days)).replace(microsecond=0, tzinfo=None)


def seed_knowledge(
    db_or_storage: Any, topic: str, summary: str, *, kind: str = "finding",
    project: Optional[str] = None, pinned: bool = False,
    days_old: Optional[float] = None, last_hit_days: Optional[float] = None,
) -> int:
    """Insert one knowledge row, optionally backdated. Takes a KnowledgeDB or a storage."""
    s = db_or_storage if hasattr(db_or_storage, "insert_knowledge") else SqliteStorage(db=db_or_storage)
    kid = s.insert_knowledge(KnowledgeRow(
        id=0, topic=topic, summary=summary, kind=kind, project=project, pinned=pinned))
    fields: dict[str, Any] = {}
    if days_old is not None:
        fields["created_at"] = _ago(days_old)
    if last_hit_days is not None:
        fields["last_hit_at"] = _ago(last_hit_days)
    if fields:
        s.update_entry("knowledge", kid, touch=False, **fields)
    return kid
