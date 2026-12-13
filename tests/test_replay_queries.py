"""Replay harness (issue #182): a checked-in mini transcript replays against a
seeded store with a pinned result, and a changed store shows up in the
comparison of two reports.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from mcm_engine.backends import ErrorRow, KnowledgeRow, NegativeRow, RuleRow
from mcm_engine.cli import main as cli_main
from mcm_engine.replay_queries import (
    _ranked_ids,
    extract_queries,
    compare_reports,
    format_report,
    kind_bytes,
    open_context,
    replay,
    wire_bytes,
)

FIXTURE = Path(__file__).parent / "fixtures" / "replay_mini.jsonl"


def _seed(storage):
    storage.insert_knowledge(KnowledgeRow(id=0, topic="mahjong timer", summary="turn clock",
                                          detail="body", tags="mj"))
    storage.insert_knowledge(KnowledgeRow(id=0, topic="mahjong scoring", summary="old way"))
    storage.insert_negative(NegativeRow(id=0, category="measurement", what_failed="counted sets",
                                        why_failed="zebra", correct_approach="rank"))
    storage.insert_error(ErrorRow(id=0, pattern="database is locked", context="wal",
                                  root_cause="giraffe contention", fix="retry"))
    r = storage.insert_rule(RuleRow(id=0, title="Nudge deadlock fix", keywords="nudge",
                                    content="# body", description="d", file_path="rules/x.md"))
    r2 = storage.insert_rule(RuleRow(id=0, title="Archived nudge", keywords="nudge", content="b"))
    storage.soft_delete_rule(r2)
    return r


def test_extract_queries_keeps_only_replayable_tool_uses():
    qs = extract_queries([FIXTURE])
    assert [q.tool for q in qs] == ["search", "search", "report_error", "get_entry",
                                    "get_entry", "read_rule", "search"]
    assert qs[1].args == {"query": "nudge", "scope": "rules", "detail": "full",
                          "include_archived": True}
    assert all(q.source == "replay_mini.jsonl" for q in qs)
    # #199: a tool_use is paired with its recorded tool_result (string or
    # text blocks); unpaired queries carry -1
    assert [q.recorded_bytes for q in qs] == [wire_bytes("0123456789"), -1, wire_bytes("abcdef"), -1, -1, -1, -1]
    assert extract_queries(["/nonexistent/transcript.jsonl"]) == []


def test_wire_bytes_is_the_compact_json_envelope():
    assert wire_bytes("ab") == len('{"result":"ab"}')
    assert wire_bytes("…\n") == len('{"result":"…\\n"}'.encode("utf-8"))


def test_kind_bytes_attributes_each_hit_to_its_kind():
    rule = "[RULE #1] title\n  body line"
    neg = "[NEGATIVE #2] what\n(a parenthesis line)\n--- a divider in the body ---\n  Why: x"
    text = "\n\n".join([neg, rule]) + "\n\n(summary view)"
    kb = kind_bytes(text, {"negative": [neg], "rule": [rule]})
    assert kb == {"negative": len(neg), "rule": len(rule),
                  "other": len("\n\n") + len("\n\n(summary view)")}
    assert sum(kb.values()) == len(text)


def test_seeded_store_replays_with_the_pinned_result(tmp_path):
    ctx = open_context(str(tmp_path / "k.db"))
    _seed(ctx.storage)
    queries = extract_queries([FIXTURE])
    report = replay(ctx, queries, store="k.db")
    assert report.counts == {"search": 3, "report_error": 1, "get_entry": 2, "read_rule": 1}
    assert report.results["search"] == {"n": 3, "empty": 0, "empty_share": 0.0}
    # get_entry #999 is not there
    assert report.results["get_entry"] == {"n": 2, "missing": 1, "missing_share": 0.5}
    assert report.results["read_rule"] == {"n": 1, "missing": 0, "missing_share": 0.0}
    # the replay is read-only: no hit counts moved
    assert ctx.storage.find_entry("knowledge", 1).hit_count == 0
    # #199: sizes per tool, the ratio only over the queries the transcript paired
    s = report.sizes["search"]
    assert s["replayed"]["n"] == 3
    rb = wire_bytes("0123456789")
    assert s["recorded"] == {"n": 1, "total": rb, "median": float(rb), "p90": float(rb)}
    assert (s["paired"], s["unpaired"]) == (1, 2)
    _, mahjong_text = _ranked_ids(ctx, queries[0], "")
    assert s["replayed_ratio"] == wire_bytes(mahjong_text) / rb
    assert set(s["replayed"]["by_kind"]) <= {"knowledge", "negative", "error", "rule", "other"}
    assert sum(s["replayed"]["by_kind"].values()) > 0
    printed = format_report(report)
    assert "search        n=3     empty=0 (0.0%)" in printed
    assert "bytes/search:" in printed and "of recorded" in printed


def test_a_changed_store_shows_in_the_comparison(tmp_path):
    ctx = open_context(str(tmp_path / "k.db"))
    r = _seed(ctx.storage)
    queries = extract_queries([FIXTURE])
    before = replay(ctx, queries, store="k.db").as_dict()
    assert compare_reports(before, replay(ctx, queries, store="k.db").as_dict())["search"]["identical"] == 1.0
    ctx.storage.delete_entry("knowledge", 1)
    ctx.storage.delete_entry("rule", r)
    after = replay(ctx, queries, store="k.db")
    cmp = compare_reports(before, after.as_dict())
    assert cmp["search"]["identical"] < 1.0 and cmp["search"]["no_new_ids"] == 1.0
    assert after.results["read_rule"]["missing"] == 1


def test_cli_writes_a_json_report(tmp_path, capsys, monkeypatch):
    ctx = open_context(str(tmp_path / "k.db"))
    _seed(ctx.storage)
    out = tmp_path / "report.json"
    monkeypatch.setattr(sys, "argv", ["mcm-engine", "replay-queries", str(FIXTURE),
                                      "--store", str(tmp_path / "k.db"), "--out", str(out)])
    cli_main()
    printed = capsys.readouterr().out
    assert "search        n=3" in printed
    data = json.loads(out.read_text())
    assert data["counts"]["search"] == 3 and data["results"]["search"]["empty"] == 0
    assert len(data["ranked"]) == 4


def test_verify_entries_cli_reports_counts_and_exit_code(tmp_path, capsys, monkeypatch):
    import shutil
    import sqlite3
    import pytest as _pytest
    ctx = open_context(str(tmp_path / "k.db"))
    _seed(ctx.storage)
    monkeypatch.setattr(sys, "argv", ["mcm-engine", "corpus-verify-entries", "--store",
                                      str(tmp_path / "k.db")])
    cli_main()
    data = json.loads(capsys.readouterr().out)
    assert data["old_tables"] is False and data["counts"]["rule"] == {"entries": 2}
    assert data["divergence"] == []
    # a 4.x store whose entries copy lost a row
    old = str(tmp_path / "old.db")
    shutil.copy(FIXTURE.parent / "store_4_1.sqlite", old)
    with sqlite3.connect(old) as c:
        c.execute("DELETE FROM entries WHERE kind = 'rule' AND id = 1")
    monkeypatch.setattr(sys, "argv", ["mcm-engine", "corpus-verify-entries", "--store", old])
    with _pytest.raises(SystemExit) as exc:
        cli_main()
    assert exc.value.code == 1
    data = json.loads(capsys.readouterr().out)
    assert data["old_tables"] is True and data["counts"]["rule"] == {"legacy": 4, "entries": 3}
    assert "rule #1: missing from entries" in data["divergence"]


# ---- before/after comparison of two reports (#199) -------------------------------

def _ranked(tool, seq, ids):
    return {"tool": tool, "source": "t.jsonl", "seq": seq, "ids": ids}


def test_report_carries_the_ranked_ids_of_every_search_shaped_query(tmp_path, monkeypatch):
    ctx = open_context(str(tmp_path / "r.db"))
    _seed(ctx.storage)
    report = replay(ctx, extract_queries([FIXTURE]), store="r.db").as_dict()
    shaped = report["counts"]["search"] + report["counts"]["report_error"]
    assert len(report["ranked"]) == shaped
    assert {"tool", "source", "seq", "ids"} <= set(report["ranked"][0])


def test_compare_reports_says_what_survived():
    from mcm_engine.replay_queries import compare_reports
    K, E = "KNOWLEDGE", "ERROR"
    before = {"ranked": [
        _ranked("search", 1, [[K, 1], [K, 2], [E, 9]]),      # junk error dropped after
        _ranked("search", 2, [[K, 1], [K, 2]]),              # untouched
        _ranked("search", 3, [[K, 1]]),                      # a new id appears after
        _ranked("report_error", 4, [[E, 5], [K, 3]]),        # emptied after
    ]}
    after = {"ranked": [
        _ranked("search", 1, [[K, 1], [K, 2]]),
        _ranked("search", 2, [[K, 1], [K, 2]]),
        _ranked("search", 3, [[K, 7]]),
        _ranked("report_error", 4, []),
    ]}
    out = compare_reports(before, after)
    s = out["search"]
    assert s["n"] == 3
    assert s["identical"] == pytest.approx(1 / 3)
    assert s["no_new_ids"] == pytest.approx(2 / 3)
    assert s["kept_kinds_top5_unchanged"] == pytest.approx(2 / 3)
    assert s["emptied"] == 0
    r = out["report_error"]
    assert r["n"] == 1 and r["emptied"] == 1 and r["error_ids_unchanged"] == 0


def test_replay_compare_cli_prints_one_line_per_tool(tmp_path, capsys, monkeypatch):
    b, a = tmp_path / "b.json", tmp_path / "a.json"
    b.write_text(json.dumps({"ranked": [_ranked("search", 1, [["KNOWLEDGE", 1]])]}))
    a.write_text(json.dumps({"ranked": [_ranked("search", 1, [["KNOWLEDGE", 1]])]}))
    monkeypatch.setattr(sys, "argv", ["mcm-engine", "replay-compare", str(b), str(a)])
    cli_main()
    out = capsys.readouterr().out
    assert "search" in out and "identical=1.000" in out
