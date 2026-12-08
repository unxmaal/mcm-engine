"""Characterization replay harness (issue #182).

The harness itself is verified: a checked-in mini transcript replays against
a seeded store with a pinned all-agree result, and a store whose unified side
was tampered with is reported as disagreeing (so a 1.0 can only come from
real agreement).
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
    format_report,
    jaccard,
    kind_bytes,
    open_context,
    prefix_agreement,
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


def test_metrics():
    assert jaccard([], []) == 1.0
    assert jaccard([["RULE", 1]], [["RULE", 1], ["RULE", 2]]) == 0.5
    assert prefix_agreement([["A", 1], ["A", 2]], [["A", 1], ["A", 3]]) == 0.5
    assert prefix_agreement([], [["A", 1]]) == 0.0


def test_seeded_store_agrees_completely(tmp_path, monkeypatch):
    ctx = open_context(str(tmp_path / "k.db"))
    _seed(ctx.storage)
    report = replay(ctx, extract_queries([FIXTURE]), store="k.db")
    assert report.counts == {"search": 3, "report_error": 1, "get_entry": 2, "read_rule": 1}
    for tool in ("search", "get_entry", "read_rule"):
        assert report.agreement[tool]["agree"] == 1.0, tool
    assert report.agreement["search"]["exact_order"] == 1.0
    assert report.agreement["search"]["text_identical"] == 1.0
    # report_error is gated on an absolute raw FTS score; on a six-row store the
    # two indexes sit on different scales, so the harness must report the flip
    # rather than hide it, and show the paths agree with the gate off.
    re = report.agreement["report_error"]
    assert re["agree"] == 1.0 or (re["gate_flips"] == 1 and re["mean_ungated_jaccard"] == 1.0)
    assert [d["tool"] for d in report.disagreements] in ([], ["report_error"])
    # the replay is read-only: no hit counts moved
    assert ctx.storage.find_by_id(
        __import__("mcm_engine.backends", fromlist=["EntityType"]).EntityType.KNOWLEDGE, 1
    ).hit_count == 0
    assert "agree=1.000 over 3 scored" in format_report(report)
    # #199: sizes per tool, ratios only over the queries the transcript paired
    s = report.sizes["search"]
    assert s["legacy"]["n"] == 3 and s["unified"]["n"] == 3
    rb = wire_bytes("0123456789")
    assert s["recorded"] == {"n": 1, "total": rb, "median": float(rb), "p90": float(rb)}
    assert (s["paired"], s["unpaired"]) == (1, 2)
    monkeypatch.setenv("MCM_ENTRY_MODEL", "legacy")
    _, mahjong_text = _ranked_ids(ctx, extract_queries([FIXTURE])[0], "")
    assert s["legacy_ratio"] == wire_bytes(mahjong_text) / rb
    assert s["unified_ratio"] > 0
    assert set(s["legacy"]["by_kind"]) <= {"knowledge", "negative", "error", "rule", "other"}
    assert sum(s["legacy"]["by_kind"].values()) > 0
    printed = format_report(report)
    assert "bytes/search:" in printed and "of recorded" in printed


def test_tampered_unified_side_is_reported(tmp_path):
    ctx = open_context(str(tmp_path / "k.db"))
    r = _seed(ctx.storage)
    # the unified side drifts: a rule loses its facets, a negative changes its text
    ctx.storage.update_entry("rule", r, title="renamed on the unified side")
    ctx.storage.delete_entry("knowledge", 1)
    ctx.storage.update_entry("negative", 1, summary="tampered")
    report = replay(ctx, extract_queries([FIXTURE]), store="k.db")
    tools = {d["tool"] for d in report.disagreements}
    assert {"get_entry", "read_rule", "search"} <= tools
    assert report.agreement["search"]["agree"] < 1.0
    # the server's point reads do not read entries, so what they serve is
    # unchanged; the drift shows as a projection mismatch. #999 is on neither side.
    ge = report.agreement["get_entry"]
    assert (ge["agree"], ge["scored"], ge["missing_both"]) == (1.0, 1, 1)
    assert ge["entries_projection_equal"] == 0.0
    assert report.agreement["read_rule"]["entries_projection_equal"] == 0.0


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
    assert data["counts"]["search"] == 3 and data["agreement"]["search"]["agree"] == 1.0


def test_verify_entries_cli_reports_counts_and_exit_code(tmp_path, capsys, monkeypatch):
    import pytest as _pytest
    ctx = open_context(str(tmp_path / "k.db"))
    _seed(ctx.storage)
    monkeypatch.setattr(sys, "argv", ["mcm-engine", "corpus-verify-entries", "--store",
                                      str(tmp_path / "k.db")])
    cli_main()
    data = json.loads(capsys.readouterr().out)
    assert data["counts"]["rule"] == {"legacy": 2, "entries": 2}
    assert data["divergence"] == []
    ctx.storage.delete_entry("rule", 1)
    with _pytest.raises(SystemExit) as exc:
        cli_main()
    assert exc.value.code == 1
    data = json.loads(capsys.readouterr().out)
    assert data["counts"]["rule"] == {"legacy": 2, "entries": 1}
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
