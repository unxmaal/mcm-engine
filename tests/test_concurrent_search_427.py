"""#427: searches at the same moment each get their own rows, and a read that failed is never shown as no hits."""
from __future__ import annotations

import re
import sqlite3
import threading

import pytest

from mcm_engine.adapters.sqlite.search import SqliteSearch
from mcm_engine.db import KnowledgeDB
from mcm_engine.plugin import SearchScope
from mcm_engine.replay_queries import open_context
from mcm_engine.tools import search as search_mod

from .test_entries_only_193 import BACKENDS, _new_store
from .test_ruminate_404 import err, know, link, rule

THREADS, ROUNDS = 6, 25
REF = re.compile(r"\[(?:KNOWLEDGE/\w+|NEGATIVE|ERROR|RULE) #\d+\]")


@pytest.fixture(params=BACKENDS)
def ctx(request, tmp_path):
    c = open_context(_new_store(request.param, tmp_path))
    c.backend = request.param
    return c


@pytest.fixture
def lite(tmp_path):
    return open_context(_new_store("sqlite", tmp_path))


def find(ctx, query="quaxolotl", scopes=()) -> str:
    return search_mod._search_all_scopes(ctx.search, ctx.storage, ctx.counters, query, 10, list(scopes),
                                         min_rank=0.0, project="")


