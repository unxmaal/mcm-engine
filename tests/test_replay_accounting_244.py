"""Issue #244: the replay harnesses count what they claim to count.

Each headline number carries the share it leaves out, like-for-like input
scores 1.0, and only this server's calls are read."""
from __future__ import annotations

import json

import pytest

from mcm_engine.backends import ErrorRow, KnowledgeRow, NegativeRow, RuleRow
from mcm_engine.cli import main as cli_main
from mcm_engine.eval.replay import (
    Combined,
    FixedInterval,
    RiskBased,
    TraceEvent,
    evaluate_sessions,
    score_policy,
    score_sessions,
    should_retrieve,
)
from mcm_engine.eval.trace_transcript import load_transcript
from mcm_engine.replay_queries import (
    _point_read,
    extract,
    format_report,
    kind_bytes,
    open_context,
    replay,
    wire_bytes,
)
from mcm_engine.tools.corpus import register_corpus_tools
from mcm_engine.tools.knowledge import register_knowledge_tools
from mcm_engine.tools.rules import register_rules_tools
from mcm_engine.tools.search import register_search_tools
from mcm_engine.tracker import NUDGE_DIVIDER, NudgeConfig, SessionTracker, strip_nudge

SERVER = "mcp__mcm-engine__"


class _Mcp:
    def __init__(self):
        self.tools = {}

    def tool(self):
        def deco(fn):
            self.tools[fn.__name__] = fn
            return fn
        return deco


def _use(i, name, args):
    return {"type": "assistant", "message": {"role": "assistant", "content": [
        {"type": "tool_use", "id": f"t{i}", "name": name, "input": args}]}}


