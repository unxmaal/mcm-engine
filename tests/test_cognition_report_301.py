"""#301 part C: `cognition report` counts what the hook logged, with denominators, and never invents a rate."""
from __future__ import annotations

import copy
import json
import subprocess
import sys
from pathlib import Path

import pytest

from mcm_engine import cognition_ops as ops

REPO = Path(__file__).resolve().parents[1]
EVENTS = ".claude/mcp-enforcement-events.jsonl"
T = 1797300000.0
NOW = T + 7000
WEEK = 7 * 86400.0
FP = {"AAAA": "0" * 16, "BBBB": "1" * 16, "CCCC": "2" * 16}


def ev(action, cid, at, session="synthetic-s1", **fields):
    return {"ts": T + at, "session_id": session, "action": "cognition_" + action, "v": 1, "cid": cid, **fields}


def opp(cid, at, decision, reason="", channel="context", **kw):
    rec = ev("opportunity", cid, at, decision=decision, channel=channel, **kw)
    if reason:
        rec["reason"] = reason
    return rec


def scan(cid, at, status, ms=None, candidates=0, **kw):
    rec = ev("scan", cid, at, status=status, candidates=candidates, project="synthetic", **kw)
    if ms is not None:
        rec["ms"] = ms
    return rec


def tally(cid, at, total, rejected, selected=0, **kw):
    return ev("candidate", cid, at, total=total, rejected=rejected, selected=selected, **kw)


def said(cid, at, notice, producer, fact, size, channel="context", **kw):
    return ev("notice", cid, at, notice=notice, producer=producer, fact_type=fact, references=["rule#1", "rule#2"],
              bytes=size, channel=channel, status="emitted", fingerprint=FP[notice], **kw)


def rated(at, notice, label):
    return {"ts": T + at, "action": "cognition_feedback", "v": 1, "notice": notice, "label": label}


def synthetic_week() -> list[dict]:
    """Invented events for three invented sessions; nothing here was measured."""
    s2 = {"session": "synthetic-s2"}
    picked_a = {"producer": "changed_basis", "fact_type": "basis_replaced", "notice": "AAAA"}
    picked_b = {"producer": "exploration", "fact_type": "new_link", "notice": "BBBB"}
    picked_c = {"producer": "changed_basis", "fact_type": "basis_expired", "notice": "CCCC"}
    notice_b = said("c10", 4000, "BBBB", "exploration", "new_link", 87, **s2)
    cooled = opp("c03", 60, "skipped", "cooldown_time")
    return [
        opp("c00", -10 * 86400, "skipped", "no_scan"),
        {"ts": T, "session_id": "synthetic-s1", "action": "lessons", "status": "hit", "query": "synthetic query"},
        scan("c01", 0, "ok", 120, 2, producers={"changed_basis": 1, "exploration": 1}) | {"project": "synthetic proj"},
        opp("c02", 10, "eligible"), tally("c02", 10, 2, {"outranked": 1}, 1, **picked_a),
        said("c02", 10, "AAAA", "changed_basis", "basis_replaced", 113),
        cooled, tally("c03", 60, 2, {"repeat": 1, "cooldown_time": 1}),
        opp("c04", 120, "skipped", "cooldown_time"), tally("c04", 120, 2, {"repeat": 1, "cooldown_time": 1}),
        opp("c05", 130, "skipped", "subagent"),
        scan("c06", 1000, "empty", 80),
        opp("c07", 2000, "skipped", "debug"), tally("c07", 2000, 2, {"repeat": 1, "debug": 1}),
        rated(2100, "AAAA", "irrelevant"), rated(2200, "AAAA", "helpful"),
        {"ts": T + 2500, "session_id": "synthetic-s1", "action": "gate", "status": "warn"},
        scan("c08", 3000, "timeout", 801, **s2),
        opp("c09", 3010, "skipped", "open_failure", **s2), tally("c09", 3010, 2, {"repeat": 1, "open_failure": 1}, **s2),
        opp("c10", 4000, "eligible", **s2), tally("c10", 4000, 2, {"repeat": 1}, 1, **picked_b, **s2), notice_b,
        {"ts": T + 4100, "session_id": "synthetic-s3", "action": "cognition_opportunity", "v": 1, "cid": "c11",
         "decision": "skipped", "reason": "invalid_mode"},
        rated(4200, "BBBB", "dismissed"), rated(4300, "BBBB", "dismissed"), rated(4400, "ZZZZ", "wrong"),
        scan("c12", 5000, "error", 5, **s2), scan("c13", 5100, "bad", 12, **s2),
        scan("c14", 6000, "ok", 200, 1, producers={"changed_basis": 1}, **s2),
        opp("c14", 6000, "eligible", channel="wake", **s2), tally("c14", 6000, 1, {}, 1, **picked_c, **s2),
        said("c14", 6000, "CCCC", "changed_basis", "basis_expired", 100, channel="wake", **s2),
        opp("c15", 6100, "skipped", "no_candidates", **s2),
        scan("c16", 6200, "ok", None, 1, producers={"changed_basis": 1}, **s2),
        notice_b, cooled,
        {**opp("c90", 6300, "eligible"), "v": 2}, {**ev("future_thing", "c91", 6300), "v": 3},
        ev("mystery", "c92", 6300),
        {k: v for k, v in scan("c17", 0, "ok", 9, 1).items() if k != "ts"},
    ]


