"""#168 part 4: replay asks the store whether it held something for an op's
topic at the time, so a consequential op that did not fail gets a label."""
from __future__ import annotations

import json
import sys

import pytest

from mcm_engine.backends import EntityType
from mcm_engine.config import MCMConfig
from mcm_engine.eval.kb_oracle import kb_oracle, label_traces
from mcm_engine.eval.replay import TraceEvent, should_retrieve
from mcm_engine.eval.trace_transcript import load_transcript
from mcm_engine.server import MCMServer


@pytest.fixture
def server(tmp_path):
    s = MCMServer(MCMConfig(project_name="t", db_path=str(tmp_path / "t.db")),
                  project_root=tmp_path)
    s.mcp._tool_manager._tools["add_rule"].fn.__wrapped__(
        title="Widget calibration", keywords="widget", content="calibrate the widget first")
    return s


def test_label_traces_fills_only_consequential_ops_with_a_topic():
    asked = []

    def has_hit(topic, before=""):
        asked.append((topic, before))
        return topic == "widget"

    trace = [
        TraceEvent(0, "search", looked_up=True, topic="widget"),
        TraceEvent(1, "Read", topic="widget"),
        TraceEvent(2, "Edit", consequential=True, topic="widget", ts="2026-12-01T00:00:00Z"),
        TraceEvent(3, "Edit", consequential=True, topic="gasket"),
        TraceEvent(4, "Bash", consequential=True, topic=""),
    ]
    assert label_traces([trace], has_hit) == 2
    assert [e.kb_has_hit for e in trace] == [None, None, True, False, None]
    assert asked == [("widget", "2026-12-01T00:00:00Z"), ("gasket", "")]
    assert should_retrieve(trace[2]) is True and should_retrieve(trace[3]) is False


def test_the_oracle_reads_the_store_without_bumping_hits(server):
    has_hit = kb_oracle(server)
    before = server.ctx.counters.get(EntityType.RULE, 1).get("hit_count")
    assert has_hit("widget") is True
    assert has_hit("sprocket") is False
    assert has_hit("") is False
    server.ctx.counters.flush()
    assert server.ctx.counters.get(EntityType.RULE, 1).get("hit_count") == before


def test_an_entry_written_after_the_op_does_not_count(server):
    has_hit = kb_oracle(server)
    assert has_hit("widget", before="2000-01-01T00:00:00Z") is False
    assert has_hit("widget", before="2999-01-01T00:00:00Z") is True
    assert has_hit("widget", before="not a date") is True


def test_the_oracle_asks_the_store_once_per_topic_and_time(server, monkeypatch):
    from mcm_engine.tools import search as search_mod
    calls = []
    real = search_mod._search_all_scopes
    monkeypatch.setattr(search_mod, "_search_all_scopes",
                        lambda *a, **k: calls.append(a[3]) or real(*a, **k))
    has_hit = kb_oracle(server)
    for _ in range(3):
        has_hit("widget")
        has_hit("widget", before="2999-01-01T00:00:00Z")
    assert calls == ["widget"]


def _transcript(tmp_path):
    recs = [
        {"timestamp": "2999-01-01T00:00:00Z", "message": {"content": [
            {"type": "tool_use", "id": "a", "name": "Edit", "input": {"file_path": "src/widget.py"}}]}},
        {"timestamp": "2999-01-01T00:00:01Z", "message": {"content": [
            {"type": "tool_use", "id": "b", "name": "Edit", "input": {"file_path": "src/gasket.py"}}]}},
    ]
    p = tmp_path / "s.jsonl"
    p.write_text("\n".join(json.dumps(r) for r in recs))
    return p


def test_the_trace_carries_each_ops_time(tmp_path):
    trace = load_transcript(_transcript(tmp_path))
    assert [e.ts for e in trace] == ["2999-01-01T00:00:00Z", "2999-01-01T00:00:01Z"]


def test_replay_eval_with_kb_labels_the_ops(server, tmp_path, capsys, monkeypatch):
    from mcm_engine import cli
    monkeypatch.setenv("MCM_PROJECT_NAME", "t")
    monkeypatch.setenv("MCM_DB_PATH", str(tmp_path / "t.db"))
    t = str(_transcript(tmp_path))
    monkeypatch.setattr(sys, "argv", ["mcm-engine", "replay-eval", t])
    cli.main()
    plain = json.loads(capsys.readouterr().out)
    assert plain["consequential_unlabeled"] == 2 and "kb_labeled" not in plain
    monkeypatch.setattr(sys, "argv", ["mcm-engine", "replay-eval", t, "--kb",
                                      "--project-root", str(tmp_path)])
    cli.main()
    rep = json.loads(capsys.readouterr().out)
    assert rep["kb_labeled"] == 2 and rep["kb_positive"] == 1
    assert rep["consequential_unlabeled"] == 0
    risk = next(p for p in rep["policies"] if p["policy"].startswith("risk"))
    assert risk["tp"] == 1 and risk["fp"] == 1
