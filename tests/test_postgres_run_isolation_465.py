"""#465: two runs of the suite on one Postgres server share nothing: each has its own database, and no test
judges by what the whole server holds."""
from __future__ import annotations

import os
import re
import subprocess
import sys
import time
from pathlib import Path

import pytest

from . import conftest

TESTS = Path(__file__).resolve().parent
NEEDS = pytest.mark.skipif(not os.environ.get("MCM_TEST_POSTGRES_DSN"), reason="needs Postgres")
# The whole server's list, with no WHERE to say whose: another run's database comes and goes in it.
WHOLE_LIST = re.compile(r"from\s+pg_database\b(?!.*\bwhere\b)", re.I)


def test_no_test_reads_the_whole_servers_database_list():
    found = [f"{path.name}:{n}" for path in sorted(TESTS.glob("*.py")) if path.name != Path(__file__).name
             for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1) if WHOLE_LIST.search(line)]
    assert found == [], "ask for the database by name (pg_support.database_exists), not for the server's list"
    assert WHOLE_LIST.search('c.execute("select datname from pg_database")'), "control: the scan sees the old line"
    assert not WHOLE_LIST.search("select 1 from pg_database where datname = %s")


@NEEDS
def test_this_run_has_a_database_of_its_own_on_the_server_it_was_given():
    from .pg_support import database_exists, database_of

    given, own = conftest.GIVEN_POSTGRES_DSN, os.environ["MCM_TEST_POSTGRES_DSN"]
    assert given and own != given
    name = database_of(own)
    assert name.startswith("mcm_run_") and name != database_of(given)
    assert own.split(":")[0] == given.split(":")[0], "a URL stays a URL: Postgres is told from SQLite by how it begins"
    assert database_exists(given, name)


@NEEDS
def test_a_run_drops_its_database_when_it_ends_and_leaves_its_neighbours(tmp_path):
    from .pg_support import database_exists, database_of

    given = conftest.GIVEN_POSTGRES_DSN
    probe = tmp_path / "test_probe.py"
    probe.write_text("import os\n\ndef test_name():\n    print('RUN_DB=' + os.environ['MCM_TEST_POSTGRES_DSN'])\n",
                     encoding="utf-8")
    (tmp_path / "conftest.py").write_text((TESTS / "conftest.py").read_text(encoding="utf-8"), encoding="utf-8")
    ran = subprocess.run([sys.executable, "-m", "pytest", "-q", "-s", "-p", "no:cacheprovider", str(probe)],
                         cwd=str(tmp_path), env={**os.environ, "MCM_TEST_POSTGRES_DSN": given},
                         capture_output=True, text=True, timeout=300)
    assert ran.returncode == 0, ran.stdout + ran.stderr
    theirs = database_of(ran.stdout.split("RUN_DB=")[1].splitlines()[0])
    mine = database_of(os.environ["MCM_TEST_POSTGRES_DSN"])
    assert theirs.startswith("mcm_run_") and theirs != mine, "the other run had its own"
    assert not database_exists(given, theirs), "and dropped it when it ended"
    assert database_exists(given, mine), "without touching this run's"


def test_with_no_postgres_given_nothing_is_made(tmp_path):
    (tmp_path / "conftest.py").write_text((TESTS / "conftest.py").read_text(encoding="utf-8"), encoding="utf-8")
    (tmp_path / "test_probe.py").write_text(
        "import os\n\ndef test_none():\n    assert 'MCM_TEST_POSTGRES_DSN' not in os.environ\n", encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if k != "MCM_TEST_POSTGRES_DSN"}
    ran = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", str(tmp_path)],
                         cwd=str(tmp_path), env=env, capture_output=True, text=True, timeout=300)
    assert ran.returncode == 0, ran.stdout + ran.stderr


@pytest.fixture
def server():
    """Databases this test makes on the given server, by exact name, dropped after it whatever happened."""
    import uuid

    import psycopg

    given, made = conftest.GIVEN_POSTGRES_DSN, []

    def make(name: str) -> str:
        name = name.replace("RANDOM", uuid.uuid4().hex[:8])
        with psycopg.connect(given, autocommit=True) as c:
            c.execute(f'CREATE DATABASE "{name}"')
        made.append(name)
        return name

    yield make
    with psycopg.connect(given, autocommit=True) as c:
        for name in made:
            c.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


LONG_AGO = 1_000_000_000


@NEEDS
def test_a_run_database_whose_owner_is_gone_is_dropped_at_the_next_start(server):
    from .pg_support import database_exists

    given = conftest.GIVEN_POSTGRES_DSN
    orphan = server(f"mcm_run_{LONG_AGO}_1_RANDOM")
    # Gone after a sweep; which run's sweep dropped it is not this test's to say when two run at once.
    conftest.sweep_run_databases(given)
    assert not database_exists(given, orphan)
    assert database_exists(given, conftest._RUN_DATABASE), "this run's own, whose owner is alive, is still there"


@NEEDS
def test_a_run_database_whose_owner_is_alive_is_left_until_the_owner_dies(server):
    from .pg_support import database_exists

    given = conftest.GIVEN_POSTGRES_DSN
    # Swept with no grace for its age, and its pid is this process's: only the lock says it is owned.
    theirs = server(f"mcm_run_{int(time.time())}_{os.getpid()}_RANDOM")
    owner = conftest.own(given, theirs)
    try:
        assert conftest.sweep_run_databases(given, grace=0, only=theirs) == [] and database_exists(given, theirs)
    finally:
        owner.close()
    end = time.monotonic() + 60
    while database_exists(given, theirs):
        assert time.monotonic() < end, "Postgres lets go of the lock when the connection ends, and it was not swept"
        conftest.sweep_run_databases(given, grace=0, only=theirs)
        time.sleep(0.1)


@NEEDS
def test_a_database_not_named_as_a_runs_is_never_touched_whatever_it_holds(server):
    import psycopg

    from .pg_support import database_exists

    given = conftest.GIVEN_POSTGRES_DSN
    others = [server(f"other_{LONG_AGO}_1_RANDOM"), server(f"xmcm_run_{LONG_AGO}_1_RANDOM"),
              server("mcm_run_RANDOM"), server(f"mcm_runs_{LONG_AGO}_1_RANDOM")]
    just_made = server(f"mcm_run_{int(time.time())}_1_RANDOM")
    swept = conftest.sweep_run_databases(given)
    assert not set(others) & set(swept) and all(database_exists(given, n) for n in others)
    assert just_made not in swept and database_exists(given, just_made), "a run between making and locking is not swept"
    with psycopg.connect(conftest.GIVEN_POSTGRES_DSN, autocommit=True) as c:
        assert c.execute("select 1").fetchone() == (1,), "the database the run was given is still there"
