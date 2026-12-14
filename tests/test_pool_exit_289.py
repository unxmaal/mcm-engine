"""#289: a process that opened a Postgres pool exits without a traceback."""
from __future__ import annotations

import os
import subprocess
import sys

import pytest

DSN = os.environ.get("MCM_TEST_POSTGRES_DSN")


@pytest.mark.skipif(not DSN, reason="MCM_TEST_POSTGRES_DSN not set")
def test_a_pool_left_open_is_closed_at_exit():
    code = ("import sys\n"
            "from mcm_engine.adapters.postgres._pool import make_pool\n"
            "p = make_pool(sys.argv[1])\n"
            "with p.connection() as c: c.execute('select 1')\n"
            "print('ok')\n")
    r = subprocess.run([sys.executable, "-c", code, DSN], capture_output=True, text=True,
                       timeout=60)
    assert r.returncode == 0 and r.stdout.strip() == "ok"
    assert r.stderr == ""


def test_the_exit_hook_does_not_keep_a_pool_alive():
    import gc
    import weakref

    from mcm_engine.adapters.postgres import _pool

    class Fake:
        closed = 0

        def close(self):
            Fake.closed += 1

    p = Fake()
    hook = _pool._close_at_exit(p)
    ref = weakref.ref(p)
    hook()
    assert Fake.closed == 1
    del p
    gc.collect()
    assert ref() is None
    hook()
    assert Fake.closed == 1
