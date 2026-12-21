"""#404: on every CI platform the system's own scheduler checks the entry and fires it, and a test that
did not run there fails the job. A skip is not a pass."""
import json
import re
import subprocess
import sys
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parent.parent
SCRIPT = REPO / "scripts" / "ci_ran.py"
CI = yaml.safe_load((REPO / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
NAMES = ["TestOnACIRunnerTheSystemsOwnCheckerTakesTheEntry", "TestOnACIRunnerTheSchedulerFiresARunAndRemoveLeavesNothing"]


def _events(*rows):
    return "".join(json.dumps({"Package": "mcm-hook", **row}) + "\n" for row in rows)


def _ran(tmp_path, text, *names):
    log = tmp_path / "go.json"
    log.write_text(text, encoding="utf-8")
    return subprocess.run([sys.executable, str(SCRIPT), str(log), *names], capture_output=True, text=True, timeout=60)


def test_a_test_that_passed_is_shown_with_its_own_lines(tmp_path):
    done = _ran(tmp_path, _events(
        {"Action": "run", "Test": "TestA"},
        {"Action": "output", "Test": "TestA", "Output": "    x_test.go:9: FIRED on linux\n"},
        {"Action": "output", "Test": "TestA", "Output": "--- PASS: TestA (1.50s)\n"},
        {"Action": "pass", "Test": "TestA", "Elapsed": 1.5},
        {"Action": "pass", "Elapsed": 2.0}), "TestA")
    assert done.returncode == 0, done.stderr
    assert "--- PASS: TestA (1.50s)" in done.stdout and "FIRED on linux" in done.stdout


def test_a_skip_is_not_a_pass(tmp_path):
    done = _ran(tmp_path, _events(
        {"Action": "run", "Test": "TestA"},
        {"Action": "output", "Test": "TestA", "Output": "--- SKIP: TestA (0.00s)\n"},
        {"Action": "skip", "Test": "TestA", "Elapsed": 0},
        {"Action": "pass", "Elapsed": 0.1}), "TestA")
    assert done.returncode == 1
    assert "TestA did not pass here: skip" in done.stderr


def test_a_test_that_never_ran_fails_the_job(tmp_path):
    done = _ran(tmp_path, _events({"Action": "run", "Test": "TestB"}, {"Action": "pass", "Test": "TestB", "Elapsed": 0}), "TestA", "TestB")
    assert done.returncode == 1
    assert "TestA did not pass here: it never ran" in done.stderr


def test_a_failure_fails_the_job_and_its_output_is_shown(tmp_path):
    done = _ran(tmp_path, _events(
        {"Action": "run", "Test": "TestA"},
        {"Action": "output", "Test": "TestA", "Output": "    x_test.go:3: launchctl said no\n"},
        {"Action": "fail", "Test": "TestA", "Elapsed": 0.2}), "TestA")
    assert done.returncode == 1
    assert "launchctl said no" in done.stdout and "TestA did not pass here: fail" in done.stderr


def test_a_log_that_is_empty_or_not_go_test_json_fails_the_job(tmp_path):
    assert _ran(tmp_path, "", "TestA").returncode == 1
    done = _ran(tmp_path, "FAIL\tmcm-hook [build failed]\n", "TestA")
    assert done.returncode == 1 and "build failed" in done.stdout


def test_no_names_is_a_usage_error_not_a_pass(tmp_path):
    assert _ran(tmp_path, _events({"Action": "pass", "Elapsed": 0})).returncode == 2


def _step():
    found = [s for s in CI["jobs"]["go-hook"]["steps"] if "ci_ran.py" in str(s.get("run", ""))]
    assert len(found) == 1, "one step of the Go hook job runs the scheduler tests and checks that they passed"
    return found[0]


def test_the_go_hook_job_runs_the_scheduler_tests_by_name_on_every_platform():
    step = _step()
    run = " ".join(step["run"].split())
    assert "if" not in step, "the step runs on all three platforms"
    assert set(CI["jobs"]["go-hook"]["strategy"]["matrix"]["os"]) == {"ubuntu-latest", "macos-latest", "windows-latest"}
    assert step["env"]["SCHEDULER_FIRES_HERE"] == "yes"
    assert re.search(r"go test -timeout \d+s -count=1 -json -run '\^TestOnACIRunner' \. > \"\$RUNNER_TEMP/ci-log/scheduler\.json\"", run), run
    checked = re.search(r"python scripts/ci_ran\.py \"\$RUNNER_TEMP/ci-log/scheduler\.json\" (.*)$", run)
    assert checked and checked.group(1).split() == NAMES


def test_each_named_test_is_a_test_and_no_other_takes_the_name():
    text = "".join(p.read_text(encoding="utf-8") for p in sorted((REPO / "hook").glob("*_test.go")))
    assert sorted(re.findall(r"^func (TestOnACIRunner\w+)\(t \*testing\.T\)", text, re.M)) == sorted(NAMES)


def test_on_a_runner_neither_test_can_skip_for_want_of_a_tool():
    text = (REPO / "hook" / "schedule_live_test.go").read_text(encoding="utf-8")
    assert len(re.findall(r"\bt\.Skip", text)) == 2, "one skip each, and only off the runner"
    assert "LookPath" not in text, "a missing checker is a failure on a runner, not a reason to pass"
    for name in NAMES:
        body = text.split(f"func {name}(", 1)[1]
        first = body.split("}", 1)[0]
        assert "onRunner()" in first and "t.Skip" in first, name
        assert "t.Skip" not in body.split("}", 1)[1].split("\nfunc ", 1)[0], name
