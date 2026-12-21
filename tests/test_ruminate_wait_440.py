"""#440: a command that times each rumination call through a real server, and the search that waits behind it."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from mcm_engine.eval import ruminate_wait as rw
from mcm_engine.replay_queries import open_context

from .test_mcp_adapter_439 import _plain, _url
from .test_ruminate_repeat_419 import dupes
from .test_ruminate_server_419 import fixture, held

REPO = Path(__file__).resolve().parents[1]
CALLS = {"ruminate_questions", "ruminate_answers", "ruminate_marks"}


def _both(s) -> None:
    fixture(s)
    dupes(s)


def test_it_times_each_call_and_a_search_beside_it_and_leaves_the_store_as_it_was(tmp_path):
    (tmp_path / "srv").mkdir()
    store = tmp_path / "srv" / "t.db"
    _both(open_context(str(store)).storage)
    before = held(open_context(str(store), ensure=False).storage)
    with _plain(tmp_path / "srv") as up:
        doc = rw.measure(_url(up), batches=(2, 5), repeat=2, query="widget")
        ran = subprocess.run([sys.executable, "-m", "mcm_engine.cli", "ruminate", "wait", "--url", _url(up), "--batch", "2",
                              "--repeat", "1"], capture_output=True, text=True, encoding="utf-8", cwd=REPO, timeout=120)
    assert ran.returncode == 0, ran.stderr
    assert "ruminate_questions" in ran.stdout and "search alone" in ran.stdout
    assert "first ruminate_report" in ran.stdout and "pieces" in ran.stdout
    rows = doc["rows"]
    assert {(r["call"], r["batch"]) for r in rows} >= {(c, b) for c in CALLS for b in (2, 5)}
    assert {r["call"] for r in rows} >= {"ruminate_report"}
    for r in rows:
        assert r["runs"] == 2 and 0 < r["held_ms"]["p50"] <= r["held_ms"]["max"]
        assert 0 < r["search_ms"]["p50"] <= r["search_ms"]["max"]
    asked = [r for r in rows if r["call"] == "ruminate_questions"]
    assert [r["size"] for r in asked] == [2, 5], "each batch really carried that many questions"
    assert doc["search_alone_ms"]["p50"] > 0 and doc["undone"] >= 1
    cold = doc["cold"]
    assert cold["call"] == "ruminate_report" and cold["pieces"] >= 1 and cold["searches"] >= 1
    assert 0 < cold["held_ms"]["max"] <= cold["total_ms"] and cold["search_ms"]["max"] > 0
    assert all(r["pieces"] >= 1 for r in rows)
    assert held(open_context(str(store), ensure=False).storage) == before, "the measurement wrote nothing it did not take back"
    assert json.loads(json.dumps(doc)) == doc and "search alone" in rw.format_report(doc)


def test_a_server_that_is_not_there_is_an_error_with_no_trace(tmp_path):
    ran = subprocess.run([sys.executable, "-m", "mcm_engine.cli", "ruminate", "wait", "--url", "http://127.0.0.1:9"],
                         capture_output=True, text=True, encoding="utf-8", cwd=REPO, timeout=120)
    assert ran.returncode == 2 and "Traceback" not in ran.stderr and "ruminate wait:" in ran.stderr


@pytest.mark.gauntlet("a-wait-with-no-deadline-owner-or-end-state", site="src/mcm_engine/eval/ruminate_wait.py:crowd.run")
def test_the_first_call_can_be_the_questions_and_agents_can_search_beside_a_run(tmp_path):
    (tmp_path / "srv").mkdir()
    store = tmp_path / "srv" / "t.db"
    _both(open_context(str(store)).storage)
    before = held(open_context(str(store), ensure=False).storage)
    with _plain(tmp_path / "srv") as up:
        doc = rw.measure(_url(up), batches=(2,), repeat=1, query="widget", first="ruminate_questions", agents=2,
                         seconds=1.0, think=0.0, alone=True)
        ran = subprocess.run([sys.executable, "-m", "mcm_engine.cli", "ruminate", "wait", "--url", _url(up), "--batch", "2",
                              "--repeat", "1", "--first", "questions", "--agents", "2", "--seconds", "1", "--think", "50"],
                             capture_output=True, text=True, encoding="utf-8", cwd=REPO, timeout=120)
    assert ran.returncode == 0, ran.stderr
    assert "first ruminate_questions" in ran.stdout and "2 agents" in ran.stdout
    assert doc["cold"]["call"] == "ruminate_questions" and doc["cold"]["searches"] == 0
    assert "nothing beside it" in rw.format_report(doc)
    crowd = doc["crowd"]
    assert crowd["agents"] == 2 and crowd["alone"]["searches"] >= 2 and crowd["beside"]["searches"] >= 2
    assert crowd["beside"]["cycles"] >= 1
    for part in ("alone", "beside"):
        assert 0 < crowd[part]["p50"] <= crowd[part]["p95"] <= crowd[part]["max"]
    assert held(open_context(str(store), ensure=False).storage) == before, "the crowd left the store as it was"
    assert json.loads(json.dumps(doc)) == doc


def test_a_call_the_server_cuts_into_pieces_is_carried_to_its_end(monkeypatch):
    replies = [{"working": {"stage": "signatures", "done": 1, "of": 3}, "run_id": "rum-20260101T000000Z-00000000"},
               {"working": {"stage": "signatures", "done": 2, "of": 3}, "run_id": "rum-20260101T000000Z-00000000"},
               {"run_id": "rum-20260101T000000Z-00000000", "questions": []}]
    sent = []

    def fake(url, name, args, timeout):
        sent.append(dict(args))
        return 0.01 * len(sent), replies[len(sent) - 1]
    monkeypatch.setattr(rw, "call", fake)
    pieces, doc = rw.whole("http://x", "ruminate_questions", {"judge": rw.JUDGE, "run_id": ""}, 5.0)
    assert pieces == [0.01, 0.02, 0.03] and doc == replies[-1]
    assert [a["run_id"] for a in sent] == ["", replies[0]["run_id"], replies[0]["run_id"]], "the run is named once"


def test_a_server_that_never_finishes_a_call_is_an_error(monkeypatch):
    monkeypatch.setattr(rw, "PIECES_MAX", 7)
    monkeypatch.setattr(rw, "call", lambda *a: (0.01, {"working": {"stage": "s", "done": 0, "of": 1}}))
    try:
        rw.whole("http://x", "ruminate_report", {"judge": "none"}, 5.0)
    except rw.WaitError as e:
        assert "7" in str(e)
    else:
        raise AssertionError("it went on for ever")
