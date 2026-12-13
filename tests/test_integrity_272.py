"""#272: the database itself refuses a bad entries or relations row, the start
that adds those rules repairs or refuses without needing a restore, and
``corpus-preflight`` shows which before the upgrade."""
from __future__ import annotations

import hashlib
import json
import shutil
import sqlite3
import sys
from pathlib import Path

import pytest

from mcm_engine.backends import EntityType, ErrorRow, KnowledgeRow, RelationRow, RuleRow
from mcm_engine.replay_queries import open_context
from mcm_engine.schema import CORE_VERSION

from .test_entries_only_193 import BACKENDS, _dsn, _new_store, _pg_exec, _raw, _store_4_1

FIXTURES = Path(__file__).parent / "fixtures"
KINDS = ("knowledge", "negative", "error", "rule")


def _db_errors() -> tuple:
    try:
        import psycopg
        return (sqlite3.DatabaseError, psycopg.Error)
    except ImportError:
        return (sqlite3.DatabaseError,)


def _store_v23(backend: str, tmp_path) -> str:
    """A copy of the schema-23 fixture store, not yet opened by this code."""
    if backend == "sqlite":
        path = tmp_path / "v23.sqlite"
        shutil.copy(FIXTURES / "store_5_0_v23.sqlite", path)
        return str(path)
    _pg_exec("DROP SCHEMA public CASCADE; CREATE SCHEMA public")
    _pg_exec((FIXTURES / "store_5_0_v23.pg.sql").read_text())
    return _dsn()


_ROW_TABLES = ("entries", "relations", "entry_ids", "_mcm_versions", "rule_events", "rule_outcomes")


def _state(store: str) -> str:
    """Everything a start could change: every object and every row."""
    out = []
    if store.startswith("postgresql"):
        out += _raw(store, "SELECT table_name, column_name, data_type, is_nullable, column_default "
                           "FROM information_schema.columns WHERE table_schema = 'public' "
                           "ORDER BY 1, 2", fetch=True)
        out += _raw(store, "SELECT conrelid::regclass::text, conname, pg_get_constraintdef(oid) "
                           "FROM pg_constraint WHERE connamespace = 'public'::regnamespace "
                           "ORDER BY 1, 2", fetch=True)
        out += _raw(store, "SELECT viewname, definition FROM pg_views WHERE schemaname = 'public' "
                           "ORDER BY 1", fetch=True)
        for table in _ROW_TABLES:
            out += _raw(store, f"SELECT t::text FROM {table} t ORDER BY 1", fetch=True)
    else:
        conn = sqlite3.connect(f"file:{store}?mode=ro", uri=True)
        try:
            out += conn.execute("SELECT type, name, sql FROM sqlite_master ORDER BY 1, 2").fetchall()
            for table in _ROW_TABLES:
                out += sorted(conn.execute(f"SELECT * FROM {table}").fetchall(), key=repr)
        finally:
            conn.close()
    return hashlib.sha256(json.dumps(out, default=str).encode()).hexdigest()


def _version(store: str) -> int:
    return _raw(store, "SELECT version FROM _mcm_versions WHERE component = 'core'", fetch=True)[0][0]


@pytest.fixture(params=BACKENDS)
def ctx(request, tmp_path):
    store = _new_store(request.param, tmp_path)
    c = open_context(store)
    c.store, c.backend = store, request.param
    return c


@pytest.fixture(params=BACKENDS)
def v23(request, tmp_path):
    return _store_v23(request.param, tmp_path), request.param


@pytest.fixture(params=BACKENDS)
def old(request, tmp_path):
    return _store_4_1(request.param, tmp_path), request.param


def _rule(s, title="r") -> int:
    return s.insert_rule(RuleRow(id=0, title=title, keywords="k"))


# ---- the database refuses a bad row ------------------------------------------------

def test_an_unknown_kind_is_refused(ctx):
    with pytest.raises(_db_errors()):
        _raw(ctx.store, "INSERT INTO entries (kind, id, title) VALUES ('rules', 1, 't')")


def test_an_unknown_status_is_refused(ctx):
    rid = _rule(ctx.storage)
    with pytest.raises(_db_errors()):
        ctx.storage.update_entry("rule", rid, touch=False, status="bogus")
    assert ctx.storage.find_entry("rule", rid).status == "active"


