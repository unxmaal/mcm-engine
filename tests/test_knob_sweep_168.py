"""#168: score the ranking and threshold knobs against click labels, on the
real search path, without touching hit counts."""
from __future__ import annotations

import pytest

from mcm_engine import scoring
from mcm_engine.config import MCMConfig
from mcm_engine.eval.click_labels import Label
from mcm_engine.eval.knob_sweep import (
    KNOBS, Harness, answerable, bootstrap_ci, format_report, metrics, sweep, threshold_curve,
)
from mcm_engine.server import MCMServer
from mcm_engine.tools import search as search_mod


@pytest.fixture
def server(tmp_path):
    s = MCMServer(MCMConfig(project_name="t", db_path=str(tmp_path / "t.db")),
                  project_root=tmp_path)
    tool = lambda n: s.mcp._tool_manager._tools[n].fn.__wrapped__
    tool("add_rule")(title="Widget calibration widget", keywords="widget,widget,calibration",
                     content="widget widget widget calibration steps for the widget")
    tool("add_rule")(title="Gasket note", keywords="gasket",
                     content="a gasket note that mentions the widget once")
    tool("add_rule")(title="Unrelated", keywords="sprocket", content="sprocket only")
    tool("set_rule_metadata")(rule_id=2, importance=2)
    return s


WIDGET = Label("widget", "rules", (("rule", 2),), "s", "t")
MISSING = Label("widget", "rules", (("rule", 3),), "s", "t")


def test_rank_is_the_position_within_the_entrys_own_kind(server):
    h = Harness(server)
    assert h.rank(WIDGET) in (1, 2)
    assert h.rank(MISSING) is None
    assert h.rank(Label("widget", "rules", (("rule", 1), ("rule", 2)), "s", "t")) == 1


def test_scoring_does_not_change_hit_counts(server):
    counters = server.ctx.counters
    before = counters.get(search_mod.EntityType.RULE, 2).get("hit_count")
    h = Harness(server)
    for _ in range(3):
        h.rank(WIDGET)
    counters.flush()
    assert counters.get(search_mod.EntityType.RULE, 2).get("hit_count") == before


def test_metrics():
    m = metrics([1, 2, None, 10])
    assert m["n"] == 4 and m["found"] == 3
    assert m["mrr"] == pytest.approx((1 + 0.5 + 0 + 0.1) / 4)
    assert m["recall_at_1"] == 0.25 and m["recall_at_5"] == 0.5 and m["recall_at_10"] == 0.75
    assert metrics([])["mrr"] is None


def test_a_weight_moves_the_rank_and_is_put_back(server):
    h = Harness(server)
    default = scoring.W_IMPORTANCE
    with h.setting("W_IMPORTANCE", 50.0):
        assert scoring.W_IMPORTANCE == 50.0
        assert h.rank(WIDGET) == 1
    assert scoring.W_IMPORTANCE == default
    with h.setting("W_IMPORTANCE", 0.0), h.setting("W_RELEVANCE", 50.0):
        assert h.rank(WIDGET) == 2
    with pytest.raises(KeyError):
        with h.setting("W_NOPE", 1.0):
            pass


def test_sweep_reports_each_value_against_the_baseline(server):
    before = {k: getattr(mod, attr) for k, (mod, attr) in KNOBS.items()}
    rep = sweep(Harness(server), [WIDGET, MISSING], grid={"W_IMPORTANCE": [0.0, 50.0]}, seed=1)
    assert rep["labels"] == 2 and rep["baseline"]["n"] == 2
    rows = rep["knobs"]["W_IMPORTANCE"]
    assert [r["value"] for r in rows] == [0.0, 50.0]
    assert rows[1]["mrr"] >= rows[0]["mrr"]
    assert rows[1]["d_mrr"] == pytest.approx(rows[1]["mrr"] - rep["baseline"]["mrr"])
    assert len(rows[1]["ci"]) == 2 and rows[1]["ci"][0] <= rows[1]["d_mrr"] <= rows[1]["ci"][1]
    assert {k: getattr(mod, attr) for k, (mod, attr) in KNOBS.items()} == before
    assert "W_IMPORTANCE" in format_report(rep)


