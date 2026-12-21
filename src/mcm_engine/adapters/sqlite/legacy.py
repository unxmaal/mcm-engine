"""The four old SQLite tables: read them for the one-time contract step and
drop them (issue #193).

Each old name is left as a read-only view of ``entries`` in the old column
shape, so a query written against an old table still reads. The views also
stop a 4.x build that is pointed at this store: its schema statements fail on
a view, before the start-up repair that would empty ``entries`` to match its
(now empty) tables.
"""
from __future__ import annotations

from typing import Iterator

from ...db import atomic as _atomic
from ...entries import EntriesBackfillError
from ...legacy import OLD_TABLE as TABLES
from ...schema import OLD_SHAPE_VIEWS

_FTS = ("knowledge_fts", "negative_fts", "errors_fts", "rules_fts")


class OldTables:
    def __init__(self, db):
        self._db = db

    def state(self) -> str:
        """``tables`` (a 4.x store), ``views`` (already retired) or ``none`` (new)."""
        marks = ",".join("?" * len(TABLES))
        found = {r["name"]: r["type"] for r in self._db.execute(
            f"SELECT name, type FROM sqlite_master WHERE name IN ({marks})",
            tuple(TABLES.values())).fetchall()}
        types = {found.get(t) for t in TABLES.values()}
        if types == {"table"}:
            return "tables"
        if types == {"view"}:
            return "views"
        if types == {None}:
            return "none"
        raise EntriesBackfillError(
            f"the old tables are in a mixed state ({found}); restore the backup")

    def iter_raw(self, kind: str) -> Iterator[dict]:
        for r in self._db.execute(f"SELECT * FROM {TABLES[kind]} ORDER BY id").fetchall():
            yield dict(r)

    @_atomic
    def drop(self) -> None:
        for name in (*_FTS, *TABLES.values()):
            self._db.execute_write(f"DROP TABLE IF EXISTS {name}")

    @_atomic
    def settle(self) -> None:
        """Leave the views in place and clear what a refused 4.x start left."""
        for name in _FTS:
            self._db.execute_write(f"DROP TABLE IF EXISTS {name}")
        for name, select in OLD_SHAPE_VIEWS.items():
            self._db.execute_write(f"CREATE VIEW IF NOT EXISTS {name} AS {select}")
