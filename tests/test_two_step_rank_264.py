"""Issue #264: Postgres ranks a large match set in two steps (ts_rank picks the
candidates, ts_rank_cd orders them), equal scores have a fixed order, and the
hook log can be summarized by lookup outcome."""
from __future__ import annotations

import json
import os
import sys

import pytest

from mcm_engine.backends import EntityType, RuleRow
from mcm_engine.hooks import lessons as L

DOC = "concat_ws(' ', title, summary, body, tags, facets_text)"


@pytest.fixture
def pg(monkeypatch):
    dsn = os.environ.get("MCM_TEST_POSTGRES_DSN")
    if not dsn:
        pytest.skip("MCM_TEST_POSTGRES_DSN not set")
    import psycopg
    from mcm_engine.adapters.postgres import search as PS
    from mcm_engine.adapters.postgres.storage import PostgresStorage
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public")
    storage = PostgresStorage(dsn=dsn)
    storage.ensure_schema()
    return storage, PS.PostgresSearch(dsn, query_mode="natural"), PS, dsn


def _rule(storage, title, body):
    return storage.insert_rule(RuleRow(id=0, title=title, keywords="", content=body))


def _spread(storage):
    """Eight rules whose cover-density rank and plain rank order differ."""
    ids = []
    for i in range(8):
        near = "alpha beta " * (i % 3 + 1)
        far = ("alpha " + "filler " * 30 + "beta ") * (8 - i)
        ids.append(_rule(storage, f"spread {i}", near + far))
    return ids


def _exact(dsn, tsq_fn, text, n, among=None):
    import psycopg
    clause = "" if among is None else "AND id = ANY(%s)"
    params = [text, text] + ([] if among is None else [among]) + [n]
    with psycopg.connect(dsn) as c:
        rows = c.execute(
            f"SELECT id, ts_rank_cd(tsv, {tsq_fn}('english', %s)) AS r FROM entries "
            f"WHERE tsv @@ {tsq_fn}('english', %s) AND kind = 'rule' {clause} "
            "ORDER BY r DESC, id DESC LIMIT %s", params).fetchall()
    return [(r[0], round(float(r[1]), 6)) for r in rows]


def _got(hits):
    return [(h.entity_id, round(h.score, 6)) for h in hits]


@pytest.mark.parametrize("query,tsq_fn,text", [
    ("alpha beta", "plainto_tsquery", "alpha beta"),
    ("alpha beta zzznomatch", "to_tsquery", "alpha | beta | zzznomatch"),
])
def test_matches_within_the_candidate_count_rank_exactly(pg, query, tsq_fn, text):
    storage, search, PS, dsn = pg
    _spread(storage)
    want = _exact(dsn, tsq_fn, text, 5)
    assert len(want) == 5
    assert _got(search.search_entries(query, kinds={"rule"}, limit=5)) == want
    assert _got(search.search(query, entity_types={EntityType.RULE}, limit=5)) == want


def test_the_costly_rank_orders_only_the_candidates(pg, monkeypatch):
    storage, search, PS, dsn = pg
    _spread(storage)
    import psycopg
    with psycopg.connect(dsn) as c:
        cheap = [r[0] for r in c.execute(
            "SELECT id FROM entries WHERE tsv @@ plainto_tsquery('english', 'alpha beta') "
            "AND kind = 'rule' ORDER BY ts_rank(tsv, plainto_tsquery('english', 'alpha beta')) DESC, id DESC "
            "LIMIT 3").fetchall()]
    monkeypatch.setattr(PS, "RANK_CANDIDATES", 3)
    want = _exact(dsn, "plainto_tsquery", "alpha beta", 2, among=cheap)
    assert _got(search.search_entries("alpha beta", kinds={"rule"}, limit=2)) == want
    assert _got(search.search("alpha beta", entity_types={EntityType.RULE}, limit=2)) == want


def test_a_limit_above_the_candidate_count_is_still_filled(pg, monkeypatch):
    storage, search, PS, dsn = pg
    _spread(storage)
    monkeypatch.setattr(PS, "RANK_CANDIDATES", 3)
    assert len(search.search_entries("alpha beta", kinds={"rule"}, limit=6)) == 6
    assert len(search.search("alpha beta", entity_types={EntityType.RULE}, limit=6)) == 6