def test_default_grid_covers_every_ranking_weight(server):
    rep = sweep(Harness(server), [WIDGET], seed=1)
    assert set(rep["knobs"]) == set(KNOBS)
    assert all(any(r["is_default"] for r in rows) for rows in rep["knobs"].values())


def test_threshold_curve_counts_what_the_gate_keeps_and_returns(server):
    rows = threshold_curve(Harness(server), [WIDGET, MISSING], [0.0, 99.0])
    assert rows[0] == {"threshold": 0.0, "labels": 2, "kept": 1, "returned_per_query": 2.0}
    assert rows[1] == {"threshold": 99.0, "labels": 2, "kept": 0, "returned_per_query": 0.0}
    assert search_mod.RANK_THRESHOLD == 1.0


def test_bootstrap_ci_is_seeded_and_brackets_the_mean():
    d = [0.5, 0.0, -0.1, 0.2, 0.0, 0.3]
    lo, hi = bootstrap_ci(d, seed=3)
    assert (lo, hi) == bootstrap_ci(d, seed=3)
    assert lo <= sum(d) / len(d) <= hi
    assert bootstrap_ci([], seed=1) == (0.0, 0.0)


def test_answerable_keeps_labels_whose_entry_is_in_the_store(server):
    gone = Label("widget", "rules", (("rule", 404),), "s", "t")
    odd = Label("widget", "rules", (("gizmo", 1),), "s", "t")
    assert answerable(Harness(server), [WIDGET, gone, odd]) == [WIDGET]


def test_the_cli_mines_then_sweeps(tmp_path, capsys, monkeypatch):
    import json, sys
    from mcm_engine import cli
    t = tmp_path / "s.jsonl"
    use = lambda tid, name, **inp: {"sessionId": "s", "message": {"content": [
        {"type": "tool_use", "id": tid, "name": name, "input": inp}]}}
    res = lambda tid, text: {"message": {"content": [
        {"type": "tool_result", "tool_use_id": tid, "content": text}]}}
    t.write_text("\n".join(json.dumps(r) for r in [
        use("a", "mcp__mcm-engine__search", query="widget", scope="rules"),
        res("a", "[RULE #1] Widget calibration widget (x)"),
        use("b", "mcp__mcm-engine__get_entry", entity_type="rule", entry_id=1), res("b", "x")]))
    labels = tmp_path / "labels.jsonl"
    monkeypatch.setattr(sys, "argv", ["mcm-engine", "click-labels", str(t), "--out", str(labels)])
    cli.main()
    assert "1 labels from 1 transcripts" in capsys.readouterr().out
    monkeypatch.setenv("MCM_PROJECT_NAME", "t")
    monkeypatch.setenv("MCM_DB_PATH", str(tmp_path / "k.db"))
    monkeypatch.setattr(sys, "argv", ["mcm-engine", "knob-sweep", "--labels", str(labels),
                                      "--project-root", str(tmp_path), "--json"])
    cli.main()
    rep = json.loads(capsys.readouterr().out)
    assert rep["labels_in_file"] == 1 and rep["labels"] == 0 and rep["gate"][0]["labels"] == 0


def test_a_knob_that_moves_nothing_is_reported_as_untested(server):
    rep = sweep(Harness(server), [WIDGET], grid={"PINNED_WEIGHT": [0.0, 8.0],
                                                 "W_IMPORTANCE": [0.0, 50.0]}, seed=1)
    text = format_report(rep)
    assert "Untested here" in text and "PINNED_WEIGHT" in text.split("Untested here")[1]
    assert "W_IMPORTANCE" not in text.split("Untested here")[1]
