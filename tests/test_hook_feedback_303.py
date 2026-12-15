"""#303: the learned usefulness weight is measured on sessions it never saw, and ships only if it wins."""
from __future__ import annotations

import json
import os
import random
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from mcm_engine import hookbin
from mcm_engine.eval import feedback as fb
from mcm_engine.eval import hook_outcomes as ho

REPO = Path(__file__).resolve().parents[1]
HOOK = REPO / "hook"
GO = shutil.which("go")
DAY = 86400.0
GET = "mcp__mcm-engine__get_entry"


def use(tid, name="Bash", **inp):
    return {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": tid, "name": name, "input": inp}]}}


def res(tid, is_error=False):
    return {"type": "user", "message": {"content": [
        {"type": "tool_result", "tool_use_id": tid, "content": "ok", "is_error": is_error}]}}


def lesson(tid, refs, at):
    lines = "\n".join(f"- {r.split(':')[0].upper()} #{r.split(':')[1]}: a title (get_entry('rule', 1))" for r in refs)
    stamp = f"2026-{1 + int(at // 28):02d}-{1 + int(at % 28):02d}T00:00:00.000Z"
    return {"type": "attachment", "timestamp": stamp, "attachment": {
        "type": "hook_additional_context", "hookEvent": "PreToolUse", "toolUseID": tid,
        "content": ["[mcm-engine] Lessons matching this action (verify relevance):\n" + lines]}}


def shown(n, refs, at, fetched=(), failed=False):
    """One lesson message on a call, then a fetch of each entry in ``fetched``, then enough calls to close its window."""
    recs = [use(f"w{n}", "Write", file_path="/x"), lesson(f"w{n}", refs, at), res(f"w{n}", failed)]
    for i, ref in enumerate(fetched):
        kind, num = ref.split(":")
        recs += [use(f"g{n}-{i}", GET, entity_type=kind, entry_id=int(num)), res(f"g{n}-{i}")]
    return recs + [r for i in range(5) for r in (use(f"r{n}-{i}"), res(f"r{n}-{i}"))]


def write(path: Path, records) -> Path:
    path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8", newline="\n")
    return path


def history(tmp_path, name: str, late, early=None, shows: int = 5) -> Path:
    """Ten sessions over ten days. Thirty entries are listed once a day for ``shows`` days beside rule:900, which is
    the one fetched; day 5 lists rule:900 alone. ``late(n, entry, day)`` gives the records of the last four days."""
    d = tmp_path / name
    d.mkdir()
    n = 0
    for day in range(10):
        recs = shown(0, ["rule:900"], day, fetched=["rule:900"]) if day == 5 else []
        for i in range(30):
            if day == 5 or shows <= day < 5:
                break
            n += 1
            dull = f"rule:{100 + i}"
            recs += (early or (lambda n, dull, day: shown(n, [dull, "rule:900"], day, fetched=["rule:900"])))(n, dull, day) \
                if day < 5 else late(n, dull, day)
        write(d / f"s{day:02d}.jsonl", recs)
    return d


def planted(tmp_path, *, misleading: bool) -> Path:
    """Honest history: the thirty stay useless in the last four days, where rule:900 is the one fetched.
    Misleading history: in the last four days it is exactly those thirty that are fetched."""
    if misleading:
        return history(tmp_path, "misleading", lambda n, dull, day: shown(n, [dull, "rule:901"], day, fetched=[dull]))
    return history(tmp_path, "planted", lambda n, dull, day: shown(n, [dull, "rule:900"], day, fetched=["rule:900"]))


def test_the_labeller_says_which_entries_were_fetched_and_when_the_message_came():
    rows = [r for r in ho.label_records(shown(1, ["rule:7", "negative:44"], 3, fetched=["negative:44"]))
            if r["kind"] == "lessons"]
    assert len(rows) == 1 and rows[0]["outcome"] == "fetched"
    assert rows[0]["fetched_ids"] == ["negative:44"] and rows[0]["at"] == pytest.approx(1767484800.0)
    quiet = [r for r in ho.label_records(shown(1, ["rule:7"], 3)) if r["kind"] == "lessons"]
    assert quiet[0]["fetched_ids"] == [] and quiet[0]["outcome"] == "ran_ok"


def test_the_weight_is_one_with_no_history_and_follows_the_one_formula():
    assert fb.weight(0, 0) == 1.0
    assert fb.weight(5, 0) == 0.5 and fb.weight(50, 0) == 0.5
    assert fb.weight(1, 1) == pytest.approx(10 / 6) and fb.weight(4, 4) == 2.0
    assert fb.weight(10, 2) == pytest.approx(1.0)
    assert fb.suppressed(5, 0, last=0.0, now=29 * DAY) and not fb.suppressed(5, 0, last=0.0, now=31 * DAY)
    assert not fb.suppressed(4, 0, last=0.0, now=1.0) and not fb.suppressed(9, 1, last=0.0, now=1.0)


@pytest.fixture(scope="module")
def binary(tmp_path_factory):
    if GO is None:
        pytest.skip("no Go toolchain")
    out = tmp_path_factory.mktemp("gohook") / ("mcm-hook.exe" if os.name == "nt" else "mcm-hook")
    p = subprocess.run([GO, "build", "-o", str(out), "."], cwd=str(HOOK), capture_output=True, text=True,
                       encoding="utf-8", env={**os.environ, "CGO_ENABLED": "0"})
    assert p.returncode == 0, p.stderr
    return out


def test_python_and_the_go_hook_give_the_same_weight_for_the_same_counts(binary):
    rng = random.Random(303)
    now = 4_000_000.0
    entries = [{"shown": s, "effects": rng.randint(0, s), "last": now - rng.uniform(0, 60 * DAY)}
               for s in list(range(0, 40)) * 5]
    entries += [{"shown": s, "effects": 0, "last": now - d * DAY} for s in (4, 5, 6) for d in (1, 29.9, 30.1, 400)]
    p = subprocess.run([str(binary), "x-weight"], input=json.dumps({"now": now, "entries": entries}),
                       capture_output=True, text=True, encoding="utf-8")
    got = json.loads(p.stdout)
    assert len(got) == len(entries)
    for e, g in zip(entries, got):
        assert abs(g["weight"] - fb.weight(e["shown"], e["effects"])) < 1e-9, e
        assert g["suppressed"] == fb.suppressed(e["shown"], e["effects"], last=e["last"], now=now), e
    assert any(g["suppressed"] for g in got) and any(g["weight"] > 1 for g in got)


def test_the_split_is_by_start_time_stable_and_puts_no_session_in_both_halves(tmp_path):
    d = planted(tmp_path, misleading=False)
    sessions = fb.load_sessions([d])
    train, test = fb.split(sessions, 0.6)
    assert [s["id"] for s in train] == [f"s{i:02d}" for i in range(6)]
    assert [s["id"] for s in test] == [f"s{i:02d}" for i in range(6, 10)]
    assert not {s["id"] for s in train} & {s["id"] for s in test}
    shuffled = list(sessions)
    random.Random(1).shuffle(shuffled)
    again = fb.split(shuffled, 0.6)
    assert [[s["id"] for s in half] for half in again] == [[s["id"] for s in train], [s["id"] for s in test]]
    assert max(s["start"] for s in train) < min(s["start"] for s in test)
    files = sorted(d.glob("*.jsonl"))
    assert [s["id"] for s in fb.split(fb.load_sessions(files[::-1]), 0.6)[0]] == [s["id"] for s in train]


RECALL = "[mcm-engine] This request references prior work. Possibly related:\n[RULE #5] a title"


def test_only_lesson_messages_count_and_a_session_without_one_is_in_neither_half(tmp_path):
    d = planted(tmp_path, misleading=False)
    before = fb.gate(fb.load_sessions([d]))
    recall = lesson("a", ["rule:5"], 7)
    recall["attachment"]["content"] = [RECALL]
    write(d / "s99.jsonl", [use("a"), recall, res("a"), use("b"), res("b")])
    with (d / "s07.jsonl").open("a", encoding="utf-8", newline="\n") as fh:
        fh.write("".join(json.dumps(r) + "\n" for r in [use("zz"), dict(recall, attachment={**recall["attachment"], "toolUseID": "zz"}), res("zz")]))
    sessions = fb.load_sessions([d])
    assert "s99" not in {s["id"] for s in sessions}
    after = fb.gate(sessions)
    assert after["test"] == before["test"] and after["census"] == before["census"]


def test_the_split_goes_by_time_even_when_the_names_run_the_other_way(tmp_path):
    files = [write(tmp_path / f"{name}.jsonl", shown(i, ["rule:1"], day))
             for i, (name, day) in enumerate([("e", 0), ("d", 1), ("c", 2), ("b", 3), ("a", 4)])]
    train, test = fb.split(fb.load_sessions(files), 0.6)
    assert [s["id"] for s in train] == ["e", "d", "c"] and [s["id"] for s in test] == ["b", "a"]


def test_a_fetch_after_a_call_that_failed_is_no_effect(tmp_path):
    f = write(tmp_path / "s.jsonl", shown(1, ["rule:7"], 1, fetched=["rule:7"], failed=True))
    (s,) = fb.load_sessions([f])
    assert s["messages"][0]["outcome"] == "call_failed" and s["messages"][0]["entries"] == [("rule:7", False)]
    assert fb.usefulness([s]) == {"rule:7": {"s": 1, "e": 0, "t": s["messages"][0]["at"]}}


def test_the_learned_pick_is_the_heaviest_entry_not_the_first_left(tmp_path):
    d = history(tmp_path, "light", lambda n, dull, day: shown(n, [dull, "rule:900"], day, fetched=["rule:900"]), shows=4)
    rep = fb.gate(fb.load_sessions([d]))
    assert rep["suppressed"] == [] and rep["exercised_entries"] == 1
    assert rep["fixed"] == {"effective": 0, "of": 120} and rep["learned"] == {"effective": 120, "of": 120}
    assert rep["verdict"] == "cannot be decided"


def test_a_message_with_no_followup_is_not_scored(tmp_path):
    d = planted(tmp_path, misleading=False)
    with (d / "s09.jsonl").open("a", encoding="utf-8", newline="\n") as fh:
        fh.write("".join(json.dumps(r) + "\n" for r in [use("end", "Write", file_path="/x"), lesson("end", ["rule:100", "rule:900"], 9)]))
    rep = fb.gate(fb.load_sessions([d]))
    assert rep["census"]["labels"]["no_followup"] == 2
    assert rep["scored_messages"] == 120 and rep["test"]["injections"] == 240


def test_no_effect_in_the_test_half_cannot_be_decided(tmp_path):
    d = history(tmp_path, "quiet", lambda n, dull, day: shown(n, [dull, "rule:900"], day))
    rep = fb.gate(fb.load_sessions([d]))
    assert rep["verdict"] == "cannot be decided" and rep["reasons"] == ["no injection in test had an effect"]
    assert rep["exercised_entries"] == 31 and rep["delta"] == 0.0


def test_a_better_share_that_costs_too_many_effective_injections_does_not_pass(tmp_path):
    def late(n, dull, day):
        recs = shown(n, [dull, "rule:900"], day, fetched=["rule:900"])
        return recs + (shown(n + 5000, [dull], day, fetched=[dull]) if day == 9 else [])

    rep = fb.gate(fb.load_sessions([history(tmp_path, "costly", late)]))
    assert rep["delta"] == 1.0 and rep["interval"] == [1.0, 1.0]
    assert rep["lost"] == {"effective": 30, "of": 150}
    assert rep["verdict"] == "does not pass" and len(rep["reasons"]) == 1 and "5%" in rep["reasons"][0]


def test_no_better_share_does_not_pass_even_when_nothing_is_lost(tmp_path):
    d = history(tmp_path, "same", lambda n, dull, day: shown(n, ["rule:900", dull], day, fetched=["rule:900"]))
    rep = fb.gate(fb.load_sessions([d]))
    assert rep["delta"] == 0.0 and rep["lost"] == {"effective": 0, "of": 120}
    assert rep["verdict"] == "does not pass" and len(rep["reasons"]) == 1 and "above 0" in rep["reasons"][0]


def test_history_that_holds_passes_the_gate(tmp_path):
    rep = fb.gate(fb.load_sessions([planted(tmp_path, misleading=False)]))
    assert rep["verdict"] == "passes"
    assert rep["train"]["sessions"] == 6 and rep["test"]["sessions"] == 4
    assert rep["train"]["injections"] == 301 and rep["train"]["entries"] == 31
    assert rep["test"]["injections"] == 240 and rep["test"]["entries"] == 31
    assert rep["exercised_entries"] == 31
    assert rep["scored_messages"] == 120
    assert rep["fixed"] == {"effective": 0, "of": 120} and rep["learned"] == {"effective": 120, "of": 120}
    assert rep["delta"] == 1.0 and rep["interval"] == [1.0, 1.0]
    assert rep["lost"] == {"effective": 0, "of": 120}
    assert len(rep["suppressed"]) == 30 and rep["suppressed"][0] == {
        "ref": "rule:100", "shown": 5, "test_showings": 4, "effective_lost": 0}
    text = fb.format_report(rep)
    assert "verdict: passes" in text and "+1.000" in text


def test_history_that_misleads_does_not_pass_and_the_command_says_so(tmp_path):
    d = planted(tmp_path, misleading=True)
    rep = fb.gate(fb.load_sessions([d]))
    assert rep["verdict"] == "does not pass"
    assert rep["fixed"] == {"effective": 120, "of": 120} and rep["learned"] == {"effective": 0, "of": 120}
    assert rep["delta"] == -1.0 and rep["lost"] == {"effective": 120, "of": 120}
    assert rep["suppressed"][0]["effective_lost"] == 4
    p = _cli(str(d))
    assert p.returncode == 1 and "verdict: does not pass" in p.stdout
    assert "MCM_FEEDBACK stays off" in p.stdout


def test_too_little_history_cannot_be_decided_and_a_share_over_nothing_is_unavailable(tmp_path):
    recs = []
    for n in range(6):
        recs.append(write(tmp_path / f"s{n}.jsonl", shown(n, ["rule:1"], n)))
    rep = fb.gate(fb.load_sessions(recs))
    assert rep["verdict"] == "cannot be decided"
    assert rep["delta"] == 0.0 and rep["scored_messages"] == 3
    assert rep["lost"] == {"effective": 0, "of": 0}
    assert any("30" in r for r in rep["reasons"])
    text = fb.format_report(rep)
    assert "verdict: cannot be decided" in text and "unavailable" in text and "nan" not in text.lower()
    empty = fb.gate([])
    assert empty["verdict"] == "cannot be decided" and empty["delta"] is None and empty["interval"] is None
    assert "unavailable" in fb.format_report(empty) and "nan" not in fb.format_report(empty).lower()


def test_an_entry_last_shown_over_thirty_days_before_gets_its_chance_in_the_replay(tmp_path):
    d = tmp_path / "old"
    d.mkdir()
    n = 0
    for day in range(5):
        recs = []
        for i in range(30):
            n += 1
            recs += shown(n, [f"rule:{100 + i}", "rule:900"], day, fetched=["rule:900"])
        write(d / f"s{day:02d}.jsonl", recs)
    for day in (100, 101, 102, 103):
        recs = []
        for i in range(30):
            n += 1
            recs += shown(n, [f"rule:{100 + i}", "rule:900"], day, fetched=[f"rule:{100 + i}"])
        write(d / f"s{day}.jsonl", recs)
    rep = fb.gate(fb.load_sessions([d]))
    assert rep["lost"] == {"effective": 0, "of": 120} and rep["suppressed"] == []


def test_the_gate_is_the_same_on_every_run(tmp_path):
    d = planted(tmp_path, misleading=True)
    write(d / "s10.jsonl", shown(9001, ["rule:100", "rule:901"], 12) + shown(9002, ["rule:901", "rule:100"], 12, fetched=["rule:901"]))
    a, b = fb.gate(fb.load_sessions([d])), fb.gate(fb.load_sessions([d]))
    assert a == b and a["interval"][0] < a["interval"][1]


def _cli(*args, cmd="hook-feedback"):
    return subprocess.run([sys.executable, "-m", "mcm_engine.cli", cmd, *args], capture_output=True, text=True,
                          encoding="utf-8", cwd=str(REPO))


def test_cli_prints_the_gate_writes_the_ledger_and_exits_zero_only_on_a_pass(tmp_path):
    d = planted(tmp_path, misleading=False)
    out = tmp_path / "out"
    p = _cli(str(d), "--out", str(out), "--split", "0.6")
    assert p.returncode == 0, p.stderr
    assert "verdict: passes" in p.stdout and "train: 6 sessions" in p.stdout and "test: 4 sessions" in p.stdout
    ledger = json.loads((out / "usefulness.json").read_text(encoding="utf-8"))
    assert ledger["version"] == 1 and ledger["entries"]["rule:100"]["s"] == 5 and ledger["entries"]["rule:100"]["e"] == 0
    assert ledger["entries"]["rule:900"] == {"s": 151, "e": 151, "t": ledger["entries"]["rule:900"]["t"]}
    assert json.loads((out / "report.json").read_text(encoding="utf-8"))["verdict"] == "passes"
    j = _cli(str(d), "--json")
    assert json.loads(j.stdout)["verdict"] == "passes"
    assert _cli(str(tmp_path / "nowhere")).returncode == 2


def _usefulness(root: Path, now: float) -> Path:
    claude = root / ".claude"
    claude.mkdir(parents=True, exist_ok=True)
    (claude / "mcm-usefulness.json").write_text(json.dumps({"version": 1, "at": now, "entries": {
        "rule:7": {"s": 12, "e": 6, "t": now - DAY}, "rule:8": {"s": 6, "e": 0, "t": now - DAY},
        "rule:9": {"s": 5, "e": 0, "t": now - 40 * DAY}, "negative:3": {"s": 2, "e": 0, "t": now - DAY}}}),
        encoding="utf-8")
    events = [
        {"ts": now - 10, "action": "lessons", "status": "injected", "ids": ["rule:7"], "ms": 3,
         "feedback": {"mode": "live", "changed": True, "entries": [
             {"ref": "rule:8", "score": 4.0, "weight": 0.5, "suppressed": True, "fixed": True, "learned": False},
             {"ref": "rule:6", "score": 1.0, "weight": 0.5, "suppressed": True, "fixed": False, "learned": False},
             {"ref": "rule:7", "score": 3.0, "weight": 1.5, "suppressed": False, "fixed": False, "learned": True}]}},
        {"ts": now - 9, "action": "lessons", "status": "injected", "ids": ["rule:7"], "ms": 3,
         "feedback": {"mode": "shadow", "changed": False, "entries": [
             {"ref": "rule:7", "score": 3.0, "weight": 1.5, "suppressed": False, "fixed": True, "learned": True}]}},
        {"ts": now - 8, "action": "lessons", "status": "none", "ids": [], "ms": 2},
        {"ts": now - 7, "action": "feedback_update", "shown": 3, "effects": 1, "entries": 4, "evicted": 0}]
    path = claude / "mcp-enforcement-events.jsonl"
    path.write_text("".join(json.dumps(e) + "\n" for e in events), encoding="utf-8")
    return path


def test_lessons_report_shows_usefulness_from_the_hooks_file_with_denominators(tmp_path):
    now = time.time()
    events = _usefulness(tmp_path, now)
    rep = fb.usefulness_report(events.parent / "mcm-usefulness.json", events, now=now)
    assert rep["entries"] == 4 and rep["shown"] == 25 and rep["effects"] == 6
    assert rep["suppressed"] == [{"ref": "rule:8", "shown": 6, "effects": 0}]
    assert [r["ref"] for r in rep["ranked_up"]] == ["rule:7"] and rep["ranked_up"][0]["weight"] == 2.0
    assert rep["by_shown"][0] == {"ref": "rule:7", "shown": 12, "effects": 6}
    assert rep["audited"] == {"admissions": 2, "changed": 1, "held_back": 1, "of_lookups": 3}
    assert rep["updates"] == {"n": 1, "shown": 3, "effects": 1}
    recent = fb.usefulness_report(events.parent / "mcm-usefulness.json", events, now=now, since_ts=now - 9.5)
    assert recent["audited"] == {"admissions": 1, "changed": 0, "held_back": 0, "of_lookups": 2}
    assert recent["updates"]["n"] == 1 and recent["entries"] == 4
    text = fb.format_usefulness(rep)
    assert "6 of 25 showings had an effect (24.0%)" in text
    assert "suppressed: 1 of 4 entries" in text and "rule:8 0/6" in text
    assert "ranked up: 1 of 4 entries" in text and "changed 1 of 2 audited admissions" in text
    p = _cli("--events", str(events), cmd="lessons-report")
    assert p.returncode == 0 and "usefulness" in p.stdout and "suppressed: 1 of 4 entries" in p.stdout
    j = json.loads(_cli("--events", str(events), "--json", cmd="lessons-report").stdout)
    assert j["usefulness"]["entries"] == 4 and j["total"] == 3


def test_lessons_report_says_unavailable_when_there_is_nothing_to_divide_by(tmp_path):
    events = tmp_path / ".claude" / "mcp-enforcement-events.jsonl"
    events.parent.mkdir()
    events.write_text("", encoding="utf-8")
    rep = fb.usefulness_report(events.parent / "mcm-usefulness.json", events, now=1.0)
    assert rep["entries"] == 0 and rep["file"] == "missing"
    text = fb.format_usefulness(rep)
    assert "unavailable" in text and "%" not in text
    (events.parent / "mcm-usefulness.json").write_text("{broken", encoding="utf-8")
    assert fb.usefulness_report(events.parent / "mcm-usefulness.json", events, now=1.0)["file"] == "unreadable"
    (events.parent / "mcm-usefulness.json").write_text(json.dumps({"version": 1, "entries": {}}), encoding="utf-8")
    text = fb.format_usefulness(fb.usefulness_report(events.parent / "mcm-usefulness.json", events, now=1.0))
    assert "effect rate unavailable (0 showings)" in text and "changed unavailable (0 audited admissions)" in text


def test_the_bench_times_the_prepared_hook_with_a_full_usefulness_file(binary):
    rep = hookbin.bench([str(binary)], runs=6, warmup=1)
    assert "prepared hook feedback" in rep and rep["prepared hook feedback"]["p95_ms"] > 0
    full = hookbin.full_usefulness()
    assert len(full["entries"]) == 2000 and full["version"] == 1


@pytest.mark.gauntlet("a-closed-table-fronting-an-open-set", site="src/mcm_engine/hookbin.py:SAYS")
def test_every_command_with_words_to_prove_is_a_bench_command():
    assert set(hookbin.SAYS) <= set(hookbin.BENCH_EVENTS)
    assert hookbin.SAYS["prepared hook feedback"] == b"Lessons matching this action"


def go_verdicts(binary, transcript: Path) -> list[tuple[str, bool]]:
    p = subprocess.run([str(binary), "x-picture"], input=json.dumps({"transcript_path": str(transcript)}),
                       capture_output=True, text=True, encoding="utf-8", env={**os.environ, "MCM_FEEDBACK": "shadow"})
    return [(v["ref"], bool(v.get("effect"))) for v in json.loads(p.stdout).get("verdicts", [])]


def test_the_go_hook_and_the_labeller_agree_on_what_was_shown_and_what_had_an_effect(binary, tmp_path):
    recs = (shown(1, ["rule:7", "negative:44"], 1, fetched=["negative:44"]) + shown(2, ["rule:7"], 1)
            + shown(3, ["rule:8", "rule:9"], 1, fetched=["rule:8"], failed=True)
            + shown(4, ["rule:9"], 2, fetched=["rule:9", "rule:7"])
            + [use("end", "Write", file_path="/x"), lesson("end", ["rule:1"], 2)])
    f = write(tmp_path / "s.jsonl", recs)
    (s,) = fb.load_sessions([f])
    want = [e for m in s["messages"] if m["judged"] for e in m["entries"]]
    assert go_verdicts(binary, f) == want
    assert want == [("rule:7", False), ("negative:44", True), ("rule:7", False), ("rule:8", False), ("rule:9", False),
                    ("rule:9", True)]
    d = planted(tmp_path, misleading=True)
    for f in sorted(d.glob("*.jsonl")):
        (s,) = fb.load_sessions([f])
        assert go_verdicts(binary, f)[-256:] == [e for m in s["messages"] for e in m["entries"]][-256:]
