"""#301 part C: `cognition feedback` records what the operator said about a notice, and a dismissal silences it."""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

from mcm_engine import cognition_ops as ops

from .test_cognition_report_301 import EVENTS, FP, T, _cli, said, write
from .test_hook_prepared_297 import GO, REPO, _project, _run, binary, needs_go  # noqa: F401

LEDGER = ".claude/mcm-cognition.json"
SCAN = ".claude/mcm-picture/cognition.json"


@pytest.fixture
def proj(tmp_path):
    root = _project(tmp_path, "p")
    write(root, [{"ts": T, "action": "gate", "status": "warn", "note": "kept whole"},
                 said("c1", 10, "AAAA", "changed_basis", "basis_replaced", 113),
                 said("c2", 20, "BBBB", "exploration", "new_link", 87)])
    return root


def events(root: Path, action="cognition_feedback") -> list[dict]:
    return [e for e in ops.read_events(root / EVENTS) if e.get("action") == action]


def feedback(root, *args):
    return _cli("feedback", *args, "--cwd", str(root))


def test_a_label_is_appended_with_the_notice_and_the_time_and_nothing_else_moves(proj):
    before = (proj / EVENTS).read_bytes()
    t0 = time.time()
    p = feedback(proj, "AAAA", "helpful")
    assert p.returncode == 0 and "AAAA" in p.stdout and "helpful" in p.stdout, p.stderr
    after = (proj / EVENTS).read_bytes()
    assert after.startswith(before) and after.count(b"\n") == before.count(b"\n") + 1
    (rec,) = events(proj)
    assert set(rec) == {"ts", "action", "v", "notice", "label"}
    assert (rec["notice"], rec["label"], rec["v"]) == ("AAAA", "helpful", 1) and t0 - 1 <= rec["ts"] <= time.time() + 1
    assert not (proj / LEDGER).exists()


@pytest.mark.parametrize("label", ["helpful", "irrelevant", "disruptive", "wrong", "stale"])
def test_every_label_but_dismissed_leaves_the_ledger_alone(proj, label):
    assert ops.LABELS == ("helpful", "irrelevant", "disruptive", "wrong", "stale", "dismissed")
    assert feedback(proj, "BBBB", label).returncode == 0
    assert events(proj)[0]["label"] == label and not (proj / LEDGER).exists()


def test_a_later_label_replaces_the_earlier_one_in_the_report(proj):
    for label in ("irrelevant", "irrelevant", "helpful"):
        assert feedback(proj, "aaaa", label).returncode == 0
    assert [e["label"] for e in events(proj)] == ["irrelevant", "helpful"]
    fb = ops.report(proj / EVENTS, since=10 * 365 * 86400.0, now=time.time())["feedback"]
    assert (fb["events"], fb["rated"], fb["by_label"]) == (2, 1, {"helpful": 1})


def test_an_unknown_notice_exits_2_and_writes_nothing(proj):
    before = (proj / EVENTS).read_bytes()
    p = feedback(proj, "ZZZZ", "dismissed")
    assert p.returncode == 2 and "ZZZZ" in p.stderr and "Traceback" not in p.stderr
    assert (proj / EVENTS).read_bytes() == before and not (proj / LEDGER).exists()
    assert sorted(x.name for x in (proj / ".claude").iterdir()) == ["mcp-enforcement-events.jsonl"]
    empty = _project(proj.parent, "empty")
    assert feedback(empty, "AAAA", "helpful").returncode == 2 and not (empty / ".claude").exists()


def test_a_label_that_is_not_one_of_the_six_is_refused(proj):
    p = feedback(proj, "AAAA", "great")
    assert p.returncode == 2 and events(proj) == []


def test_dismissed_puts_the_fingerprint_in_the_ledger_and_keeps_the_rest_of_it(proj):
    ledger = {"version": 1, "at": T, "prompts": 12, "last_notice_at": T, "last_notice_prompt": 9, "day": [T],
              "emitted": {FP["AAAA"]: {"at": T, "id": "AAAA"}}, "dismissed": {"f" * 16: T - 5}, "producers": {"changed_basis": T},
              "sessions": {"synthetic-s1": {"n": 1, "prompt_at": T}}, "watched": {}, "noticed": {"rule#1": T}}
    (proj / LEDGER).write_text(json.dumps(ledger), encoding="utf-8")
    p = feedback(proj, "AAAA", "dismissed")
    assert p.returncode == 0, p.stderr
    after = json.loads((proj / LEDGER).read_text(encoding="utf-8"))
    assert set(after["dismissed"]) == {"f" * 16, FP["AAAA"]} and abs(after["dismissed"][FP["AAAA"]] - time.time()) < 60
    assert {k: v for k, v in after.items() if k != "dismissed"} == {k: v for k, v in ledger.items() if k != "dismissed"}
    assert type(after["prompts"]) is int and type(after["sessions"]["synthetic-s1"]["n"]) is int
    assert events(proj)[0]["label"] == "dismissed"
    assert [x.name for x in (proj / ".claude").iterdir() if ".tmp" in x.name] == []


def test_dismissed_with_no_ledger_yet_starts_one_the_hook_can_read(proj):
    assert feedback(proj, "BBBB", "dismissed").returncode == 0
    after = json.loads((proj / LEDGER).read_text(encoding="utf-8"))
    assert after["version"] == 1 and list(after["dismissed"]) == [FP["BBBB"]]