def together(n, rounds, call) -> tuple:
    """Run call(i) on n threads released at once, rounds times; every result and every exception."""
    got, raised = [], []
    for _ in range(rounds):
        gate = threading.Barrier(n)

        def one(i):
            gate.wait()
            try:
                got.append(call(i))
            except Exception as e:  # noqa: BLE001
                raised.append(repr(e))

        threads = [threading.Thread(target=one, args=(i,)) for i in range(n)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
    return got, raised


def seed(s, n=12) -> None:
    for i in range(n):
        err(s, f"quaxolotl handshake reset number {i}")
        rule(s, f"quaxolotl pool {i}", "reuse sockets in the quaxolotl pool")
        know(s, f"quaxolotl sizing {i}", "use eight quaxolotl sockets")


def test_searches_at_once_each_return_what_one_search_returns(ctx):
    seed(ctx.storage)
    want = sorted(REF.findall(find(ctx)))
    assert len(want) >= 20
    got, raised = together(THREADS, ROUNDS, lambda i: sorted(REF.findall(find(ctx))))
    assert raised == []
    assert len(got) == THREADS * ROUNDS
    assert [g for g in got if g != want] == []


def test_two_threads_reading_one_connection_each_get_their_own_rows(tmp_path):
    db = KnowledgeDB(tmp_path / "x.sqlite")
    db.executescript("CREATE TABLE t (id INTEGER PRIMARY KEY, who TEXT)")
    for who in range(THREADS):
        for _ in range(40):
            db.execute_write("INSERT INTO t (who) VALUES (?)", (str(who),))
    db.commit()

    def mine(i):
        return {r["who"] for r in db.execute("SELECT who FROM t WHERE who = ?", (str(i),)).fetchall()} == {str(i)}

    got, raised = together(THREADS, ROUNDS * 4, mine)
    assert raised == []
    assert got.count(False) == 0 and len(got) == THREADS * ROUNDS * 4


def test_a_cursor_from_the_store_still_reads_like_one(tmp_path):
    db = KnowledgeDB(tmp_path / "x.sqlite")
    db.executescript("CREATE TABLE t (id INTEGER PRIMARY KEY, who TEXT)")
    cur = db.execute_write("INSERT INTO t (who) VALUES (?)", ("a",))
    assert cur.lastrowid == 1 and cur.rowcount == 1
    db.execute_write("INSERT INTO t (who) VALUES (?)", ("b",))
    db.commit()
    cur = db.execute("SELECT id, who FROM t ORDER BY id")
    assert [d[0] for d in cur.description] == ["id", "who"]
    first = cur.fetchone()
    assert (first["id"], first["who"], first[1]) == (1, "a", "a")
    assert [r["who"] for r in cur] == ["b"]
    assert cur.fetchone() is None and cur.fetchall() == []
    assert [r["who"] for r in db.execute("SELECT who FROM t ORDER BY id").fetchmany(1)] == ["a"]
    assert db.execute("SELECT who FROM t WHERE id = 99").fetchone() is None


def _failing(db, monkeypatch, message, *, when="MATCH"):
    real = db.execute

    def execute(sql, params=()):
        if when in sql:
            raise sqlite3.OperationalError(message)
        return real(sql, params)

    monkeypatch.setattr(db, "execute", execute)


def test_a_locked_store_is_an_error_and_not_a_search_with_no_hits(lite, monkeypatch):
    seed(lite.storage, 2)
    _failing(lite.search._db, monkeypatch, "database is locked")
    with pytest.raises(sqlite3.OperationalError, match="locked"):
        lite.search.search_entries("quaxolotl")


def test_a_query_the_index_cannot_parse_still_falls_back_to_plain_matching(lite, monkeypatch):
    seed(lite.storage, 2)
    _failing(lite.search._db, monkeypatch, 'fts5: syntax error near "."')
    assert lite.search.search_entries("quaxolotl")


@pytest.fixture
def scoped(tmp_path):
    db = KnowledgeDB(tmp_path / "p.sqlite")
    db.executescript(
        "CREATE TABLE mock_data (id INTEGER PRIMARY KEY, title TEXT, body TEXT);"
        "CREATE VIRTUAL TABLE mock_fts USING fts5(title, body, content='mock_data', content_rowid='id');"
        "CREATE TRIGGER mock_ai AFTER INSERT ON mock_data BEGIN "
        "INSERT INTO mock_fts(rowid, title, body) VALUES (new.id, new.title, new.body); END;")
    db.execute_write("INSERT INTO mock_data (title, body) VALUES (?, ?)", ("quaxolotl notes", "pool sizing"))
    db.commit()
    scope = SearchScope(name="mock", label="MOCK", fts_table="mock_fts", base_table="mock_data",
                        fts_columns=["title", "body"], display_columns=["title", "body"],
                        like_columns=["title", "body"])
    return db, scope


def test_a_plugin_table_that_is_locked_is_an_error_too(scoped, monkeypatch):
    db, scope = scoped
    assert SqliteSearch(db=db).search_plugin(scope, "quaxolotl", 5)
    _failing(db, monkeypatch, "database is locked")
    with pytest.raises(sqlite3.OperationalError, match="locked"):
        SqliteSearch(db=db).search_plugin(scope, "quaxolotl", 5)


def test_a_plugin_search_that_failed_is_said_and_not_left_out(lite, scoped, monkeypatch):
    _, scope = scoped
    seed(lite.storage, 1)

    def broken(scope, query, limit, **kw):
        raise RuntimeError("the plugin table is gone")

    monkeypatch.setattr(lite.search, "search_plugin", broken)
    out = find(lite, scopes=[scope])
    assert "[MOCK] search failed: RuntimeError: the plugin table is gone" in out
    assert REF.findall(out)
    assert "search failed" in find(lite, query="nothingmatchesthis", scopes=[scope])


def test_a_scope_with_no_label_that_failed_is_still_said(lite):
    seed(lite.storage, 1)
    assert "[plugin] search failed: AttributeError" in find(lite, scopes=[object()])


def test_a_plugin_search_that_worked_says_nothing_of_failure(lite, scoped):
    _, scope = scoped
    seed(lite.storage, 1)
    assert "search failed" not in find(lite, scopes=[])


def test_links_that_could_not_be_read_are_said_and_the_hits_stay(lite, monkeypatch):
    s = lite.storage
    old = err(s, "quaxolotl handshake reset")
    fix = rule(s, "zubblefish pool", "reuse sockets in the zubblefish pool")
    link(s, fix, old, "fixes")
    assert "zubblefish" in find(lite) and "links not read" not in find(lite)

    def broken(*a, **kw):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(s, "list_outgoing_relations", broken)
    out = find(lite)
    assert f"ERROR #{old[1]}" in out and "zubblefish" not in out
    assert f"[links not read: ERROR #{old[1]}] OperationalError: database is locked" in out
