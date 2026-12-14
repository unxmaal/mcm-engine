"""#296: sample points from transcripts for hand labels, and score the hook's session picture against them."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from mcm_engine.eval import picture as pic

REPO = Path(__file__).resolve().parents[1]


def use(tid, name="Bash", **inp):
    return {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": tid, "name": name, "input": inp}]}}


def res(tid, text="ok", is_error=False):
    return {"type": "user", "toolUseResult": "x", "message": {"content": [
        {"type": "tool_result", "tool_use_id": tid, "content": text, "is_error": is_error}]}}


def ask(text):
    return {"type": "user", "message": {"content": text}}


SESSION = [
    ask("fix the parser and keep it small"),
    use("a", "Read", file_path="/p/parser.py"), res("a", "source"),
    use("b", "Edit", file_path="/p/parser.py"), res("b"),
    use("c", command="uv run pytest tests/test_parser.py -q"), res("c", "Exit code 1\n1 failed, 3 passed", True),
    use("d", "Edit", file_path="/p/parser.py"), res("d"),
    use("e", command="uv run pytest tests/test_parser.py -q"), res("e", "4 passed"),
    use("f", command="git add parser.py && git commit -m fix"), res("f", "[main 1a2b3c] fix"),
]
WANT = [("explore", False), ("edit", False), ("debug", True), ("debug", True), ("verify", False), ("wrap-up", False)]


def write(path: Path, records) -> Path:
    path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records), encoding="utf-8", newline="\n")
    return path


def test_sample_points_fall_just_after_a_tool_result_and_carry_a_view(tmp_path):
    t = write(tmp_path / "s.jsonl", SESSION)
    points = pic.sample([t], per_session=6, seed=1)
    raw = t.read_bytes()
    assert len(points) == 6 and [p["upto"] for p in points] == sorted(p["upto"] for p in points)
    for p in points:
        assert raw[p["upto"] - 1:p["upto"]] == b"\n" and p["transcript"] == str(t)
        last = json.loads(raw[:p["upto"]].decode("utf-8").split("\n")[-2])
        assert last["message"]["content"][0]["type"] == "tool_result"
        assert p["phase"] is None and p["failing"] is None
    last = points[-1]["view"]
    assert last[0].startswith("USER: fix the parser")
    assert any("CALL Bash: uv run pytest tests/test_parser.py -q" in line for line in last)
    assert any(line.strip().startswith("-> ERROR") and "1 failed" in line for line in last)
    assert any("CALL Edit: /p/parser.py" in line for line in last)
    assert not any("CALL Bash: git add" in line for line in points[0]["view"])


def test_sample_takes_fewer_points_than_asked_when_the_session_is_short_and_is_repeatable(tmp_path):
    t = write(tmp_path / "s.jsonl", SESSION)
    assert len(pic.sample([t], per_session=50, seed=1)) == 6
    a, b = pic.sample([t], per_session=3, seed=7), pic.sample([t], per_session=3, seed=7)
    assert a == b and len(a) == 3
    assert pic.sample([write(tmp_path / "empty.jsonl", [ask("hi")])], per_session=3, seed=1) == []


def test_sample_skips_subagent_records_and_long_views_are_cut(tmp_path):
    side = dict(res("z", "side"), isSidechain=True)
    many = [ask("x")] + [r for i in range(40) for r in (use(f"t{i}", command="echo " + "y" * 900), res(f"t{i}", "o" * 900))]
    t = write(tmp_path / "s.jsonl", many + [side])
    points = pic.sample([t], per_session=40, seed=1)
    assert len(points) == 40
    view = points[-1]["view"]
    assert len(view) <= 1 + 2 * pic.VIEW_CALLS and all(len(line) <= pic.VIEW_CHARS + 20 for line in view)


def _fake_hook(tmp_path: Path, phases: dict) -> list[str]:
    script = tmp_path / "fake.py"
    script.write_text(
        "import json, sys\n"
        "e = json.loads(sys.stdin.read())\n"
        f"table = {json.dumps(phases)}\n"
        "row = table.get(str(e['upto']))\n"
        "if row is None:\n    sys.exit(0)\n"
        "print(json.dumps({'phase': row[0], 'open': [{'sig': 's'}] * row[1]}))\n", encoding="utf-8")
    return [sys.executable, str(script)]


def _labels(tmp_path, rows):
    p = tmp_path / "labels.jsonl"
    p.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8", newline="\n")
    return p


def test_score_counts_agreement_on_phase_and_on_failing_and_keeps_the_misses(tmp_path):
    rows = [{"transcript": "t", "upto": 10, "phase": "edit", "failing": False},
            {"transcript": "t", "upto": 20, "phase": "debug", "failing": True},
            {"transcript": "t", "upto": 30, "phase": "verify", "failing": False},
            {"transcript": "t", "upto": 40, "phase": "explore", "failing": True},
            {"transcript": "t", "upto": 50, "phase": None, "failing": None}]
    hook = _fake_hook(tmp_path, {"10": ["edit", 0], "20": ["debug", 2], "30": ["edit", 0], "40": ["explore", 0]})
    rep = pic.score(pic.load_labels(_labels(tmp_path, rows)), hook)
    assert rep["labelled"] == 4 and rep["unlabelled"] == 1
    assert rep["phase_agree"] == 3 and rep["phase_agreement"] == 0.75
    assert rep["failing_agree"] == 3 and rep["failing_agreement"] == 0.75
    assert rep["confusion"] == {"edit": {"edit": 1}, "debug": {"debug": 1}, "verify": {"edit": 1}, "explore": {"explore": 1}}
    assert [(m["upto"], m["want"], m["got"]) for m in rep["misses"]] == [(30, "verify", "edit"), (40, True, False)]
    text = pic.format_report(rep)
    assert "phase: 3 of 4 (75%)" in text and "failing: 3 of 4 (75%)" in text and "verify" in text


def test_a_hook_that_prints_nothing_is_a_miss_not_a_crash_and_a_bad_label_is_refused(tmp_path):
    rows = [{"transcript": "t", "upto": 99, "phase": "edit", "failing": False}]
    rep = pic.score(pic.load_labels(_labels(tmp_path, rows)), _fake_hook(tmp_path, {}))
    assert rep["phase_agree"] == 0 and rep["failing_agree"] == 0 and rep["misses"][0]["got"] is None
    with pytest.raises(ValueError, match="phase"):
        pic.load_labels(_labels(tmp_path, [{"transcript": "t", "upto": 1, "phase": "coding", "failing": False}]))
    with pytest.raises(ValueError, match="failing"):
        pic.load_labels(_labels(tmp_path, [{"transcript": "t", "upto": 1, "phase": "edit", "failing": "no"}]))


def _cli(*args):
    return subprocess.run([sys.executable, "-m", "mcm_engine.cli", "hook-picture", *args], capture_output=True,
                          text=True, encoding="utf-8", cwd=str(REPO))


def test_cli_samples_to_a_file_then_scores_it_and_gates_on_the_floors(tmp_path):
    t = write(tmp_path / "s.jsonl", SESSION)
    out = tmp_path / "points.jsonl"
    p = _cli("--sample", "6", "--out", str(out), str(t))
    assert p.returncode == 0, p.stderr
    points = [json.loads(line) for line in out.read_text(encoding="utf-8").split("\n") if line.strip()]
    assert len(points) == 6
    table = {}
    for point, (phase, failing) in zip(points, WANT):
        point["phase"], point["failing"] = phase, failing
        table[str(point["upto"])] = [phase, 1 if failing else 0]
    table[str(points[0]["upto"])] = ["wrap-up", 0]
    labels = _labels(tmp_path, points)
    hook = " ".join(_fake_hook(tmp_path, table))
    ok = _cli("--labels", str(labels), "--hook-cmd", hook, "--min-phase", "0.8", "--min-failing", "1.0", "--json")
    assert ok.returncode == 0, ok.stdout + ok.stderr
    assert json.loads(ok.stdout)["phase_agree"] == 5
    assert _cli("--labels", str(labels), "--hook-cmd", hook, "--min-phase", "0.9").returncode == 1
    assert _cli("--labels", str(tmp_path / "none.jsonl"), "--hook-cmd", hook).returncode == 2
    assert _cli(str(t)).returncode == 2


@pytest.mark.skipif(not shutil.which("go"), reason="no go toolchain")
def test_the_go_hook_agrees_with_the_labels_of_a_known_session(tmp_path):
    binary = tmp_path / ("mcm-hook.exe" if os.name == "nt" else "mcm-hook")
    b = subprocess.run(["go", "build", "-o", str(binary), "."], cwd=str(REPO / "hook"), capture_output=True, text=True,
                       encoding="utf-8", env={**os.environ, "CGO_ENABLED": "0"})
    assert b.returncode == 0, b.stderr
    t = write(tmp_path / "s.jsonl", SESSION)
    points = pic.sample([t], per_session=6, seed=1)
    for point, (phase, failing) in zip(points, WANT):
        point["phase"], point["failing"] = phase, failing
    rep = pic.score(points, [str(binary)])
    assert rep["misses"] == [] and rep["phase_agreement"] == 1.0 and rep["failing_agreement"] == 1.0
    assert rep["max_ms"] < 2000


def test_the_view_folds_heredoc_bodies_so_the_commands_after_them_show(tmp_path):
    body = "\n".join(f"line {i} of the new test file" for i in range(60))
    cmd = f"cat > tests/test_a.py <<'EOF'\n{body}\nEOF\nuv run pytest tests/test_a.py -q 2>&1 | tail -3"
    t = write(tmp_path / "s.jsonl", [ask("x"), use("a", command=cmd), res("a", "1 failed")])
    (point,) = pic.sample([t], per_session=1, seed=1)
    call = next(line for line in point["view"] if line.startswith("CALL Bash"))
    assert "cat > tests/test_a.py <<'EOF' [60 lines]" in call and "uv run pytest tests/test_a.py -q" in call
    assert "line 3 of" not in call