def write(root: Path, records, tail="") -> Path:
    path = root / EVENTS
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records) + tail).encode("utf-8"))
    return path


@pytest.fixture
def week(tmp_path):
    (tmp_path / ".git").mkdir()
    return write(tmp_path, synthetic_week(), tail="not json\n\n[1, 2]\n")


def report(path, **kw):
    return ops.report(path, since=kw.pop("since", WEEK), now=kw.pop("now", NOW), **kw)


def test_reach_counts_every_opportunity_once_and_says_why_each_was_silent(week):
    reach = report(week)["reach"]
    assert (reach["opportunities"], reach["eligible"], reach["skipped"], reach["undecided"]) == (9, 2, 7, 0)
    assert reach["opportunities"] == reach["eligible"] + reach["skipped"] + reach["undecided"]
    assert reach["skipped_by_reason"] == {"cooldown_time": 2, "subagent": 1, "debug": 1, "open_failure": 1,
                                          "invalid_mode": 1, "no_candidates": 1}
    assert sum(reach["skipped_by_reason"].values()) == reach["skipped"]
    assert (reach["main_prompts"], reach["eligible_share"]) == (7, 0.2857)
    assert reach["wake"] == {"opportunities": 1, "eligible": 1, "skipped_by_reason": {}}


def test_scans_by_status_sum_to_the_attempts(week):
    reach = report(week)["reach"]
    assert reach["scans"] == 7 == sum(reach["scans_by_status"].values())
    assert reach["scans_by_status"] == {"ok": 3, "empty": 1, "timeout": 1, "error": 1, "bad": 1}
    assert (reach["scans_successful"], reach["scans_with_candidates"], reach["with_candidates_share"]) == (4, 3, 0.75)


def test_every_candidate_has_one_terminal_decision(week):
    cands = report(week)["candidates"]
    assert (cands["evaluated"], cands["selected"], cands["rejected"], cands["unreconciled"]) == (13, 3, 10, 0)
    assert cands["rejected_by_reason"] == {"repeat": 5, "cooldown_time": 2, "outranked": 1, "debug": 1, "open_failure": 1}
    assert cands["evaluated"] == cands["selected"] + sum(cands["rejected_by_reason"].values())


def test_notices_are_the_notice_events_with_volume_per_prompt_and_per_session(week):
    rep = report(week)
    vol = rep["interruption"]
    assert vol["notices"] == 3 == rep["candidates"]["selected"]
    assert (vol["per_100_prompts"], vol["sessions"], vol["per_session"], vol["median_gap_seconds"]) == (42.86, 2, 1.5, 2995.0)
    assert vol["by_producer"] == {"changed_basis": 2, "exploration": 1}
    assert vol["by_fact_type"] == {"changed_basis/basis_replaced": 1, "exploration/new_link": 1, "changed_basis/basis_expired": 1}
    assert vol["by_channel"] == {"context": 2, "wake": 1}
    assert rep["checks"] == {"opportunities_add_up": True, "scans_add_up": True, "candidates_add_up": True,
                             "notices_match_selected": True, "notices_match_eligible": True}


def test_reliability_is_over_attempted_scans_and_cost_names_its_estimator(week):
    rep = report(week)
    assert rep["reliability"] == {"attempts": 7, "timeouts": 1, "timeout_share": 0.1429, "errors": 1, "error_share": 0.1429,
                                  "bad_answers": 1, "bad_share": 0.1429, "other": 0}
    assert rep["cost"] == {"scans_timed": 6, "scan_ms_p50": 80, "scan_ms_p95": 801, "scan_ms_max": 801,
                           "emitted_bytes": 300, "approx_tokens": 75, "token_estimator": "bytes/4"}


