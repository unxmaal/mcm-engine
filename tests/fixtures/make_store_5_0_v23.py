"""Build the schema-23 fixture stores (#272): the 4.1 fixtures after one start
of the code at aef6b21, the last commit whose schema is 23.

    uv run --extra postgres python tests/fixtures/make_store_5_0_v23.py OUT.sqlite [POSTGRES_DSN]

With a DSN, that (empty) database is loaded from store_4_1.pg.sql and started;
dump it with ``pg_dump --inserts --no-owner --no-privileges`` and drop the
``\\restrict`` lines.
"""
from __future__ import annotations

import shutil
import sqlite3
import sys
from pathlib import Path

from mcm_engine.replay_queries import open_context
from mcm_engine.schema import CORE_VERSION

HERE = Path(__file__).parent


def main(argv: list[str]) -> None:
    assert CORE_VERSION == 23, "run this with the code at aef6b21"
    shutil.copy(HERE / "store_4_1.sqlite", argv[1])
    open_context(argv[1])
    with sqlite3.connect(argv[1]) as conn:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    if len(argv) > 2:
        import psycopg
        with psycopg.connect(argv[2], autocommit=True) as conn:
            conn.execute((HERE / "store_4_1.pg.sql").read_text())
        open_context(argv[2])


if __name__ == "__main__":
    main(sys.argv)