@pytest.mark.parametrize("facets", ["[1, 2]", "not json", '"text"'])
def test_facets_that_are_not_a_json_object_are_refused(ctx, facets):
    rid = _rule(ctx.storage)
    with pytest.raises(_db_errors()):
        _raw(ctx.store, f"UPDATE entries SET facets_json = '{facets}' WHERE kind = 'rule' AND id = {rid}")


@pytest.mark.parametrize("column", ["created_at", "updated_at"])
def test_a_missing_timestamp_is_refused(ctx, column):
    rid = _rule(ctx.storage)
    with pytest.raises(_db_errors()):
        _raw(ctx.store, f"UPDATE entries SET {column} = NULL WHERE kind = 'rule' AND id = {rid}")


def test_every_kind_is_stored_with_both_timestamps(ctx):
    s = ctx.storage
    s.insert_error(ErrorRow(id=0, pattern="p"))
    s.insert_knowledge(KnowledgeRow(id=0, topic="t", summary="s"))
    for e in s.iter_entries_unified():
        assert e.created_at is not None and e.updated_at is not None, e.kind


def test_superseded_by_must_name_an_entry_of_the_same_kind(ctx):
    s = ctx.storage
    rid = _rule(s)
    kid = s.insert_knowledge(KnowledgeRow(id=0, topic="t", summary="s"))
    assert kid != 999
    with pytest.raises(_db_errors()):
        s.update_entry("rule", rid, touch=False, superseded_by=999)
    assert s.find_entry("rule", rid).superseded_by is None


def test_a_relation_must_join_two_entries(ctx):
    s = ctx.storage
    rid = _rule(s)
    with pytest.raises(_db_errors()):
        s.insert_relation(RelationRow(id=0, source_type=EntityType.RULE, source_id=rid,
                                      target_type=EntityType.KNOWLEDGE, target_id=999,
                                      relation="related"))
    with pytest.raises(_db_errors()):
        _raw(ctx.store, "INSERT INTO relations (source_type, source_id, target_type, target_id, "
                        f"relation) VALUES ('plugin', {rid}, 'rule', {rid}, 'related')")
    assert s.count_relations() == 0


def test_deleting_an_entry_removes_its_relations_and_clears_pointers_to_it(ctx):
    s = ctx.storage
    a, b, c = _rule(s, "a"), _rule(s, "b"), _rule(s, "c")
    for src, tgt in ((a, b), (b, c), (a, c)):
        s.insert_relation(RelationRow(id=0, source_type=EntityType.RULE, source_id=src,
                                      target_type=EntityType.RULE, target_id=tgt,
                                      relation="related"))
    assert s.supersede_rule(a, b, "t")
    s.delete_entry("rule", b)
    left = [(r.source_id, r.target_id) for r in s.iter_relations()]
    assert left == [(a, c)]
    old = s.find_entry("rule", a)
    assert (old.status, old.superseded_by) == ("superseded", None)
    # an audit row outlives the entry it is about
    assert s.list_rule_events(a)


def test_a_refused_write_does_not_hold_the_store_against_other_connections(ctx):
    s = ctx.storage
    rid = _rule(s)
    with pytest.raises(_db_errors()):
        s.update_entry("rule", rid, touch=False, status="bogus")
    other = open_context(ctx.store)
    assert _rule(other.storage, "from another connection") == rid + 1


def test_postgres_facets_are_jsonb(ctx):
    if ctx.backend != "postgres":
        pytest.skip("SQLite has no jsonb")
    rows = _raw(ctx.store, "SELECT data_type, is_nullable FROM information_schema.columns "
                           "WHERE table_name = 'entries' AND column_name = 'facets_json'", fetch=True)
    assert rows == [("jsonb", "NO")]


def test_a_new_store_is_at_the_current_schema_with_nothing_to_repair(ctx):
    assert _version(ctx.store) == CORE_VERSION
    assert ctx.storage.integrity_report.repairs == []


# ---- the start that adds the rules --------------------------------------------------

