"""What a Postgres test may ask a shared server: about a database by its name, never for the whole list (#465)."""
from __future__ import annotations

from contextlib import contextmanager


def database_of(dsn: str) -> str:
    from psycopg.conninfo import conninfo_to_dict

    return conninfo_to_dict(dsn)["dbname"]


def database_exists(dsn: str, name: str) -> bool:
    import psycopg

    with psycopg.connect(dsn, autocommit=True) as c:
        return c.execute("select 1 from pg_database where datname = %s", (name,)).fetchone() is not None


def recorded_copies(monkeypatch) -> list[str]:
    """The names of the scratch databases the code under test makes from here on."""
    from mcm_engine.eval import paired

    made: list[str] = []
    real = paired.scratch_database

    @contextmanager
    def recording(*args, **kwargs):
        with real(*args, **kwargs) as (name, dsn):
            made.append(name)
            yield name, dsn

    monkeypatch.setattr(paired, "scratch_database", recording)
    return made
