"""#465: two runs of the suite on one Postgres server share nothing: each has its own database, and no test
judges by what the whole server holds."""
from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from . import conftest

TESTS = Path(__file__).resolve().parent
NEEDS = pytest.mark.skipif(not os.environ.get("MCM_TEST_POSTGRES_DSN"), reason="needs Postgres")
# The whole server's list, with no WHERE to say whose: another run's database comes and goes in it.
WHOLE_LIST = re.compile(r"from\s+pg_database(?!\s+where)", re.I)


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
