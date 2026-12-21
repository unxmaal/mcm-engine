"""#483: the admin UI started beside the server it shares a database with waits for the tables, as the server waits for the database."""
from __future__ import annotations

import pytest

from mcm_engine.authority import WrongStoreError


class Store:
    identity = "postgres:db:5432/mcm"

    def __init__(self, *failures):
        self.failures, self.calls = list(failures), 0

    def list_rules(self, **_):
        self.calls += 1
        if self.failures:
            raise self.failures.pop(0)
        return []


def _wait(store, every=0.02):
    from mcm_engine.admin.app import wait_readable

    said = []
    wait_readable(store, said.append, every=every)
    return said


@pytest.mark.gauntlet("a-wait-with-no-deadline-owner-or-end-state", site="src/mcm_engine/admin/app.py:wait_readable")
def test_tables_the_server_has_not_made_yet_are_waited_for():
    errors = pytest.importorskip("psycopg.errors")
    store = Store(errors.UndefinedTable("relation does not exist"), errors.UndefinedTable("relation does not exist"))
    said = _wait(store)
    assert store.calls == 3
    assert any("waiting" in s for s in said)


def test_a_database_that_does_not_answer_is_waited_for():
    store = Store(ConnectionRefusedError("refused"))
    _wait(store)
    assert store.calls == 2


def test_a_store_that_answers_at_once_is_not_waited_for():
    store = Store()
    assert _wait(store) == []
    assert store.calls == 1


@pytest.mark.gauntlet("a-wait-with-no-deadline-owner-or-end-state", site="src/mcm_engine/admin/app.py:wait_readable")
def test_any_other_failure_still_refuses_the_start():
    with pytest.raises(WrongStoreError, match="ValueError"):
        _wait(Store(ValueError("no")))
