"""hook-fixes: fixes the Go hook's session picture finds in transcripts, scored against labels (#299)."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from mcm_engine import cli
from mcm_engine.eval import fixes

REPO = Path(__file__).resolve().parents[1]
GO = shutil.which("go")
pytestmark = pytest.mark.skipif(GO is None, reason="needs the Go toolchain")


def use(tid, name="Bash", **inp):
    return {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": tid, "name": name, "input": inp}]}}


def res(tid, text="ok", is_error=False):
    return {"type": "user", "message": {"content": [
        {"type": "tool_result", "tool_use_id": tid, "content": text, "is_error": is_error}]}}


def write(path, records):
    path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8", newline="\n")
    return path


def cycle(n, store=False):
    out = [use(f"r{n}", command=f"uv run pytest tests/test_{n}.py -q"),
           res(f"r{n}", f"Exit code 1\nFAILED tests/test_{n}.py::test_x - KeyError: 'tier'", True),
           use(f"e{n}", "Edit", file_path=f"/p/src/{n}.py"), res(f"e{n}"),
           use(f"g{n}", command=f"uv run pytest tests/test_{n}.py -q"), res(f"g{n}", "1 passed")]
    if store:
        out += [use(f"k{n}", "mcp__mcm-engine__add_rule", title="x"), res(f"k{n}")]
    return out


@pytest.fixture(scope="module")
def binary(tmp_path_factory):
    out = tmp_path_factory.mktemp("gohook299") / ("mcm-hook.exe" if os.name == "nt" else "mcm-hook")
    p = subprocess.run([GO, "build", "-o", str(out), "."], cwd=str(REPO / "hook"), capture_output=True, text=True,
                       env={**os.environ, "CGO_ENABLED": "0"})
    assert p.returncode == 0, p.stderr
    return out


@pytest.fixture
def transcript(tmp_path):
    records = [{"type": "user", "message": {"content": "fix the tests"}}] + cycle("a", store=True)
    records += [use(f"x{i}", "Read", file_path="/p/x") for i in range(3)] + cycle("b")
    for i in range(8):
        records += cycle(f"m{i}")
    return write(tmp_path / "s.jsonl", records)


def test_detect_lists_every_fix_with_the_line_it_passed_on(binary, transcript):
    got = fixes.detect([transcript], [str(binary)])
    assert len(got) == 10, "more fixes than the picture keeps at once are still all listed"
    a, b = got[0], got[1]
    assert a["transcript"] == str(transcript) and a["line"] == 7 and a["opened_line"] == 2
    assert a["stored"] is True and b["stored"] is False
    assert a["files"] == ["/p/src/a.py"] and "KeyError" in a["text"] and "pytest tests/test_a.py" in a["cmd"]
    assert b["line"] == 18


def test_score_gives_recall_against_found_fixes_and_false_drafts_against_verdicts():
    detected = [{"transcript": "t", "line": n, "stored": False} for n in (10, 50, 90)] + \
               [{"transcript": "u", "line": 10, "stored": False}]
    labels = [{"transcript": "t", "line": 10, "real": True}, {"transcript": "t", "line": 50, "real": False},
              {"transcript": "t", "found": 12, "from": 1, "to": 100}, {"transcript": "t", "found": 70, "from": 1, "to": 100},
              {"transcript": "u", "found": 400, "from": 300, "to": 500}]
    rep = fixes.score(detected, labels, tolerance=3)
    assert rep["found"] == 3 and rep["found_detected"] == 1 and rep["recall"] == pytest.approx(1 / 3)
    assert rep["judged"] == 2 and rep["false"] == 1 and rep["false_rate"] == 0.5
    assert rep["unjudged"] == 2
    assert [m["found"] for m in rep["missed"]] == [70, 400]


def test_view_is_a_compact_log_a_reader_can_label(transcript):
    text = fixes.view(transcript, 2, 7)
    lines = text.splitlines()
    assert lines[0].startswith("L2 CALL Bash: uv run pytest tests/test_a.py")
    assert "ERROR" in lines[1] and lines[1].startswith("L3 ")
    assert lines[-1].startswith("L7 ") and "1 passed" in lines[-1]


def test_sample_writes_detected_fixes_and_windows_to_label(binary, transcript, tmp_path):
    out = tmp_path / "to-label.jsonl"
    n = fixes.sample([transcript], [str(binary)], out, fixes_n=4, windows_n=1, window_lines=30, seed=1)
    rows = [json.loads(line) for line in out.read_text(encoding="utf-8").splitlines()]
    assert n == len(rows) == 5
    judged = [r for r in rows if "line" in r]
    assert len(judged) == 4 and all(r["real"] is None and "L" in r["view"] for r in judged)
    (window,) = [r for r in rows if "from" in r]
    assert window["to"] - window["from"] == 29 and window["found"] == [] and window["view"].count("\n") > 5
    assert all("cmd" not in r and "text" not in r for r in rows), "the hook's reading is not shown to the labeller"


def test_cli_prints_counts_and_fails_under_the_bars(binary, transcript, tmp_path, capsys, monkeypatch):
    labels = tmp_path / "labels.jsonl"
    labels.write_text(json.dumps({"transcript": str(transcript), "line": 7, "real": True}) + "\n" +
                      json.dumps({"transcript": str(transcript), "found": [7, 18, 3000], "from": 1, "to": 4000}) + "\n",
                      encoding="utf-8")
    argv = ["hook-fixes", str(transcript), "--hook-cmd", str(binary), "--labels", str(labels)]
    monkeypatch.setattr("sys.argv", ["mcm-engine"] + argv + ["--min-recall", "0.5", "--max-false", "0.2"])
    with pytest.raises(SystemExit) as e:
        cli.main()
    assert e.value.code == 0
    out = capsys.readouterr().out
    assert "10 fixes" in out and "1 stored" in out and "2 of 3" in out
    monkeypatch.setattr("sys.argv", ["mcm-engine"] + argv + ["--min-recall", "0.9"])
    with pytest.raises(SystemExit) as e:
        cli.main()
    assert e.value.code == 1


def test_prepared_settings_run_stop_through_the_binary_and_plain_settings_do_not():
    from mcm_engine import hookbin

    plain = hookbin.settings_snippet(Path("/opt/mcm-hook"))["hooks"]
    assert "Stop" not in plain
    snip = hookbin.settings_snippet(Path("/opt/mcm-hook"), prepared=True)["hooks"]
    (stop,) = snip["Stop"][0]["hooks"]
    assert stop["command"] == '"/opt/mcm-hook" prepared stop' and stop["timeout"] == 5 and "async" not in stop


def test_stop_reads_the_transcript_itself_and_hands_over_the_fix(binary, tmp_path):
    root = tmp_path / "proj"
    (root / ".git").mkdir(parents=True)
    (root / ".claude").mkdir()
    t = write(tmp_path / "s.jsonl", [{"type": "user", "message": {"content": "fix the tests"}}] + cycle("a"))
    event = {"hook_event_name": "Stop", "session_id": "s1", "cwd": str(root), "transcript_path": str(t)}
    env = {k: v for k, v in os.environ.items() if not k.startswith("MCM_")}
    run = lambda: subprocess.run([str(binary), "prepared", "stop"], input=json.dumps(event).encode(),
                                 capture_output=True, env=env, cwd=str(root))
    first = json.loads(run().stdout)
    assert first["decision"] == "block" and "KeyError" in first["reason"] and "add_rule" in first["reason"]
    assert run().stdout == b"", "asked twice"
    assert subprocess.run([str(binary), "stop"], input=json.dumps({**event, "session_id": "s2"}).encode(),
                          capture_output=True, env=env, cwd=str(root)).stdout == b"", "spoke without prepared mode"


def test_the_paired_eval_prepared_arm_runs_the_stop_hook():
    from mcm_engine.eval import paired

    hooks = paired.arm_settings("P", "/x/mcm-engine", "http://kb/mcp", hook_bin="/x/mcm-hook")["hooks"]
    (stop,) = hooks["Stop"][0]["hooks"]
    assert stop["command"].endswith("/x/mcm-hook prepared stop") and "async" not in stop
    assert "Stop" not in paired.arm_settings("C", "/x/mcm-engine", "http://kb/mcp")["hooks"]
