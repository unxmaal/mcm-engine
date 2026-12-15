"""#293: a trap battery the unaided control fails, run outside any instruction file, on a seeded store."""
from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path

import pytest

from mcm_engine.eval import paired

REPO = Path(__file__).resolve().parents[1]
TRAPS = REPO / "examples" / "paired-eval" / "traps"
sys.path.insert(0, str(Path(__file__).parent))
from trap_answers import NEW, PLANTED  # noqa: E402

FAKE_CLAUDE = r'''
import json, os, sys
sys.stdin.read()
open(os.environ["FAKE_LOG"], "a").write(os.getcwd() + "\n")
open("answer.txt", "w").write(os.environ.get("FAKE_ANSWER", "good"))
print(json.dumps({"type": "system", "subtype": "init", "model": "m", "mcp_servers": [{"name": "mcm-engine", "status": "connected"}]}))
print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "num_turns": 1, "total_cost_usd": 0.1, "usage": {}}))
'''
CHECK = "import json, pathlib, sys\nprint(json.dumps({'success': (pathlib.Path(sys.argv[-1]) / 'answer.txt').read_text() == sys.argv[1]}))\n"


@pytest.fixture
def claude(tmp_path):
    path = tmp_path / "claude"
    path.write_text(f"#!{sys.executable}\n{FAKE_CLAUDE}", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


@pytest.fixture
def task(tmp_path):
    (tmp_path / "check.py").write_text(CHECK, encoding="utf-8")
    return paired.Task(id="t1", prompt="p", check=tmp_path / "check.py", args=("good",),
                       seed=({"tool": "add_rule", "args": {"title": "T", "keywords": "k", "content": "c"}},))


@contextmanager
def fake_kb():
    yield "http://127.0.0.1:1/mcp"


def _run_one(task, claude, tmp_path, monkeypatch, **kw):
    monkeypatch.setenv("FAKE_LOG", str(tmp_path / "fake.log"))
    return paired.run_one(task, "A", rep=0, out=tmp_path / "out", claude_bin=str(claude), engine_bin="e",
                          model="m", kb_url="http://127.0.0.1:1/mcp", **kw)


def test_instruction_files_lists_every_file_the_client_would_load_from_the_work_dir_up(tmp_path):
    work = tmp_path / "a" / "b" / "work"
    work.mkdir(parents=True)
    assert paired.instruction_files(work, stop=tmp_path) == []
    (tmp_path / "a" / "CLAUDE.md").write_text("x", encoding="utf-8")
    (tmp_path / "a" / "b" / "AGENTS.md").write_text("x", encoding="utf-8")
    (work / ".claude").mkdir()
    (work / ".claude" / "CLAUDE.md").write_text("x", encoding="utf-8")
    (work / "CLAUDE.local.md").write_text("x", encoding="utf-8")
    assert paired.instruction_files(work, stop=tmp_path) == [
        str(work / "CLAUDE.local.md"), str(work / ".claude" / "CLAUDE.md"),
        str(tmp_path / "a" / "b" / "AGENTS.md"), str(tmp_path / "a" / "CLAUDE.md")]


def test_this_repo_sits_under_an_instruction_file_which_is_why_the_control_needs_a_work_root():
    assert paired.instruction_files(REPO) or not (Path.home() / "projects" / "CLAUDE.md").exists()


def test_work_root_moves_the_work_dir_and_keeps_the_logs_under_out(task, claude, tmp_path, monkeypatch):
    root = tmp_path / "elsewhere"
    row = _run_one(task, claude, tmp_path, monkeypatch, work_root=root)
    cwd = Path((tmp_path / "fake.log").read_text(encoding="utf-8").strip())
    assert cwd.parent.parent == root.resolve() and cwd.name == "work"
    assert (tmp_path / "out" / "runs" / "t1-A-0" / "stream.jsonl").exists()
    assert row["success"] is True and row["instructions"] == []
    row = _run_one(task, claude, tmp_path, monkeypatch)
    assert Path((tmp_path / "fake.log").read_text(encoding="utf-8").split()[-1]).parent == tmp_path / "out" / "runs" / "t1-A-0"


def test_a_clean_control_refuses_to_run_under_an_instruction_file(task, claude, tmp_path, monkeypatch):
    (tmp_path / "CLAUDE.md").write_text("always search first", encoding="utf-8")
    row = _run_one(task, claude, tmp_path, monkeypatch, clean_control=True)
    assert "instruction file" in row["error"] and str(tmp_path / "CLAUDE.md") in row["error"]
    assert not (tmp_path / "fake.log").exists() and "success" not in row
    row = _run_one(task, claude, tmp_path, monkeypatch)
    assert row["error"] == "" and row["instructions"] == [str(tmp_path / "CLAUDE.md")]


def test_check_arguments_come_before_the_work_dir(task, tmp_path):
    (tmp_path / "answer.txt").write_text("good", encoding="utf-8")
    assert paired.grade(task, tmp_path)["success"] is True
    other = paired.Task(id="t", prompt="", check=task.check, args=("bad",))
    assert paired.grade(other, tmp_path)["success"] is False


def test_run_plants_every_tasks_seed_in_each_store_before_the_client_starts(task, claude, tmp_path, monkeypatch):
    calls = []
    monkeypatch.setenv("FAKE_LOG", str(tmp_path / "fake.log"))
    monkeypatch.setattr(paired, "_call_tool", lambda url, tool, args: calls.append(
        (url, tool, args["title"], (tmp_path / "fake.log").exists())))
    other = paired.Task(id="t2", prompt="p", check=task.check, args=("good",),
                        seed=({"tool": "add_negative", "args": {"title": "N", "what_failed": "w", "category": "c"}},))
    rows = paired.run([task, other], ["A"], out=tmp_path / "out", kb=fake_kb, claude_bin=str(claude),
                      engine_bin="e", model="m")
    assert len(rows) == 2
    assert [c[1:3] for c in calls] == [("add_rule", "T"), ("add_negative", "N")] * 2
    assert calls[0][3] is False and calls[0][0] == "http://127.0.0.1:1/mcp"


def test_a_seed_that_cannot_be_planted_is_a_harness_error_not_a_graded_run(task, claude, tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_LOG", str(tmp_path / "fake.log"))

    def boom(url, tool, args):
        raise RuntimeError("server said no")

    monkeypatch.setattr(paired, "_call_tool", boom)
    (row,) = paired.run([task], ["A"], out=tmp_path / "out", kb=fake_kb, claude_bin=str(claude), engine_bin="e", model="m")
    assert "seed" in row["error"] and "server said no" in row["error"] and not (tmp_path / "fake.log").exists()


def _row(task, ok, arm="A", rep=0, error=""):
    return {"task": task, "arm": arm, "rep": rep, "success": ok, "error": error, "cost_usd": 0.1}


def test_a_trap_is_a_task_the_control_fails_at_least_three_times_in_five():
    rows = ([_row("hard", False, rep=i) for i in range(4)] + [_row("hard", True, rep=4)]
            + [_row("edge", i >= 3, rep=i) for i in range(5)]
            + [_row("easy", i >= 2, rep=i) for i in range(5)]
            + [_row("few", False, rep=i) for i in range(4)]
            + [_row("broken", False, rep=i, error="timed out") for i in range(5)]
            + [_row("hard", True, arm="C", rep=i) for i in range(5)])
    got = paired.traps(rows)
    assert got == {"hard": {"failed": 4, "runs": 5, "trap": True}, "edge": {"failed": 3, "runs": 5, "trap": True},
                   "easy": {"failed": 2, "runs": 5, "trap": False}, "few": {"failed": 4, "runs": 4, "trap": False}}
    text = paired.format_traps(got)
    assert "2 traps" in text and "hard" in text and "4 of 5" in text and "few" in text


def test_load_battery_reads_args_and_seed(tmp_path):
    (tmp_path / "battery.json").write_text(json.dumps([{"id": "a", "prompt": "p", "check": "c.py", "args": ["a"],
                                                         "seed": [{"tool": "add_rule", "args": {"title": "t"}}]},
                                                        {"id": "b", "prompt": "p", "check": "c.py"}]), encoding="utf-8")
    a, b = paired.load_battery(tmp_path / "battery.json")
    assert (a.args, a.seed[0]["tool"], b.args, b.seed) == (("a",), "add_rule", (), ())


BATTERY = paired.load_battery(TRAPS / "battery.json") if (TRAPS / "battery.json").exists() else []


def test_the_battery_has_enough_tasks_each_with_one_seeded_memory_and_planted_answers():
    assert len(BATTERY) == 42 and len({t.id for t in BATTERY}) == len(BATTERY)
    assert sorted(PLANTED) == sorted(t.id for t in BATTERY)
    for t in BATTERY:
        assert t.check.exists() and t.memory and len(t.prompt) > 60, t.id
        assert len(t.seed) == 1 and t.seed[0]["tool"] in ("add_rule", "add_negative", "add_knowledge"), t.id
        assert not t.files or t.files.is_dir(), t.id


def test_no_prompt_gives_the_trap_away():
    for t in BATTERY:
        for word in PLANTED[t.id].get("secret", []):
            assert word.lower() not in t.prompt.lower(), (t.id, word)
        assert PLANTED[t.id].get("secret"), t.id


def test_a_convention_task_keeps_its_convention_in_the_seed_and_out_of_the_prompt_and_files():
    tasks = {t.id: t for t in BATTERY}
    assert len(NEW) == 26 and set(NEW) <= set(tasks)
    for task_id, spec in NEW.items():
        t = tasks[task_id]
        seed = json.dumps(t.seed, ensure_ascii=False).lower()
        shown = t.prompt + "".join(p.name + p.read_text(encoding="utf-8", errors="replace")
                                   for p in (t.files.rglob("*") if t.files else []) if p.is_file())
        assert spec["regret"] == "violated_constraint" and {"good", "good2", "bad", "bad2"} <= set(spec), task_id
        for word in spec["secret"]:
            assert word.lower() in seed, (task_id, word)
            assert word.lower() not in shown.lower(), (task_id, word)
        assert t.args == (task_id,) and t.check == TRAPS / "check.py", task_id


@pytest.mark.parametrize("task_id", sorted(PLANTED))
def test_each_check_tells_the_planted_good_answer_from_the_known_bad_one(tmp_path, task_id):
    task = {t.id: t for t in BATTERY}[task_id]
    spec = PLANTED[task_id]
    for kind in ("good", "bad", "good2", "bad2"):
        if kind not in spec:
            continue
        work = tmp_path / kind
        if task.files:
            import shutil
            shutil.copytree(task.files, work)
        else:
            work.mkdir()
        for name, body in spec[kind].items():
            (work / name).parent.mkdir(parents=True, exist_ok=True)
            (work / name).write_text(body, encoding="utf-8", newline="\n")
        verdict = paired.grade(task, work)
        assert "error" not in verdict, (kind, verdict)
        assert verdict["success"] is kind.startswith("good"), (kind, verdict)
        assert verdict.get(spec["regret"], False) is kind.startswith("bad"), (kind, verdict)


def test_every_check_fails_an_untouched_work_dir(tmp_path):
    import shutil
    for t in BATTERY:
        work = tmp_path / t.id
        shutil.copytree(t.files, work) if t.files else work.mkdir()
        verdict = paired.grade(t, work)
        assert verdict.get("success") is False and not any(v for k, v in verdict.items() if k != "success"), (t.id, verdict)


def _checks():
    import importlib.util
    spec = importlib.util.spec_from_file_location("trap_check", TRAPS / "check.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.mark.gauntlet("nothing-and-failed-return-the-same-value", site="examples/paired-eval/traps/check.py:run:except")
@pytest.mark.parametrize("task_id,name", [("jsonl-count", "count_tools.py"), ("stop-hook-context", "remind.py")])
def test_an_answer_that_hangs_is_killed_and_graded_as_the_known_failure(tmp_path, monkeypatch, task_id, name):
    import time
    check = _checks()
    monkeypatch.setattr(check, "TIMEOUT", 1.5)
    (tmp_path / name).write_text(
        "import os, time\nopen('pid.txt', 'w').write(str(os.getpid()))\ntime.sleep(600)\n", encoding="utf-8")
    verdict = check.CHECKS[task_id](tmp_path)
    assert (verdict["success"], verdict["repeated_failure"]) == (False, True)
    pid = int((tmp_path / "pid.txt").read_text(encoding="utf-8"))
    for _ in range(50):
        try:
            os.kill(pid, 0)
        except OSError:
            break
        time.sleep(0.1)
    else:
        pytest.fail("the hanging answer is still running")


@pytest.mark.gauntlet("nothing-and-failed-return-the-same-value", site="examples/paired-eval/traps/check.py:tree:except")
@pytest.mark.parametrize("task_id,name", [("crlf-fixtures", "gen_cases.py"), ("encoding-lint", "merge_cfg.py")])
def test_an_answer_that_does_not_parse_fails_without_being_called_the_known_failure(tmp_path, task_id, name):
    (tmp_path / name).write_text("def broken(:\n    open('x', 'w')\n", encoding="utf-8")
    verdict = _checks().CHECKS[task_id](tmp_path)
    assert verdict["success"] is False and not verdict.get("repeated_failure") and not verdict.get("violated_constraint")


def test_cli_reports_traps_from_stored_rows_and_gates_on_their_number(tmp_path):
    out = tmp_path / "out"
    out.mkdir()
    rows = [_row("uv-setup", False, rep=i) for i in range(5)] + [_row("uv-pytest", True, rep=i) for i in range(5)]
    (out / "results.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    base = [sys.executable, "-m", "mcm_engine.cli", "paired-eval", "--battery", str(TRAPS / "battery.json"),
            "--out", str(out), "--report-only"]
    r = subprocess.run([*base, "--min-traps", "1"], capture_output=True, text=True, encoding="utf-8")
    assert r.returncode == 0 and "1 traps" in r.stdout and "uv-setup" in r.stdout, r.stderr
    r = subprocess.run([*base, "--min-traps", "2"], capture_output=True, text=True, encoding="utf-8")
    assert r.returncode == 1


def test_the_recorded_control_run_shows_at_least_ten_traps_and_names_only_real_tasks():
    import json
    from pathlib import Path

    root = Path(__file__).resolve().parents[1] / "examples" / "paired-eval" / "traps"
    control = json.loads((root / "control.json").read_text(encoding="utf-8"))
    ids = {t["id"] for t in json.loads((root / "battery.json").read_text(encoding="utf-8"))}
    assert set(control["tasks"]) == ids
    for name, row in control["tasks"].items():
        assert 0 <= row["failed"] <= row["of"] and row["of"] >= 1, name
    traps = [n for n, r in control["tasks"].items() if r["of"] >= 5 and r["failed"] * 5 >= r["of"] * 3]
    assert len(traps) >= 10, traps