def test_a_later_label_replaces_the_earlier_one_and_events_are_counted_apart_from_rated_notices(week):
    fb = report(week)["feedback"]
    assert fb == {"events": 5, "rated": 2, "by_label": {"helpful": 1, "dismissed": 1}, "rated_share": 0.6667,
                  "helpful_share": 0.5, "other_notices": 1}


def test_duplicates_other_versions_and_broken_records_are_counted_as_skipped_not_fatal(week):
    rep = report(week)
    assert rep["version"] == 1 and rep["empty"] is False
    assert rep["events"]["skipped"] == {"version": 2, "no_timestamp": 1, "duplicate": 2, "unknown_action": 1, "before_window": 1}
    assert (rep["events"]["read"], rep["events"]["counted"], rep["events"]["sessions"]) == (39, 32, 3)
    assert rep["window"] == {"since_seconds": WEEK, "from": NOW - WEEK, "to": NOW}


def test_a_record_holding_a_unicode_line_separator_is_still_counted(week):
    assert " ".encode("utf-8") in week.read_bytes()
    assert report(week)["cost"]["scan_ms_p50"] == 80 and report(week)["reach"]["scans_by_status"]["ok"] == 3


def test_the_window_moves_what_is_counted(week):
    assert report(week, since=30 * 86400.0)["reach"]["opportunities"] == 10
    late = report(week, since=1500.0)
    assert late["reach"]["scans"] == 2 and late["interruption"]["notices"] == 1 and late["interruption"]["median_gap_seconds"] is None


def test_one_producer_can_be_looked_at_alone_and_what_cannot_be_split_says_so(week):
    rep = report(week, producer="exploration")
    assert rep["producer"] == "exploration"
    assert (rep["interruption"]["notices"], rep["interruption"]["by_channel"]) == (1, {"context": 1})
    assert (rep["candidates"]["selected"], rep["candidates"]["rejected_by_reason"], rep["candidates"]["evaluated"]) == (1, None, None)
    assert "rejected_by_reason" in rep["unavailable"]
    assert rep["reach"]["scans_with_candidates"] == 1 and rep["reach"]["opportunities"] == 9
    assert rep["feedback"]["by_label"] == {"dismissed": 1} and rep["feedback"]["rated"] == 1
    assert rep["cost"]["emitted_bytes"] == 87 and rep["checks"]["notices_match_eligible"] is None


def test_zero_denominators_are_unavailable_never_a_zero_rate(tmp_path):
    path = write(tmp_path, [opp("c1", 0, "skipped", "subagent"), rated(5, "AAAA", "helpful")])
    rep = report(path)
    assert rep["reach"]["main_prompts"] == 0 and rep["reach"]["eligible_share"] is None
    assert rep["reach"]["with_candidates_share"] is None and rep["interruption"]["per_100_prompts"] is None
    assert rep["interruption"]["per_session"] is None and rep["interruption"]["median_gap_seconds"] is None
    assert rep["reliability"]["timeout_share"] is None and rep["cost"]["scan_ms_p50"] is None
    assert rep["feedback"]["rated_share"] is None and rep["feedback"]["helpful_share"] is None
    text = ops.format_report(rep)
    assert "unavailable" in text and "0%" not in text and "0.0%" not in text


def test_a_partial_session_fails_its_check_instead_of_being_smoothed_over(tmp_path):
    cut = [said("c1", 0, "AAAA", "changed_basis", "basis_replaced", 100), opp("c2", 50, "eligible"),
           tally("c3", 60, 3, {"repeat": 1}), scan("c4", 70, "ok", 10, 1), {**opp("c5", 80, "eligible"), "decision": "later"}]
    rep = report(write(tmp_path, cut))
    assert rep["checks"]["notices_match_selected"] is False and rep["checks"]["candidates_add_up"] is False
    assert rep["candidates"]["unreconciled"] == 1 and rep["reach"]["undecided"] == 1
    assert rep["checks"]["opportunities_add_up"] is False and rep["checks"]["scans_add_up"] is True
    assert "does not add up" in ops.format_report(rep)