def _seed_repairable(store: str) -> None:
    _raw(store, "INSERT INTO relations (source_type, source_id, target_type, target_id, relation) "
                "VALUES ('rule', 1, 'knowledge', 999, 'related')")
    _raw(store, "INSERT INTO relations (source_type, source_id, target_type, target_id, relation) "
                "VALUES ('error', 999, 'rule', 1, 'related')")
    _raw(store, "UPDATE entries SET superseded_by = 999 WHERE kind = 'rule' AND id = 3")
    _raw(store, "UPDATE entries SET created_at = NULL WHERE kind = 'knowledge' AND id = 3")
    _raw(store, "UPDATE entries SET created_at = NULL, updated_at = NULL "
                "WHERE kind = 'negative' AND id = 1")


def test_a_schema_23_store_is_repaired_and_every_repair_is_reported(v23):
    store, backend = v23
    _seed_repairable(store)
    c = open_context(store)
    s = c.storage
    assert _version(store) == CORE_VERSION
    got = "\n".join(s.integrity_report.repairs)
    for want in ("knowledge #999", "error #999", "rule #3: superseded_by 999",
                 "knowledge #3: created_at", "error #1: updated_at", "negative #2: updated_at",
                 "negative #1: no created_at and no updated_at"):
        assert want in got, (want, got)
    assert s.integrity_report.summary == {
        "relation deleted": 2, "superseded_by cleared": 1, "created_at set to updated_at": 1,
        "updated_at set to created_at": 3,
        "created_at and updated_at set to the time of the upgrade": 1}
    n1 = s.find_entry("negative", 1)
    assert n1.created_at is not None and n1.updated_at is not None
    assert s.count_relations() == 2
    r3 = s.find_entry("rule", 3)
    assert (r3.status, r3.superseded_by) == ("superseded", None)
    k3 = s.find_entry("knowledge", 3)
    assert k3.created_at == k3.updated_at is not None
    e1 = s.find_entry("error", 1)
    assert e1.updated_at == e1.created_at
    # the rules now hold on this store
    with pytest.raises(_db_errors()):
        s.update_entry("rule", 1, touch=False, status="bogus")
    # and a second start finds nothing to do
    assert open_context(store).storage.integrity_report.repairs == []
    assert [h.entity_id for h in c.search.search_entries("giraffe", kinds={"error"})] == [1]


REFUSALS = {
    "status": ("UPDATE entries SET status = 'bogus' WHERE kind = 'rule' AND id = 2",
               "rule #2: status 'bogus'"),
    "relation type": ("INSERT INTO relations (source_type, source_id, target_type, target_id, "
                      "relation) VALUES ('plugin', 1, 'rule', 1, 'related')",
                      "source type 'plugin'"),
    "facets": ("UPDATE entries SET facets_json = '[1]' WHERE kind = 'error' AND id = 2",
               "error #2: facets"),
}


@pytest.mark.parametrize("case", list(REFUSALS))
def test_a_row_with_no_right_repair_stops_the_start_and_changes_nothing(v23, case):
    from mcm_engine.integrity import IntegrityRefused
    store, backend = v23
    sql, want = REFUSALS[case]
    _seed_repairable(store)
    _raw(store, sql)
    before = _state(store)
    with pytest.raises(IntegrityRefused) as exc:
        open_context(store)
    assert any(want in p for p in exc.value.problems), exc.value.problems
    if backend == "postgres":
        assert _state(store) == before
    else:
        # SQLite stamps its version before the adapter step; the rows are as they were
        with sqlite3.connect(store) as conn:
            assert conn.execute("SELECT COUNT(*) FROM relations").fetchone()[0] == (
                5 if case == "relation type" else 4)
            assert conn.execute("SELECT superseded_by FROM entries WHERE kind = 'rule' "
                                "AND id = 3").fetchone()[0] == 999
    # a second start refuses the same way
    with pytest.raises(IntegrityRefused):
        open_context(store)


def test_a_4_1_store_reaches_the_current_schema_in_one_start(old):
    store, backend = old
    _raw(store, "INSERT INTO relations (source_type, source_id, target_type, target_id, relation) "
                "VALUES ('rule', 1, 'knowledge', 999, 'related')")
    c = open_context(store)
    assert _version(store) == CORE_VERSION
    got = "\n".join(c.storage.integrity_report.repairs)
    assert "knowledge #999" in got and "error #1: updated_at" in got
    assert c.storage.count_relations() == 2
    with pytest.raises(_db_errors()):
        c.storage.update_entry("rule", 1, touch=False, status="bogus")


