"""#440: a command that times each rumination call through a real server, and the search that waits behind it."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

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
    rows = doc["rows"]
    assert {(r["call"], r["batch"]) for r in rows} >= {(c, b) for c in CALLS for b in (2, 5)}
    assert {r["call"] for r in rows} >= {"ruminate_report"}
    for r in rows:
        assert r["runs"] == 2 and 0 < r["held_ms"]["p50"] <= r["held_ms"]["max"]
        assert 0 < r["search_ms"]["p50"] <= r["search_ms"]["max"]
    asked = [r for r in rows if r["call"] == "ruminate_questions"]
    assert [r["size"] for r in asked] == [2, 5], "each batch really carried that many questions"
    assert doc["search_alone_ms"]["p50"] > 0 and doc["first_questions_ms"] > 0 and doc["undone"] >= 1
    assert held(open_context(str(store), ensure=False).storage) == before, "the measurement wrote nothing it did not take back"
    assert json.loads(json.dumps(doc)) == doc and "search alone" in rw.format_report(doc)


def test_a_server_that_is_not_there_is_an_error_with_no_trace(tmp_path):
    ran = subprocess.run([sys.executable, "-m", "mcm_engine.cli", "ruminate", "wait", "--url", "http://127.0.0.1:9"],
                         capture_output=True, text=True, encoding="utf-8", cwd=REPO, timeout=120)
    assert ran.returncode == 2 and "Traceback" not in ran.stderr and "ruminate wait:" in ran.stderr