@pytest.mark.gauntlet("nothing-and-failed-return-the-same-value", site="src/mcm_engine/cognition_ops.py:read_events:except")
def test_no_events_is_said_plainly_and_an_events_file_that_cannot_be_read_is_an_error(tmp_path):
    (tmp_path / "blocked" / ".git").mkdir(parents=True)
    (tmp_path / "blocked" / EVENTS).mkdir(parents=True)
    with pytest.raises(OSError):
        report(tmp_path / "blocked" / EVENTS)
    p = _cli("report", "--cwd", str(tmp_path / "blocked"))
    assert p.returncode == 2 and "cannot read" in p.stderr and "Traceback" not in p.stderr and p.stdout == ""
    for path in (tmp_path / EVENTS, write(tmp_path, [{"ts": T, "action": "gate"}]), write(tmp_path, [])):
        rep = report(path)
        assert rep["empty"] is True and rep["interruption"]["notices"] == 0 and rep["reach"]["eligible_share"] is None
        text = ops.format_report(rep)
        assert "no cognition events" in text and "MCM_COGNITION=live" in text and str(path) in text


def _leaves(node, path=()):
    if isinstance(node, dict):
        for k, v in node.items():
            yield from _leaves(v, path + (k,))
    else:
        yield path, node


def _changed(value):
    if isinstance(value, bool):
        return not value
    if isinstance(value, (int, float)):
        return value + 1234567
    return str(value) + "-changed"


@pytest.mark.parametrize("producer", ["", "exploration"])
def test_the_human_report_shows_every_number_the_json_holds(week, producer):
    rep = report(week, producer=producer)
    text = ops.format_report(rep)
    assert "estimate" in text and "last 7d" in text
    hidden = []
    for path, value in _leaves(rep):
        if value is None:
            continue
        other = copy.deepcopy(rep)
        node = other
        for key in path[:-1]:
            node = node[key]
        node[path[-1]] = _changed(value)
        if ops.format_report(other) == text:
            hidden.append(".".join(path))
    assert hidden == []


def test_the_human_report_prints_the_same_figures_as_the_json(week):
    text = ops.format_report(report(week))
    for figure in ("7 main prompts", "2 of 7 (28.6%)", "cooldown_time 2", "3 of 4 (75.0%)", "42.86 per 100 main prompts",
                   "1.5 per session", "1 of 7 (14.3%)", "p50 80 ms", "p95 801 ms", "300 bytes", "about 75 tokens",
                   "2 of 3 (66.7%)", "1 of 2 (50.0%)", "repeat 5"):
        assert figure in text, figure


@pytest.mark.parametrize("text,seconds", [("7d", WEEK), ("36h", 36 * 3600.0), ("90m", 5400.0), ("2w", 2 * WEEK)])
def test_since_reads_minutes_hours_days_and_weeks(text, seconds):
    assert ops.parse_since(text) == seconds


@pytest.mark.parametrize("text", ["", "7", "d", "-1d", "7 days", "0d", "1y"])
def test_since_refuses_anything_else(text):
    with pytest.raises(ValueError):
        ops.parse_since(text)


def _cli(*args, cwd=REPO):
    return subprocess.run([sys.executable, "-m", "mcm_engine.cli", "cognition", *args], capture_output=True, text=True,
                          encoding="utf-8", cwd=str(cwd))


def test_cli_report_reads_the_project_of_the_directory_given(week):
    root = week.parent.parent
    (root / "src" / "deep").mkdir(parents=True)
    p = _cli("report", "--since", "9999d", "--cwd", str(root / "src" / "deep"), "--json")
    assert p.returncode == 0, p.stderr
    rep = json.loads(p.stdout)
    assert rep["version"] == 1 and rep["reach"]["opportunities"] == 10 and rep["interruption"]["notices"] == 3
    assert Path(rep["events_file"]) == week.resolve()
    human = _cli("report", "--since", "9999d", "--cwd", str(root))
    assert human.returncode == 0 and "3 notices" in human.stdout and " " not in human.stdout
    one = json.loads(_cli("report", "--since", "9999d", "--cwd", str(root), "--producer", "changed_basis", "--json").stdout)
    assert one["interruption"]["notices"] == 2


def test_cli_report_with_nothing_to_read_exits_0_and_bad_arguments_exit_2(tmp_path):
    (tmp_path / ".git").mkdir()
    p = _cli("report", "--cwd", str(tmp_path))
    assert p.returncode == 0 and "no cognition events" in p.stdout and "last 7d" in p.stdout
    assert json.loads(_cli("report", "--cwd", str(tmp_path), "--json").stdout)["empty"] is True
    bad = _cli("report", "--cwd", str(tmp_path), "--since", "soon")
    assert bad.returncode == 2 and "Traceback" not in bad.stderr
    assert _cli("report", "--cwd", str(tmp_path), "--producer", "nonsense").returncode == 2
    assert not (tmp_path / ".claude").exists()