def _result(i, text, *, error=False, envelope=True):
    content = json.dumps({"result": text}) if envelope else text
    return {"type": "user", "message": {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": f"t{i}", "content": content, "is_error": error}]}}


def _write(path, records):
    path.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")
    return path


def _seed(storage):
    for i in range(6):
        storage.insert_knowledge(KnowledgeRow(
            id=0, topic=f"mahjong timer {i}", summary=f"turn clock {i}",
            detail="(a line in parentheses)\n--- a divider ---\nbody", tags="mj"))
    storage.insert_negative(NegativeRow(id=0, category="measurement", what_failed="mahjong sets",
                                        why_failed="zebra", correct_approach="rank"))
    storage.insert_error(ErrorRow(id=0, pattern="mahjong database is locked", context="wal",
                                  root_cause="giraffe contention", fix="retry"))
    storage.insert_rule(RuleRow(id=0, title="mahjong nudge rule", keywords="nudge",
                                content="# body", description="d", file_path="rules/x.md"))


def _server(tmp_path):
    """A store with the real tools registered on it, counters frozen so a
    recorded answer and its replay read the same rows."""
    ctx = open_context(str(tmp_path / "k.db"))
    _seed(ctx.storage)
    ctx.counters.increment = lambda *a, **k: None
    mcp = _Mcp()
    tracker = SessionTracker(NudgeConfig(nudge_escalation_threshold=10_000))
    search_all = register_search_tools(mcp, ctx, tracker, [], "")
    register_knowledge_tools(mcp, ctx, tracker, "", search_all)
    register_corpus_tools(mcp, ctx, tracker)
    register_rules_tools(mcp, ctx, tracker, "")
    return ctx, mcp.tools


# ---- bytes: a build fed its own output scores 1.0 ---------------------------

SEARCHES = [
    {"query": "mahjong"},
    {"query": "mahjong", "detail": "full"},
    {"query": "mahjong", "scope": "knowledge", "limit": 3},
    {"query": "zzqqnothing"},
    {"query": "four words match nothing"},
]
# report_error stores a row on every call, so each error text is used once and
# shares no word with another call or with a search: the rows a call matched
# when it was recorded are then the rows it matches in the replay.
ERRORS = [
    {"error_text": "giraffe contention"},
    {"error_text": "walrus overflowed", "context": "ctx"},
    {"error_text": "pelican refused"},
    {"error_text": "!!"},
]


def _recorded_transcript(tmp_path, tools, *, repeat=8):
    calls = [("report_error", a) for a in ERRORS] + [("search", a) for a in SEARCHES] * repeat
    records, answers = [], []
    for i, (name, args) in enumerate(calls):
        text = tools[name](**args)
        records += [_use(i, SERVER + name, args), _result(i, text)]
        answers.append(text)
    return _write(tmp_path / "own.jsonl", records), answers


def test_a_build_replaying_its_own_output_scores_one(tmp_path, monkeypatch):
    monkeypatch.setenv("MCM_ENTRY_MODEL", "legacy")
    ctx, tools = _server(tmp_path)
    path, answers = _recorded_transcript(tmp_path, tools)
    assert any(NUDGE_DIVIDER in a for a in answers), "no recorded answer carries a nudge"
    for part in ("--- Matching knowledge ---", "No matching knowledge found.",
                 "Could not extract search keywords", "No results for 'zzqqnothing'.",
                 "Retry with 1-3 core keywords", "(summary view", "(errors shown whole"):
        assert any(part in a for a in answers), part
    ex = extract([path])
    # report_error stored rows while recording; the replay must see the same
    # matches, which holds because each call's own row was there when it searched
    report = replay(ctx, ex.queries, store="k.db", extraction=ex)
    for tool in ("search", "report_error"):
        s = report.sizes[tool]
        assert s["unpaired"] == 0
        assert s["legacy"]["total"] == s["recorded"]["total"], tool
        assert s["legacy_ratio"] == 1.0, tool
    # query by query, not only in total
    monkeypatch.setenv("MCM_ENTRY_MODEL", "legacy")
    from mcm_engine.replay_queries import _ranked_ids
    for q in ex.queries:
        _, text = _ranked_ids(ctx, q, "")
        assert text == q.recorded_text, q.args


def test_recorded_bytes_leave_the_nudge_out(tmp_path):
    body = "[RULE #1] x\n\n(summary view)"
    path = _write(tmp_path / "t.jsonl", [
        _use(0, SERVER + "search", {"query": "x"}),
        _result(0, body + NUDGE_DIVIDER + "CHECKPOINT: 30 tool calls since last checkpoint."),
        _use(1, SERVER + "search", {"query": "y"}),
        _result(1, body, envelope=False),
    ])
    q0, q1 = extract([path]).queries
    assert q0.recorded_bytes == q1.recorded_bytes == wire_bytes(body)
    assert q0.recorded_raw_bytes > q0.recorded_bytes
    assert q1.recorded_raw_bytes == q1.recorded_bytes


def test_strip_nudge_knows_every_nudge_the_tracker_makes():
    cfg = NudgeConfig(rules_check_interval=4)
    t = SessionTracker(cfg)
    seen = set()
    for i in range(400):
        t.record_call("search", topic="same")
        nudge = t.get_nudge("same")
        if nudge:
            assert strip_nudge("answer" + NUDGE_DIVIDER + nudge) == "answer", nudge
            seen.update(t.pending_nudges)
    assert {"mandatory_stop", "checkpoint", "store_reminder", "hyper_focus", "rules_check",
            "periodic:link_knowledge", "periodic:add_negative"} <= seen
    body = "a rule body" + NUDGE_DIVIDER + "with its own divider"
    assert strip_nudge(body) == body


def test_kind_bytes_of_a_full_detail_answer_go_to_the_kinds(tmp_path, monkeypatch):
    monkeypatch.setenv("MCM_ENTRY_MODEL", "legacy")
    ctx, tools = _server(tmp_path)
    path = _write(tmp_path / "t.jsonl", [
        _use(0, SERVER + "search", {"query": "mahjong", "detail": "full"})])
    report = replay(ctx, extract([path]).queries, store="k.db")
    by_kind = report.sizes["search"]["legacy"]["by_kind"]
    text = tools["search"](query="mahjong", detail="full")
    assert "(a line in parentheses)" in text
    assert sum(by_kind.values()) == len(strip_nudge(text).encode())
    assert by_kind["knowledge"] > 0.5 * sum(by_kind.values())
    assert by_kind.get("other", 0) < 0.1 * sum(by_kind.values())
    assert kind_bytes("x", {}) == {"other": 1}


# ---- agreement: empty and missing are counted, not scored ---------------------

def test_empty_on_both_sides_is_not_agreement(tmp_path):
    ctx, _ = _server(tmp_path)
    ctx.storage.update_entry("knowledge", 1, title="zebra only on the unified side")
    records = [_use(0, SERVER + "search", {"query": "zebra", "scope": "knowledge"})]
    records += [_use(i, SERVER + "search", {"query": f"zzqq{i}"}) for i in range(1, 10)]
    ex = extract([_write(tmp_path / "t.jsonl", records)])
    report = replay(ctx, ex.queries, store="k.db", extraction=ex)
    agg = report.agreement["search"]
    assert (agg["scored"], agg["empty_both"]) == (1, 9)
    assert agg["empty_both_share"] == 0.9
    assert agg["agree"] == 0.0 and agg["mean_jaccard"] == 0.0
    printed = format_report(report)
    assert "agree=0.000 over 1 scored; empty_both=9 (90.0%) not scored" in printed


def test_nothing_scored_prints_no_number(tmp_path):
    ctx, _ = _server(tmp_path)
    ex = extract([_write(tmp_path / "t.jsonl", [
        _use(0, SERVER + "search", {"query": "zzqq"}),
        _use(1, SERVER + "get_entry", {"entity_type": "rule", "entry_id": 999})])])
    report = replay(ctx, ex.queries, store="k.db")
    assert report.agreement["search"]["agree"] is None
    assert report.agreement["get_entry"]["agree"] is None
    assert report.agreement["get_entry"]["missing_both"] == 1
    printed = format_report(report)
    assert "agree=n/a over 0 scored" in printed
    assert "missing_both=1 (100.0%) not scored" in printed


def test_point_reads_are_what_the_server_serves(tmp_path, monkeypatch):
    ctx, tools = _server(tmp_path)
    calls = [("get_entry", {"entity_type": "knowledge", "entry_id": 1}),
             ("get_entry", {"entity_type": "error", "entry_id": 1}),
             ("read_rule", {"file_path": "rules/x.md"})]
    path = _write(tmp_path / "t.jsonl", [_use(i, SERVER + n, a) for i, (n, a) in enumerate(calls)])
    queries = extract([path]).queries
    for model in ("legacy", "unified"):
        monkeypatch.setenv("MCM_ENTRY_MODEL", model)
        for q, (name, args) in zip(queries, calls):
            assert _point_read(ctx, q) == strip_nudge(tools[name](**args)), (model, name)
    monkeypatch.delenv("MCM_ENTRY_MODEL")
    ctx.storage.update_entry("knowledge", 1, title="drifted")
    report = replay(ctx, queries, store="k.db")
    ge = report.agreement["get_entry"]
    assert ge["agree"] == 0.5 and ge["entries_projection_equal"] == 0.5
    assert [d["args"] for d in report.disagreements] == [calls[0][1]]


# ---- extraction: this server only, each call once -----------------------------

def test_only_this_servers_tools_are_counted(tmp_path):
    path = _write(tmp_path / "t.jsonl", [
        _use(0, SERVER + "search", {"query": "a"}),
        _use(1, "mcp__claude_ai_Spotify__search", {"query": "b"}),
        _use(2, "mcp__other__get_entry", {"entity_type": "rule", "entry_id": 1}),
        _use(3, "search", {"query": "c"}),
        _use(4, "mcp__mcm-knowledge__report_error", {"error_text": "d"}),
        _use(5, "mcp__claude_ai_Spotify__get_currently_playing", {}),
    ])
    ex = extract([path])
    assert [(q.tool, q.args) for q in ex.queries] == [
        ("search", {"query": "a"}), ("report_error", {"error_text": "d"})]
    assert ex.other_servers == 2
    assert [q.args for q in extract([path], server="Spotify").queries] == [{"query": "b"}]


def test_a_session_in_two_files_is_counted_once(tmp_path):
    records = [_use(i, SERVER + "search", {"query": f"q{i}"}) for i in range(5)]
    a = _write(tmp_path / "a.jsonl", records)
    b = _write(tmp_path / "b.jsonl", records + [_use(9, SERVER + "search", {"query": "new"})])
    ex = extract([a, b, tmp_path / "missing.jsonl"])
    assert len(ex.queries) == 6 and ex.duplicates == 5
    assert ex.unreadable == [str(tmp_path / "missing.jsonl")]


def test_cli_prints_what_was_left_out(tmp_path, capsys, monkeypatch):
    ctx, _ = _server(tmp_path)
    records = [_use(0, SERVER + "search", {"query": "mahjong"}),
               _use(1, SERVER + "search", {"query": "zzqq"}),
               _use(2, "mcp__claude_ai_Spotify__search", {"query": "mahjong"})]
    a = _write(tmp_path / "a.jsonl", records)
    b = _write(tmp_path / "b.jsonl", records)
    out = tmp_path / "r.json"
    monkeypatch.setattr("sys.argv", ["mcm-engine", "replay-queries", str(a), str(b),
                                     "--store", str(tmp_path / "k.db"), "--out", str(out)])
    cli_main()
    printed = capsys.readouterr().out
    assert "duplicates dropped=2  other servers skipped=2" in printed
    assert "over 1 scored; empty_both=1 (50.0%) not scored" in printed
    assert json.loads(out.read_text())["extraction"]["duplicates"] == 2


# ---- replay-eval ----------------------------------------------------------------

def _ev(seq, **kw):
    return TraceEvent(seq=seq, tool=kw.pop("tool", "Edit"), **kw)


def test_unlabeled_events_and_the_fires_on_them_are_reported():
    # what a transcript gives: consequential ops that did not fail, no oracle
    trace = [_ev(i, consequential=True, topic=f"file{i}") for i in range(20)]
    risk = score_policy(trace, RiskBased())
    assert (risk.fp, risk.fires, risk.fires_unlabeled, risk.unlabeled) == (0, 20, 20, 20)
    assert risk.as_dict()["unlabeled_share"] == 1.0
    fixed = score_policy(trace, FixedInterval(8))
    assert (fixed.fp, fixed.fires_unlabeled) == (0, 2)


def test_a_looked_up_topic_is_not_a_miss():
    assert should_retrieve(_ev(0, consequential=True, led_to_failure=True)) is True
    assert should_retrieve(_ev(0, consequential=True, led_to_failure=True), True) is False
    trace = [_ev(0, tool="mcp__mcm-engine__search", looked_up=True, topic="store"),
             _ev(1, consequential=True, topic="store", led_to_failure=True)]
    for policy in (FixedInterval(8), RiskBased(), Combined(8)):
        sc = score_policy(trace, policy)
        assert (sc.fn, sc.labeled_positive) == (0, 0), policy.name


def test_a_policy_that_retrieved_is_not_charged_a_miss():
    trace = [_ev(0, consequential=True, topic="store"),
             _ev(1, consequential=True, topic="store", led_to_failure=True)]
    risk = score_policy(trace, RiskBased())
    assert (risk.tp, risk.fn, risk.covered_earlier) == (1, 0, 1)
    never = score_policy(trace, FixedInterval(8))
    assert (never.tp, never.fn) == (0, 1)


def test_each_session_starts_the_policy_afresh():
    a = [_ev(i) for i in range(7)]
    b = [_ev(0, consequential=True, topic="x", led_to_failure=True)]
    apart = score_sessions([a, b], FixedInterval(8))
    joined = score_policy(a + b, FixedInterval(8))
    assert (apart.fires, apart.fn) == (0, 1)
    assert (joined.fires, joined.tp) == (1, 1)
    assert [s.events for s in evaluate_sessions([a, b], [RiskBased()])] == [8]


def test_the_interval_counts_what_the_live_hook_counts(tmp_path):
    reads = [_use(i, "Read", {"file_path": f"/x/{i}.py"}) for i in range(30)]
    bash = [_use(100 + i, "Bash", {"command": "ls"}) for i in range(8)]
    reset = [_use(200, "mcp__mcm-engine__session_start", {})]
    more = [_use(300 + i, "Bash", {"command": "ls"}) for i in range(7)]
    trace = load_transcript(_write(tmp_path / "t.jsonl", reads + bash + reset + more))
    assert [e.counted for e in trace[:30]] == [False] * 30
    assert trace[38].resets_interval and not trace[38].looked_up
    p = FixedInterval(8)
    p.reset()
    fires = [i for i, e in enumerate(trace) if p.step(e)]
    assert fires == [37]   # the 8th Bash; the reads never count, the reset holds off the rest


def test_replay_eval_cli_reports_sessions_shares_and_drops_duplicates(tmp_path, capsys, monkeypatch):
    records = [_use(i, "Edit", {"file_path": f"/x/f{i}.py", "old_string": "a", "new_string": "b"})
               for i in range(10)]
    records += [_result(3, "boom", error=True)]
    a = _write(tmp_path / "a.jsonl", records)
    b = _write(tmp_path / "b.jsonl", records)
    monkeypatch.setattr("sys.argv", ["mcm-engine", "replay-eval", str(a), str(b)])
    cli_main()
    report = json.loads(capsys.readouterr().out)
    assert (report["sessions"], report["events"], report["failures"]) == (2, 10, 1)
    assert report["consequential_unlabeled"] == 9 and report["unlabeled_share"] == 0.9
    risk = next(p for p in report["policies"] if p["policy"] == "risk-based")
    assert (risk["fp"], risk["fires_unlabeled"], risk["unlabeled"]) == (0, 9, 9)
