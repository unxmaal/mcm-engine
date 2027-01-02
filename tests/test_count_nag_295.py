"""#295: the count nag (STOP at 8 calls, reminder every 8) is retired unless MCM_COUNT_NAG=1."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from mcm_engine.eval import hook_outcomes as ho
from mcm_engine.eval import paired
from mcm_engine.hooks import mcp_enforcement as me

REPO = Path(__file__).resolve().parents[1]
CASES = REPO / "tests" / "hook_contract" / "cases"


def _run(n, tool, monkeypatch, nag=None):
    if nag is None:
        monkeypatch.delenv("MCM_COUNT_NAG", raising=False)
    else:
        monkeypatch.setenv("MCM_COUNT_NAG", nag)
    state, out = {}, []
    for _ in range(n):
        out.append(me._decide(tool, state)[1])
    return state, out


def test_by_default_no_number_of_calls_brings_a_nag(monkeypatch):
    state, out = _run(40, "Bash", monkeypatch)
    assert out == [""] * 40
    assert state["builtin_calls"] == 40 and not state.get("warn_emitted")


@pytest.mark.parametrize("value", ["0", "", "true", "yes", " 1"])
def test_only_the_value_1_turns_the_nag_back_on(monkeypatch, value):
    assert _run(16, "Bash", monkeypatch, nag=value)[1] == [""] * 16


def test_the_switch_restores_stop_at_eight_and_a_reminder_every_eight(monkeypatch):
    state, out = _run(24, "Bash", monkeypatch, nag="1")
    assert out[7].startswith("[mcm-engine] No look-first MCP read yet: 8 ") and out[15].startswith("[mcm-engine] reminder:")
    assert out[23].startswith("[mcm-engine] reminder:") and [i for i, m in enumerate(out) if m] == [7, 15, 23]
    assert state["warn_emitted"] is True


def test_the_ask_at_twenty_edits_stays_with_the_nag_retired(monkeypatch):
    state, out = _run(22, "Edit", monkeypatch)
    assert out[:19] == [""] * 19
    assert out[19].startswith("[mcm-engine] CONSULTATION GAP recorded")
    assert out[20].startswith("[mcm-engine] consultation gap:") and out[21].startswith("[mcm-engine] consultation gap:")
    assert state["mutator_calls"] == 22


def test_the_interval_arm_of_the_paired_eval_keeps_the_nag_and_the_product_arms_do_not():
    def cmd(arm):
        return paired.arm_settings(arm, "/x/mcm-engine", "http://kb/mcp")["hooks"]["PreToolUse"][0]["hooks"][0]["command"]

    assert "MCM_COUNT_NAG=1" in cmd("B")
    assert "MCM_COUNT_NAG" not in cmd("C") and "MCM_COUNT_NAG" not in cmd("D")


def _cases():
    return {p.stem: json.loads(p.read_text(encoding="utf-8")) for p in sorted(CASES.glob("*.json"))}


def _nags(case):
    text = json.dumps(case)
    return "[mcm-engine] No look-first MCP read yet:" in text or "[mcm-engine] reminder:" in text


def test_every_case_that_expects_the_nag_asks_for_it_and_the_old_path_keeps_its_cover():
    cases = _cases()
    wants = {n for n, c in cases.items() if _nags(c)}
    assert len(wants) >= 30
    for name in wants:
        env = {**(cases[name].get("env") or {})}
        for step in cases[name]["steps"]:
            env.update(step.get("env") or {})
        assert env.get("MCM_COUNT_NAG") == "1", name


def test_new_cases_pin_the_default_at_eight_sixteen_and_twenty_edits():
    cases = _cases()
    new = {n: c for n, c in cases.items() if n.startswith("nag-retired-")}
    assert len(new) >= 6
    for name, case in new.items():
        assert not _nags(case) and "MCM_COUNT_NAG" not in json.dumps(case), name
    assert any(len(c["steps"]) >= 16 for c in new.values())
    assert any("CONSULTATION GAP recorded" in json.dumps(c) for c in new.values())
    assert any("consequential op on" in json.dumps(c) for c in new.values())
    assert any("Lessons matching this action" in json.dumps(c) for c in new.values())


def _ctx(tid, text):
    return {"type": "attachment", "attachment": {"type": "hook_additional_context", "content": [text],
                                                 "toolUseID": tid, "hookEvent": "PreToolUse"}}


def test_the_ledger_tells_count_nags_from_risk_nags():
    use = lambda tid: {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": tid, "name": "Bash", "input": {}}]}}
    rows = ho.label_records([
        use("t1"), _ctx("t1", "[mcm-engine] STOP. Project contract requires a knowledge-base search."),
        use("t2"), _ctx("t2", "[mcm-engine] reminder: still no look-first MCP read (16 built-in calls)."),
        use("t3"), _ctx("t3", "[mcm-engine] consequential op on 'rm' with no look-first read on that topic."),
        use("t4"), _ctx("t4", "[mcm-engine] Lessons matching this action (verify relevance):\n- RULE #1: x")])
    assert [r.get("sub") for r in rows] == ["count", "count", "risk", None]
    rep = ho.summarize(rows)
    assert rep["gate_subs"] == {"count": 2, "risk": 1}
    text = ho.format_report(rep)
    assert "count nags 2 of 3 gate messages (67%)" in text
    assert "gate_subs" in ho.summarize([]) and "count nags" not in ho.format_report(ho.summarize([]))


PAIR = ["pre-warn-at-eight", "nag-retired-warn-at-eight", "pre-gap-asks-at-twenty-then-short",
        "nag-retired-gap-asks-at-twenty-then-short"]


@pytest.mark.gauntlet("each-half-verified-against-its-own-spec-the-seam-against-nothing", site="env:MCM_COUNT_NAG")
def test_the_python_hook_and_the_go_hook_read_the_switch_the_same_way(tmp_path):
    import os
    import shutil
    import subprocess
    import sys

    from mcm_engine.eval import hook_contract as hc

    py = hc.run(CASES, [sys.executable, "-m", "mcm_engine.cli"], only=PAIR)
    assert {r.name: r.diffs[:2] for r in py if not r.ok} == {} and len(py) == 4
    go = shutil.which("go")
    if not go:
        pytest.skip("no go toolchain")
    out = tmp_path / ("mcm-hook.exe" if os.name == "nt" else "mcm-hook")
    p = subprocess.run([go, "build", "-o", str(out), "."], cwd=str(REPO / "hook"), capture_output=True, text=True,
                       encoding="utf-8", env={**os.environ, "CGO_ENABLED": "0"})
    assert p.returncode == 0, p.stderr
    got = hc.run(CASES, [str(out)], only=PAIR)
    assert {r.name: r.diffs[:2] for r in got if not r.ok} == {} and len(got) == 4
