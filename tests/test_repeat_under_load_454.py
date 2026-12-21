"""#454: the runner that repeats a command while the CPUs are busy counts what failed and leaves nothing running."""
from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
SPEC = importlib.util.spec_from_file_location("repeat_under_load", REPO / "scripts" / "repeat_under_load.py")
runner = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(runner)

ODD_FAILS = "import os, sys; print('run', os.environ['REPEAT_INDEX']); sys.exit(int(os.environ['REPEAT_INDEX']) % 2)"


def test_failed_runs_are_counted_and_their_output_kept(tmp_path):
    got = runner.repeat([sys.executable, "-c", ODD_FAILS], times=6, jobs=3, load=2, keep=tmp_path / "bad", limit=60)
    assert (got["passed"], got["failed"], got["timeout"], got["bad"]) == (3, 3, 0, [1, 3, 5])
    assert sorted(p.name for p in (tmp_path / "bad").iterdir()) == [f"run-{i}.failed.log" for i in (1, 3, 5)]
    assert (tmp_path / "bad" / "run-3.failed.log").read_text(encoding="utf-8").strip() == "run 3"


@pytest.mark.gauntlet("a-fact-about-the-harness-recorded-as-a-verdict-on-the-subject",
                      site="scripts/repeat_under_load.py:one")
def test_a_run_that_does_not_end_is_its_own_verdict_not_a_failure(tmp_path):
    got = runner.repeat([sys.executable, "-c", "import time; time.sleep(600)"], times=1, jobs=1, load=0,
                        keep=tmp_path / "bad", limit=1)
    assert (got["passed"], got["failed"], got["timeout"]) == (0, 0, 1)
    assert [p.name for p in (tmp_path / "bad").iterdir()] == ["run-0.timeout.log"]


def test_the_spinning_processes_end_with_the_runner_even_when_it_fails(tmp_path, monkeypatch):
    started = []
    real = runner.hogs
    monkeypatch.setattr(runner, "hogs", lambda count: started.extend(real(count)) or started)
    got = runner.repeat([sys.executable, "-c", "pass"], times=2, jobs=1, load=3, keep=tmp_path, limit=60)
    assert got["passed"] == 2 and len(started) == 3 and all(p.poll() is not None for p in started)
    started.clear()
    monkeypatch.setattr(runner, "one", lambda *a: 1 / 0)
    try:
        runner.repeat(["x"], times=1, jobs=1, load=2, keep=tmp_path, limit=60)
    except ZeroDivisionError:
        pass
    assert len(started) == 2 and all(p.poll() is not None for p in started)


def test_the_command_line_exits_nonzero_when_any_run_failed(tmp_path):
    script = str(REPO / "scripts" / "repeat_under_load.py")
    bad = subprocess.run([sys.executable, script, "--times", "2", "--load", "1", "--keep", str(tmp_path / "k"), "--",
                          sys.executable, "-c", ODD_FAILS], capture_output=True, text=True, timeout=120)
    assert bad.returncode == 1 and "1 passed, 1 failed, 0 did not end, of 2 runs" in bad.stdout, bad
    good = subprocess.run([sys.executable, script, "--times", "2", "--load", "1", "--keep", str(tmp_path / "k"), "--",
                           sys.executable, "-c", "pass"], capture_output=True, text=True, timeout=120)
    assert good.returncode == 0 and "2 passed, 0 failed" in good.stdout, good
    none = subprocess.run([sys.executable, script], capture_output=True, text=True, timeout=120)
    assert none.returncode == 2 and "no command given" in none.stderr