def test_an_older_notice_event_without_a_fingerprint_is_found_through_the_ledger(proj):
    old = {k: v for k, v in said("c3", 30, "CCCC", "changed_basis", "basis_expired", 100).items() if k != "fingerprint"}
    with (proj / EVENTS).open("ab") as f:
        f.write((json.dumps(old) + "\n").encode("utf-8"))
    before = (proj / EVENTS).read_bytes()
    p = feedback(proj, "CCCC", "dismissed")
    assert p.returncode == 2 and "fingerprint" in p.stderr and (proj / EVENTS).read_bytes() == before
    assert not (proj / LEDGER).exists()
    assert feedback(proj, "CCCC", "stale").returncode == 0
    (proj / LEDGER).write_text(json.dumps({"version": 1, "emitted": {"9" * 16: {"at": T, "id": "CCCC"}}}), encoding="utf-8")
    assert feedback(proj, "CCCC", "dismissed").returncode == 0
    assert list(json.loads((proj / LEDGER).read_text(encoding="utf-8"))["dismissed"]) == ["9" * 16]


@pytest.mark.gauntlet("nothing-and-failed-return-the-same-value", site="src/mcm_engine/cognition_ops.py:_load_ledger:except")
@pytest.mark.parametrize("content", ["{not json", json.dumps({"version": 2, "dismissed": {}}), json.dumps([1])])
def test_a_ledger_that_cannot_be_trusted_is_left_alone_and_nothing_is_recorded(proj, content):
    (proj / LEDGER).write_text(content, encoding="utf-8")
    before = (proj / EVENTS).read_bytes()
    p = feedback(proj, "AAAA", "dismissed")
    assert p.returncode == 1 and "ledger" in p.stderr and "Traceback" not in p.stderr
    assert (proj / LEDGER).read_text(encoding="utf-8") == content and (proj / EVENTS).read_bytes() == before


@pytest.mark.skipif(os.name == "nt", reason="flock")
def test_a_dismissal_waits_for_the_hooks_lock_and_gives_up_without_writing(proj):
    import fcntl

    with open(proj / (LEDGER + ".lock"), "a", encoding="utf-8") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        before = (proj / EVENTS).read_bytes()
        with pytest.raises(ops.OpsError) as err:
            ops.feedback(proj, "AAAA", "dismissed", now=T, wait=0.2)
        assert err.value.code == 1 and "lock" in str(err.value)
        assert (proj / EVENTS).read_bytes() == before and not (proj / LEDGER).exists()
    assert ops.feedback(proj, "AAAA", "dismissed", now=T, wait=0.2)["fingerprint"] == FP["AAAA"]


def _candidate(fp: str) -> dict:
    return {"version": 1, "producer": "changed_basis", "fact_type": "basis_replaced",
            "references": ["knowledge#4100", "rule#1200", "rule#3100"], "observed_at": "2026-12-15T00:00:00+00:00",
            "evidence_at": "2026-12-12T09:00:00+00:00", "expires_at": "2099-01-01T00:00:00+00:00", "confidence": "verified",
            "urgency": "invalidated", "template": "basis.decision_replaced", "fingerprint": fp,
            "params": {"decision": "knowledge#4100", "basis": "rule#1200", "successor": "rule#3100"}}


@needs_go
def test_the_go_hook_rejects_a_candidate_the_operator_dismissed(binary, tmp_path):
    root = _project(tmp_path, "live")
    now = time.time()
    scan = root / SCAN
    scan.parent.mkdir(parents=True)
    scan.write_text(json.dumps({"version": 1, "at": now, "tried": now, "fails": 0, "scans": 1, "scan": "synthetic",
                                "status": "ok", "cursor": "1:knowledge:9:0", "candidates": [_candidate("ab12" * 4)]}), encoding="utf-8")
    env = {"MCM_COGNITION": "live", "MCM_KB_RULES": "0", "MCM_LESSONS": "0", "MCM_MCP_URL": "http://127.0.0.1:1/mcp",
           "HOME": str(root), "USERPROFILE": str(root)}
    prompt = {"session_id": "s", "cwd": str(root), "hook_event_name": "UserPromptSubmit", "prompt": "tidy the changelog"}
    p = _run(binary, ["prepared", "user-prompt-submit"], prompt, env)
    line = json.loads(p.stdout)["hookSpecificOutput"]["additionalContext"]
    (notice,) = events(root, "cognition_notice")
    assert notice["fingerprint"] == "ab12" * 4 and f"[MCM observation {notice['notice']}]" in line

    assert feedback(root, notice["notice"], "dismissed").returncode == 0
    ledger = json.loads((root / LEDGER).read_text(encoding="utf-8"))
    assert "ab12" * 4 in ledger["dismissed"]
    ledger["emitted"] = {}
    (root / LEDGER).write_text(json.dumps(ledger), encoding="utf-8")

    again = _run(binary, ["prepared", "user-prompt-submit"], {**prompt, "session_id": "s2"}, env)
    assert again.returncode == 0 and again.stdout == b""
    assert events(root, "cognition_candidate")[-1]["rejected"] == {"dismissed": 1}
    assert events(root, "cognition_opportunity")[-1]["reason"] == "none_admissible"
    assert "ab12" * 4 in json.loads((root / LEDGER).read_text(encoding="utf-8"))["dismissed"]
    rep = ops.report(root / EVENTS, since=3600.0, now=time.time())
    assert rep["feedback"]["by_label"] == {"dismissed": 1} and rep["candidates"]["rejected_by_reason"] == {"dismissed": 1}
    assert all(rep["checks"].values())
