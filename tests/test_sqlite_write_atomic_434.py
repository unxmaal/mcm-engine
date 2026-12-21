"""#434: a write in the SQLite adapter is one unit; another thread's refused write cannot throw half of it away."""
from __future__ import annotations

import ast
import sqlite3
import threading
from pathlib import Path

import pytest

import mcm_engine
from mcm_engine.adapters.sqlite.storage import SqliteStorage
from mcm_engine.backends import Entry, KnowledgeRow

ADAPTER = Path(mcm_engine.__file__).parent / "adapters" / "sqlite"
WRITES = {"execute_write", "executescript", "commit"}


def _opens_transaction(item: ast.withitem) -> bool:
    call = item.context_expr
    return isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute) and call.func.attr == "transaction"


def unguarded(source: str) -> list[tuple[str, int, str]]:
    """Every write or commit that is not inside a transaction() block or a function marked @_atomic."""
    found: list[tuple[str, int, str]] = []

    def walk(node: ast.AST, fn: str, guarded: bool) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            fn = node.name
            guarded = any(getattr(d, "id", getattr(d, "attr", "")) == "_atomic" for d in node.decorator_list)
        elif isinstance(node, ast.With) and any(_opens_transaction(i) for i in node.items):
            guarded = True
        elif (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
              and node.func.attr in WRITES and not guarded):
            found.append((fn, node.lineno, node.func.attr))
        for child in ast.iter_child_nodes(node):
            walk(child, fn, guarded)

    walk(ast.parse(source), "<module>", False)
    return found


def test_the_scan_sees_a_bare_write_and_passes_a_guarded_one():
    bare = ("class S:\n"
            "    def two(self):\n"
            "        self._db.execute_write('a')\n"
            "        self._db.execute_write(\n"
            "            'b')\n"
            "        self._db.commit()\n"
            "    def script(self):\n"
            "        self._db.executescript('c')\n")
    assert unguarded(bare) == [("two", 3, "execute_write"), ("two", 4, "execute_write"), ("two", 6, "commit"),
                               ("script", 8, "executescript")]
    guarded = ("class S:\n"
               "    @_atomic\n"
               "    def marked(self):\n"
               "        self._db.execute_write('a')\n"
               "        self._db.commit()\n"
               "    def block(self):\n"
               "        x = self._db.execute('select 1')\n"
               "        with self._db.transaction():\n"
               "            self._db.execute_write('a')\n"
               "            for y in x:\n"
               "                self._db.execute_write('b')\n"
               "    def other(self):\n"
               "        with self.transaction():\n"
               "            self._db.execute_write('a')\n"
               "    def reads(self):\n"
               "        return self._db.execute('select 1').fetchall()\n")
    assert unguarded(guarded) == []
    after = "def f(self):\n    with self._db.transaction():\n        pass\n    self._db.execute_write('late')\n"
    assert unguarded(after) == [("f", 4, "execute_write")]
    nested = "@_atomic\ndef outer(self):\n    def inner():\n        self._db.execute_write('x')\n"
    assert unguarded(nested) == [("inner", 4, "execute_write")]


def test_no_write_in_the_sqlite_adapter_is_outside_a_transaction():
    files = sorted(ADAPTER.glob("*.py"))
    assert {"storage.py", "search.py", "legacy.py"} <= {p.name for p in files}
    assert sum("execute_write" in p.read_text(encoding="utf-8") for p in files) >= 3, "the scan read no write at all"
    bare = [f"{p.name}:{line} {fn} {call}" for p in files for fn, line, call in unguarded(p.read_text(encoding="utf-8"))]
    assert bare == [], "wrap each in self.transaction() or mark the method @_atomic (#434):\n" + "\n".join(bare)


def _with_a_refused_write_after(store, statement: str, write):
    """Run write(); after its first statement starting with `statement`, another thread makes a refused write."""
    db, here = store._db, threading.current_thread()
    real = db.execute_write
    between, done, refused, fired = threading.Event(), threading.Event(), [], []

    def other() -> None:
        assert between.wait(30)
        try:
            store.insert_entry(Entry(kind="knowledge", id=1, title="taken"), keep_id=True)
        except sqlite3.IntegrityError as e:
            refused.append(e)
        finally:
            done.set()

    def execute_write(sql, params=()):
        got = real(sql, params)
        if threading.current_thread() is here and sql.startswith(statement) and not fired:
            fired.append(sql)
            between.set()
            done.wait(1.0)  # once writes are whole the other thread waits for this one, and this runs out
        return got

    thread = threading.Thread(target=other)
    thread.start()
    db.execute_write = execute_write
    try:
        result = write()
    finally:
        db.execute_write = real
        between.set()
        thread.join(30)
    assert fired, f"no statement began with {statement!r}, so nothing was interleaved"
    assert len(refused) == 1 and not thread.is_alive(), "the other thread's write was not refused"
    return result


@pytest.fixture
def store(tmp_path):
    s = SqliteStorage(db_path=tmp_path / "t.db")
    s.ensure_schema()
    assert s.insert_knowledge(KnowledgeRow(id=0, topic="first", summary="here before")) == 1
    yield s
    s._db.close()


def _reopened(store, tmp_path):
    again = SqliteStorage(db_path=tmp_path / "t.db")
    again.ensure_schema()
    return again


def test_a_refused_write_on_another_thread_does_not_lose_an_insert_that_returned_its_id(store, tmp_path):
    new = _with_a_refused_write_after(
        store, "INSERT INTO entries",
        lambda: store.insert_knowledge(KnowledgeRow(id=0, topic="second", summary="written between")))
    assert new == 2
    again = _reopened(store, tmp_path)
    try:
        assert again.find_entry("knowledge", new) is not None, "insert_entry returned an id for a row that is not stored"
    finally:
        again._db.close()


def test_a_refused_write_on_another_thread_does_not_lose_a_one_statement_update(store, tmp_path):
    _with_a_refused_write_after(store, "UPDATE entries",
                                lambda: store.update_entry("knowledge", 1, title="renamed"))
    again = _reopened(store, tmp_path)
    try:
        assert again.find_entry("knowledge", 1).title == "renamed"
    finally:
        again._db.close()
