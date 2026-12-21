"""#477: a CI job that did not finish says why, and a wait that does not end names itself before the job limit."""
import json
import re
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest
import yaml

from .test_ci_rerun_345 import MACOS, POSIX, R, SCRIPT, _answers, _calls, _fake, _mod

REPO = Path(__file__).resolve().parent.parent
CI = yaml.safe_load((REPO / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
NO_RUNNER = "The job was not acquired by Runner of type hosted even after multiple attempts"
OVER = "The job has exceeded the maximum execution time of 15m0s"


def _job(**kw):
    return {"id": 7, "name": "Go hook (macos-latest)", "conclusion": "cancelled", "runner_name": "", "steps": [],
            "started_at": "2026-12-21T09:03:16Z", "completed_at": "2026-12-21T09:18:18Z", **kw}


def _step(name, conclusion, start, end=None, status="completed"):
    return {"name": name, "status": status, "conclusion": conclusion, "started_at": start, "completed_at": end}


# --- why a job did not finish -------------------------------------------------

def test_a_job_no_runner_took_says_so_and_how_long_it_waited():
    said = _mod().explain(_job(), [NO_RUNNER])
    assert said == f"Go hook (macos-latest): cancelled, no runner took it in 902 s, no step ran. GitHub: {NO_RUNNER}"


def test_a_job_cancelled_inside_a_step_names_the_step_and_its_time():
    steps = [_step("Set up job", "success", "2026-12-21T09:03:18Z", "2026-12-21T09:03:20Z"),
             _step("Build the hook", "cancelled", "2026-12-21T09:04:18Z", "2026-12-21T09:18:18Z"),
             _step("Time the hook", "skipped", None)]
    said = _mod().explain(_job(runner_name="GitHub Actions 3", steps=steps), [OVER])
    assert said == f'Go hook (macos-latest): cancelled in step "Build the hook" after 840 s there, 902 s in all. GitHub: {OVER}'


def test_a_step_still_running_when_the_job_ended_is_the_one_named():
    steps = [_step("Set up job", "success", "2026-12-21T09:03:18Z", "2026-12-21T09:03:20Z"),
             _step("Sync dev dependencies", None, "2026-12-21T09:03:28Z", status="in_progress")]
    said = _mod().explain(_job(runner_name="GitHub Actions 3", steps=steps), [])
    assert said == 'Go hook (macos-latest): cancelled in step "Sync dev dependencies" after 890 s there, 902 s in all. GitHub said nothing'


def test_a_failed_job_names_its_failed_step():
    steps = [_step("Set up job", "success", "2026-12-21T09:03:18Z", "2026-12-21T09:03:20Z"),
             _step("Build the hook", "failure", "2026-12-21T09:04:18Z", "2026-12-21T09:06:18Z"),
             _step("Keep the test output", "success", "2026-12-21T09:06:18Z", "2026-12-21T09:06:20Z")]
    said = _mod().explain(_job(conclusion="failure", runner_name="GitHub Actions 3", steps=steps,
                               completed_at="2026-12-21T09:06:21Z"), ["Process completed with exit code 1."])
    assert said.startswith('Go hook (macos-latest): failure in step "Build the hook" after 120 s there, 185 s in all. GitHub: Process')


def test_a_runner_that_ran_no_step_is_not_called_a_missing_runner():
    said = _mod().explain(_job(runner_name="GitHub Actions 3"), [])
    assert "no runner" not in said and "before its first step" in said


@POSIX
def test_the_command_goes_through_every_attempt_and_says_why_each_unfinished_job_stopped(tmp_path):
    rid = 50765838867
    first = [_job(), _job(id=8, name="Go hook (ubuntu-latest)", conclusion="success", runner_name="GitHub Actions 1")]
    second = [_job(id=9, conclusion="success", runner_name="GitHub Actions 2")]
    answers = {
        f"api repos/{R}/actions/runs/{rid}": {"id": rid, "run_attempt": 2},
        f"api repos/{R}/actions/runs/{rid}/attempts/1/jobs?per_page=100": {"total_count": 2, "jobs": first},
        f"api repos/{R}/actions/runs/{rid}/attempts/2/jobs?per_page=100": {"total_count": 1, "jobs": second},
        f"api repos/{R}/check-runs/7/annotations": [{"message": NO_RUNNER}, {"message": "Due to capacity constraints,\nmacOS may wait."}],
    }
    env = _fake(tmp_path, answers)
    p = subprocess.run([sys.executable, "-I", "-S", str(SCRIPT), str(rid), "--why"], env=env, capture_output=True, text=True)
    assert p.returncode == 0, p.stderr
    assert p.stdout.splitlines() == [
        f"run {rid} attempt 1: Go hook (macos-latest): cancelled, no runner took it in 902 s, no step ran. "
        f"GitHub: {NO_RUNNER} / Due to capacity constraints, macOS may wait.",
        f"run {rid} attempt 2: every job finished",
    ]
    assert not any(c[:2] == ["run", "rerun"] for c in _calls(tmp_path)), "asking why reruns nothing"


@POSIX
def test_the_rerun_says_what_github_said_about_the_job_it_reruns(tmp_path):
    rid, answers = _answers("main_no_runner")
    job = next(j for j in answers[f"api repos/{R}/actions/runs/{rid}/attempts/1/jobs?per_page=100"]["jobs"] if j["name"] == MACOS)
    answers[f"api repos/{R}/check-runs/{job['id']}/annotations"] = [{"message": NO_RUNNER}]
    env = _fake(tmp_path, answers)
    p = subprocess.run([sys.executable, "-I", "-S", str(SCRIPT), str(rid)], env=env, capture_output=True, text=True)
    assert p.returncode == 0, p.stderr
    assert p.stdout.splitlines()[0] == f"run {rid}: rerun, cancelled before a runner took it: {MACOS}"
    assert NO_RUNNER in p.stdout.splitlines()[1] and p.stdout.splitlines()[1].startswith(f"run {rid} attempt 1: {MACOS}: cancelled")


# --- the workflow ---------------------------------------------------------------

def _pytest_jobs():
    return {name: job for name, job in CI["jobs"].items()
            if any("python -m pytest" in str(s.get("run", "")) for s in job["steps"])}


def test_every_job_that_runs_tests_is_found():
    assert set(_pytest_jobs()) >= {"embedded", "go-hook", "embedded-py312", "cross-adapter"}


@pytest.mark.parametrize("name", sorted(_pytest_jobs()))
def test_a_test_step_ends_before_its_job_does_and_its_output_is_kept_when_it_does_not_pass(name):
    job = CI["jobs"][name]
    kept = [s for s in job["steps"] if str(s.get("uses", "")).startswith("actions/upload-artifact@") and "ci-log" in str(s["with"]["path"])]
    assert len(kept) == 1, "one step uploads ci-log/"
    assert "failure()" in kept[0]["if"] and "cancelled()" in kept[0]["if"]
    assert "github.run_attempt" in kept[0]["with"]["name"], "a rerun must not replace the first attempt's output"
    if "matrix" in job.get("strategy", {}):
        assert "matrix." in kept[0]["with"]["name"]
    for step in job["steps"]:
        if "python -m pytest" not in str(step.get("run", "")):
            continue
        assert step.get("timeout-minutes", 10 ** 6) < job["timeout-minutes"], step["name"]
        assert step.get("shell") == "bash", "tee and pipefail are bash's; Windows would use PowerShell"
        assert re.search(r"python -m pytest\b[^|]*2>&1 \| tee ci-log/\S+", " ".join(step["run"].split()).replace("\\ ", "")), step["name"]
        assert job["steps"].index(step) < job["steps"].index(kept[0])


def test_every_step_of_the_go_hook_job_has_its_own_limit_under_the_jobs():
    job = CI["jobs"]["go-hook"]
    for step in job["steps"]:
        label = step.get("name") or step.get("uses")
        assert 0 < step.get("timeout-minutes", 0) < job["timeout-minutes"], label


def _go_test_limit(line):
    m = re.search(r"-timeout[=\", ]+(\d+)s\b", line)
    return int(m.group(1)) if m else None


def test_the_scan_reads_a_limit_and_misses_none():
    assert _go_test_limit('run([GO, "test", "-timeout", "240s", "./..."])') == 240
    assert _go_test_limit('_go("test", "-timeout=90s")') == 90
    assert _go_test_limit('_go("test", "./...")') is None


def test_every_go_test_a_python_test_starts_has_a_limit_under_the_thread_dump_and_the_step():
    dump = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))["tool"]["pytest"]["ini_options"]["faulthandler_timeout"]
    shortest = min(s["timeout-minutes"] for job in _pytest_jobs().values() for s in job["steps"]
                   if "python -m pytest" in str(s.get("run", "")))
    assert dump < shortest * 60, "the dump must land before the step is stopped"
    found = {}
    for path in sorted((REPO / "tests").glob("*.py")):
        if path.name == Path(__file__).name:
            continue
        for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if re.search(r'(\bGO|"go"),\s*"test"|_go\("test"', line):
                found[f"{path.name}:{n}"] = _go_test_limit(line)
    assert len(found) >= 4, found
    assert {k: v for k, v in found.items() if v is None or v >= dump} == {}


# --- the Go tests' own children ---------------------------------------------------

def _children(text):
    bare = [n for n, line in enumerate(text.splitlines(), 1) if re.search(r"\bexec\.Command\(", line)]
    with_end = len(re.findall(r"\bexec\.CommandContext\(", text))
    return bare, with_end, len(re.findall(r"\.WaitDelay\s*=", text))


def test_the_scan_tells_a_child_with_an_end_from_one_without():
    assert _children('cmd := exec.Command("git")\n') == ([1], 0, 0)
    assert _children('cmd := exec.CommandContext(ctx, "git")\ncmd.WaitDelay = time.Second\n') == ([], 1, 1)


@pytest.mark.gauntlet("a-wait-with-no-deadline-owner-or-end-state", site="hook/ruminate_hard_test.go:startHelper")
def test_no_go_test_starts_a_process_without_a_deadline():
    found, started = {}, 0
    for path in sorted((REPO / "hook").glob("*_test.go")):
        bare, with_end, delays = _children(path.read_text(encoding="utf-8"))
        started += with_end
        if bare or delays < with_end:
            found[path.name] = {"exec.Command": bare, "CommandContext": with_end, "WaitDelay": delays}
    assert started >= 2, "the scan found no child process at all"
    assert found == {}