def test_equal_scores_come_back_newest_first_whatever_was_touched_last(pg):
    storage, search, PS, dsn = pg
    ids = [_rule(storage, "gamma delta", "same body gamma") for _ in range(6)]
    # An UPDATE moves the row in the heap; scan order must not decide the result.
    storage.set_pinned(EntityType.RULE, ids[-1], True)
    storage.set_pinned(EntityType.RULE, ids[-1], False)
    for q in ("gamma delta", "gamma zzznomatch"):
        unified = [h.entity_id for h in search.search_entries(q, kinds={"rule"}, limit=4)]
        legacy = [h.entity_id for h in search.search(q, entity_types={EntityType.RULE}, limit=4)]
        assert unified == ids[::-1][:4]
        assert legacy == ids[::-1][:4]


def _events(tmp_path, rows):
    p = tmp_path / "events.jsonl"
    p.write_text("\n".join(json.dumps(r) for r in rows) + "\nnot json\n", encoding="utf-8")
    return p


def test_lesson_events_are_summarized_by_outcome(tmp_path):
    rows = [{"ts": 100.0, "action": "lessons", "status": "timeout", "ms": 600},
            {"ts": 101.0, "action": "lessons", "status": "timeout", "ms": 610},
            {"ts": 102.0, "action": "lessons", "status": "injected", "ms": 300},
            {"ts": 103.0, "action": "lessons", "status": "none", "ms": 100},
            {"ts": 104.0, "action": "warn"},
            {"ts": 5.0, "action": "lessons", "status": "timeout", "ms": 600}]
    rep = L.summarize_events(_events(tmp_path, rows), since_ts=50.0)
    assert rep["total"] == 4
    assert rep["by_status"]["timeout"] == {"n": 2, "share": 0.5, "p50_ms": 610, "p90_ms": 610, "max_ms": 610}
    assert rep["by_status"]["injected"]["n"] == 1
    assert rep["finished"] == {"n": 2, "p50_ms": 300, "p90_ms": 300, "max_ms": 300}


def test_a_log_with_no_lookups_reports_none_not_zero_rates(tmp_path):
    rep = L.summarize_events(_events(tmp_path, [{"ts": 1.0, "action": "warn"}]))
    assert rep == {"total": 0, "by_status": {}, "finished": None}
    assert L.summarize_events(tmp_path / "absent.jsonl")["total"] == 0


def test_lessons_report_cli_prints_the_shares(tmp_path, capsys, monkeypatch):
    from mcm_engine import cli
    p = _events(tmp_path, [{"ts": 9e12, "action": "lessons", "status": "timeout", "ms": 600},
                           {"ts": 9e12, "action": "lessons", "status": "none", "ms": 200}])
    monkeypatch.setattr(sys, "argv", ["mcm-engine", "lessons-report", "--events", str(p)])
    cli.main()
    out = capsys.readouterr().out
    assert "lookups: 2" in out and "timeout" in out and "50.0%" in out
    monkeypatch.setattr(sys, "argv", ["mcm-engine", "lessons-report", "--events", str(p), "--json"])
    cli.main()
    assert json.loads(capsys.readouterr().out)["by_status"]["timeout"]["n"] == 1


def test_sqlite_equal_scores_come_back_newest_first(tmp_path):
    from mcm_engine.adapters.sqlite.search import SqliteSearch
    from mcm_engine.adapters.sqlite.storage import SqliteStorage
    storage = SqliteStorage(db_path=str(tmp_path / "k.db"))
    storage.ensure_schema()
    ids = [_rule(storage, "gamma delta", "same body gamma") for _ in range(6)]
    search = SqliteSearch(db=storage._db)
    unified = [h.entity_id for h in search.search_entries("gamma delta", kinds={"rule"}, limit=4)]
    legacy = [h.entity_id for h in search.search("gamma delta", entity_types={EntityType.RULE}, limit=4)]
    assert unified == ids[::-1][:4]
    assert legacy == ids[::-1][:4]
