"""#385: where one search's time goes, and what N searches cost one after
another and at the same time, on the real tool path. No wall-time bounds."""
from __future__ import annotations

import json
import sys

import pytest

from mcm_engine.config import MCMConfig
from mcm_engine.eval import search_bench as sb
from mcm_engine.server import MCMServer
from mcm_engine.tools import search as search_mod


@pytest.fixture
def server(tmp_path):
    s = MCMServer(MCMConfig(project_name="t", db_path=str(tmp_path / "t.db")),
                  project_root=tmp_path)
    tool = lambda n: s.mcp._tool_manager._tools[n].fn.__wrapped__
    tool("add_rule")(title="Widget calibration", keywords="widget,calibration",
                     content="widget calibration steps for the widget")
    tool("add_rule")(title="Gasket note", keywords="gasket",
                     content="a gasket note that mentions the widget once")
    tool("add_knowledge")(topic="widget-torque", summary="the widget wants 4 Nm")
    tool("add_negative")(category="widget", what_failed="widget glue", why_failed="it melts",
                         correct_approach="use the gasket")
    return s


@pytest.fixture
def report(server):
    return sb.run(server, ["widget", "gasket"], n=3, repeat=2, limit=8)


def test_the_parts_of_one_search_add_up_to_the_whole(report):
    one = report["single"]
    assert set(one["parts"]) == set(sb.PARTS)
    assert all(p["ms"] >= 0 for p in one["parts"].values()), one["parts"]
    assert sum(p["ms"] for p in one["parts"].values()) == pytest.approx(one["total_ms"], rel=0.02)
    assert sum(p["share"] for p in one["parts"].values()) == pytest.approx(1.0, abs=0.02)


def test_each_part_counts_the_calls_it_made(report):
    parts = report["single"]["parts"]
    assert parts["fts"]["calls"] >= 4  # one per entity scope
    assert parts["entry_read"]["calls"] >= 1
    assert parts["hit_write"]["calls"] >= 2  # hit_count and last_hit_at per hit
    assert parts["tracker"]["calls"] == 3


def test_the_largest_part_is_named_and_over_half_only_when_it_is(report):
    one = report["single"]
    top = max(one["parts"], key=lambda k: one["parts"][k]["ms"])
    assert one["largest"] == top
    assert one["over_half"] == (top if one["parts"][top]["share"] > 0.5 else None)


def test_each_query_reports_its_time_and_hits(report):
    rows = {r["query"]: r for r in report["single"]["by_query"]}
    assert set(rows) == {"widget", "gasket"}
    assert rows["widget"]["hits"] >= 3 and rows["widget"]["total_ms"] > 0


def test_the_burst_goes_through_the_limit_of_one(report):
    burst = report["burst"]
    assert burst["n"] == 3
    assert burst["limited_in_flight"] == 1
    for key in ("single_ms", "serial_ms", "limited_ms", "unlimited_ms"):
        assert burst[key] > 0, key
    assert burst["limited_over_single"] == pytest.approx(burst["limited_ms"] / burst["single_ms"])
    assert burst["unlimited_over_single"] == pytest.approx(burst["unlimited_ms"] / burst["single_ms"])


def test_the_unlimited_burst_says_whether_it_found_the_same_entries(report):
    burst = report["burst"]
    assert 1 <= burst["unlimited_in_flight"] <= 3
    assert burst["unlimited_same_ids"] is True
    assert burst["unlimited_errors"] == []


def test_the_burst_is_also_sent_over_http_in_one_session(report):
    http = report["http"]
    assert http["in_flight"] == 1
    for key in ("session_ms", "one_ms", "n_ms"):
        assert http[key] > 0, key
    assert http["n_over_one"] == pytest.approx(http["n_ms"] / http["one_ms"])


def test_http_can_be_left_out(server):
    assert sb.run(server, ["widget"], n=2, repeat=1, http=False)["http"] is None


def test_the_probe_is_gone_afterwards(server):
    before = (search_mod._search_all_scopes, vars(server.ctx.storage).copy(),
              vars(server.ctx.counters).copy(), vars(server.tracker).copy())
    sb.run(server, ["widget"], n=2, repeat=1, http=False)
    assert search_mod._search_all_scopes is before[0]
    assert vars(server.ctx.storage) == before[1]
    assert vars(server.ctx.counters) == before[2]
    assert vars(server.tracker) == before[3]


def test_the_probe_is_gone_after_a_failure(server, monkeypatch):
    original = search_mod._search_all_scopes

    def boom(*a, **k):
        raise RuntimeError("no")

    monkeypatch.setattr(server.mcp, "call_tool", boom)
    with pytest.raises(RuntimeError):
        sb.run(server, ["widget"], n=2, repeat=1, http=False)
    assert search_mod._search_all_scopes is original
    assert "find_entry" not in vars(server.ctx.storage)


def test_a_query_list_shorter_than_n_is_cycled(server):
    rep = sb.run(server, ["widget"], n=3, repeat=1, http=False)
    assert rep["burst"]["queries"] == ["widget"] * 3


def test_no_queries_or_a_burst_of_none_is_refused(server):
    with pytest.raises(ValueError):
        sb.run(server, [], n=3)
    with pytest.raises(ValueError):
        sb.run(server, ["widget"], n=0)


def test_the_table_names_every_part_and_both_ratios(report):
    text = sb.format_report(report)
    for part in sb.PARTS:
        assert part in text
    assert "limit of one" in text and "no limit" in text and "over HTTP" in text


def test_the_cli_prints_the_report_as_json(tmp_path, capsys, monkeypatch):
    from mcm_engine import cli
    monkeypatch.setenv("MCM_PROJECT_NAME", "t")
    monkeypatch.setenv("MCM_DB_PATH", str(tmp_path / "k.db"))
    monkeypatch.setattr(sys, "argv", ["mcm-engine", "search-bench", "widget", "--n", "2", "--repeat", "1",
                                      "--no-http", "--project-root", str(tmp_path), "--json"])
    cli.main()
    rep = json.loads(capsys.readouterr().out)
    assert rep["queries"] == ["widget"] and rep["n"] == 2 and set(rep["single"]["parts"]) == set(sb.PARTS)
    assert rep["store"]


def test_the_cli_refuses_a_dsn_without_a_template(capsys, monkeypatch):
    from mcm_engine import cli
    monkeypatch.setattr(sys, "argv", ["mcm-engine", "search-bench", "--kb-dsn", "postgresql://x/y"])
    with pytest.raises(SystemExit) as e:
        cli.main()
    assert e.value.code == 2 and "--kb-template" in capsys.readouterr().err