# ---- the dry run ------------------------------------------------------------------

@pytest.mark.parametrize("origin", ["4.1", "v23"])
@pytest.mark.parametrize("backend", BACKENDS)
def test_preflight_reports_what_a_start_would_do_and_changes_nothing(backend, origin, tmp_path):
    from mcm_engine.integrity import preflight
    store = (_store_4_1 if origin == "4.1" else _store_v23)(backend, tmp_path)
    _raw(store, "INSERT INTO relations (source_type, source_id, target_type, target_id, relation) "
                "VALUES ('rule', 1, 'knowledge', 999, 'related')")
    before = _state(store)
    report = preflight(store)
    assert _state(store) == before
    assert report.ok and report.refusals == [] and report.error is None
    assert report.from_version == (22 if origin == "4.1" else 23)
    assert report.to_version == CORE_VERSION
    assert any("knowledge #999" in r for r in report.repairs)
    assert report.counts == {"knowledge": 3, "negative": 2, "error": 2, "rule": 4}
    # the real start then does what the dry run said
    c = open_context(store)
    assert c.storage.integrity_report.repairs == report.repairs


@pytest.mark.parametrize("backend", BACKENDS)
def test_preflight_reports_a_refusal_and_changes_nothing(backend, tmp_path):
    from mcm_engine.integrity import preflight
    store = _store_v23(backend, tmp_path)
    _raw(store, REFUSALS["status"][0])
    before = _state(store)
    report = preflight(store)
    assert _state(store) == before
    assert not report.ok
    assert any("rule #2: status 'bogus'" in p for p in report.refusals)


@pytest.mark.parametrize("backend", BACKENDS)
def test_preflight_reports_a_failed_last_check_of_the_old_tables(backend, tmp_path):
    from mcm_engine.integrity import preflight
    store = _store_4_1(backend, tmp_path)
    _raw(store, "DROP TABLE errors")
    try:
        before = _state(store)
        report = preflight(store)
        assert _state(store) == before
        assert not report.ok and report.error
    finally:
        if backend == "postgres":  # the database is shared with every other test
            _pg_exec("DROP SCHEMA public CASCADE; CREATE SCHEMA public")


def test_preflight_cli_prints_the_report_and_exits_by_it(tmp_path, capsys, monkeypatch):
    from mcm_engine.cli import main as cli_main
    store = _store_v23("sqlite", tmp_path)
    monkeypatch.setattr(sys, "argv", ["mcm-engine", "corpus-preflight", "--store", store])
    cli_main()
    data = json.loads(capsys.readouterr().out)
    assert data["ok"] is True and data["from_version"] == 23 and data["to_version"] == CORE_VERSION
    assert data["summary"] == {"updated_at set to created_at": 4} and data["repairs"] == 4
    assert data["named"] == []
    monkeypatch.setattr(sys, "argv", ["mcm-engine", "corpus-preflight", "--store", store,
                                      "--verbose"])
    cli_main()
    assert "error #1: updated_at missing; set to created_at" in json.loads(
        capsys.readouterr().out)["repairs"]
    monkeypatch.setattr(sys, "argv", ["mcm-engine", "corpus-preflight", "--store", store])
    _raw(store, REFUSALS["status"][0])
    with pytest.raises(SystemExit) as exc:
        cli_main()
    assert exc.value.code == 1
    data = json.loads(capsys.readouterr().out)
    assert data["ok"] is False and data["refusals"]


def test_replay_of_an_older_postgres_store_as_it_is_says_to_prepare_a_copy(tmp_path, capsys, monkeypatch):
    from mcm_engine.cli import main as cli_main
    store = _store_v23("postgres", tmp_path)
    before = _state(store)
    monkeypatch.setattr(sys, "argv", ["mcm-engine", "replay-queries",
                                      str(FIXTURES / "replay_mini.jsonl"), "--store", store])
    with pytest.raises(SystemExit) as exc:
        cli_main()
    assert exc.value.code == 2
    assert "--prepare on a COPY" in capsys.readouterr().err
    assert _state(store) == before
