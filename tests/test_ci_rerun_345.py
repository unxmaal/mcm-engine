"""#345: a CI run whose only unfinished jobs never got a runner is rerun once."""
import copy
import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parent.parent
SCRIPT = REPO / ".github/scripts/rerun_no_runner.py"
WORKFLOW = REPO / ".github/workflows/rerun-no-runner.yml"
FIXTURES = Path(__file__).parent / "fixtures" / "ci_rerun_345"
R = "unxmaal/mcm-engine"
MACOS = "Go hook (macos-latest)"
POSIX = pytest.mark.skipif(sys.platform == "win32", reason="the workflow runs on ubuntu; the fake gh is a shebang script")


def _mod():
    spec = importlib.util.spec_from_file_location("rerun_no_runner", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _load(name):
    d = json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))
    return copy.deepcopy(d["run"]), copy.deepcopy(d["jobs"])


def _decide(name, tip=None, run_edit=None, job_edit=None, **kw):
    run, jobs = _load(name)
    if run_edit:
        run_edit(run)
    if job_edit:
        job_edit(next(j for j in jobs if j["name"] == MACOS))
    return _mod().decide(run, jobs, run["head_sha"] if tip is None else tip, **kw)


# --- the decision, over recorded attempt-1 payloads -------------------------

def test_a_zero_step_cancel_on_main_is_rerun():
    assert _decide("main_no_runner") == (True, f"cancelled before a runner took it: {MACOS}")


def test_a_zero_step_cancel_on_a_pull_request_from_this_repository_is_rerun():
    assert _decide("pr_no_runner") == (True, f"cancelled before a runner took it: {MACOS}")


def test_a_real_test_failure_is_left_alone():
    assert _decide("pr_test_failure") == (False, "Go hook (windows-latest) concluded failure")


def test_a_job_that_started_and_was_cancelled_is_left_alone():
    assert _decide("main_started_then_cancelled") == (
        False, "Cross-adapter conformance (postgres + redis + opensearch) started before it was cancelled")


def test_a_real_failure_beside_a_no_runner_cancel_is_left_alone():
    _, jobs = _load("pr_failure_and_no_runner")
    assert {"name": MACOS, "conclusion": "cancelled", "runner_name": "", "steps": []} in jobs
    assert _decide("pr_failure_and_no_runner") == (False, "Go hook (windows-latest) concluded failure")


def test_a_green_run_is_left_alone():
    assert _decide("main_green") == (False, "run concluded success")


def test_one_started_step_is_enough_to_leave_a_cancelled_job_alone():
    def edit(job):
        job["steps"] = [{"started_at": "2026-12-15T14:36:54Z"}, {"started_at": None}]
    assert _decide("main_no_runner", job_edit=edit) == (False, f"{MACOS} started before it was cancelled")


def test_a_runner_with_no_step_yet_counts_as_started():
    def edit(job):
        job["runner_name"] = "GitHub Actions 7"
    assert _decide("main_no_runner", job_edit=edit) == (False, f"{MACOS} started before it was cancelled")


@pytest.mark.parametrize("conclusion", ["timed_out", "failure", "action_required", "neutral", "a_word_github_adds_later", None])
def test_any_conclusion_nobody_listed_is_a_real_failure(conclusion):
    def edit(job):
        job["conclusion"] = conclusion
    assert _decide("main_no_runner", job_edit=edit) == (False, f"{MACOS} concluded {conclusion}")


def test_a_second_attempt_is_never_rerun():
    def edit(run):
        run["run_attempt"] = 2
    assert _decide("main_no_runner", run_edit=edit) == (False, "attempt 2 is not the first")


def test_a_pull_request_from_a_fork_is_never_rerun():
    def edit(run):
        run["head_repository"]["full_name"] = "someone/mcm-engine"
    assert _decide("pr_no_runner", run_edit=edit) == (False, "pull request from another repository (someone/mcm-engine)")


def test_a_pull_request_whose_head_repository_is_gone_is_never_rerun():
    def edit(run):
        run["head_repository"] = None
    assert _decide("pr_no_runner", run_edit=edit) == (False, "pull request from another repository (None)")


def test_a_stale_head_is_never_rerun():
    assert _decide("main_no_runner", tip="e8889a89" + "0" * 32) == (False, "head 998ef81 is not the tip e8889a8")
    assert _decide("pr_no_runner", tip="e8889a89" + "0" * 32) == (False, "head 7ed1462 is not the tip e8889a8")


def test_no_tip_means_no_rerun():
    assert _decide("pr_no_runner", tip="") == (False, "no tip to compare the head with")


def test_a_tag_push_is_not_a_push_to_the_default_branch():
    def edit(run):
        run["head_branch"] = "v6.0.0"
    assert _decide("main_no_runner", run_edit=edit) == (False, "push to v6.0.0, not to main")
    assert _decide("main_no_runner", default_branch="trunk") == (False, "push to main, not to trunk")


def test_a_push_of_a_tag_that_still_points_at_the_run_is_rerun():
    def edit(run):
        run["head_branch"] = "v6.0.0"
    assert _decide("main_no_runner", run_edit=edit, tag=True) == (True, f"cancelled before a runner took it: {MACOS}")
    assert _decide("main_no_runner", run_edit=edit, tag=True, tip="e8889a89" + "0" * 32) == (
        False, "head 998ef81 is not the tip e8889a8")


def test_other_events_are_never_rerun():
    def edit(run):
        run["event"] = "schedule"
    assert _decide("main_no_runner", run_edit=edit) == (False, "event schedule is neither a push nor a pull request")


def test_a_failed_run_with_no_cancelled_job_is_left_alone():
    run, jobs = _load("main_no_runner")
    jobs = [j for j in jobs if j["conclusion"] in ("success", "skipped")]
    assert _mod().decide(run, jobs, run["head_sha"]) == (False, "no job was cancelled")
    assert _mod().decide(run, [], run["head_sha"]) == (False, "no job was cancelled")


def test_a_cancelled_run_is_judged_like_a_failed_one():
    def edit(run):
        run["conclusion"] = "cancelled"
    assert _decide("main_no_runner", run_edit=edit)[0] is True


# --- the entry point, with a fake gh ----------------------------------------

FAKE_GH = """#!{python}
import json, os, sys
argv = sys.argv[1:]
with open(os.environ["GH_LOG"], "a", encoding="utf-8") as f:
    f.write(json.dumps(argv) + "\\n")
answers = json.load(open(os.environ["GH_ANSWERS"], encoding="utf-8"))
key = " ".join(argv)
if key not in answers:
    sys.stderr.write("fake gh: no answer for " + key + "\\n")
    sys.exit(1)
sys.stdout.write(json.dumps(answers[key]))
"""


def _answers(name, tip=None, extra_run=None):
    run, jobs = _load(name)
    rid = run["id"]
    tip = run["head_sha"] if tip is None else tip
    full_run = {**run, "actor": {"login": "x"}, "html_url": "https://example.invalid/run", **(extra_run or {})}
    full_jobs = [{**j, "html_url": "https://example.invalid/job", "steps": [{**s, "name": "n"} for s in j["steps"]]} for j in jobs]
    return rid, {
        f"api repos/{R}/actions/runs/{rid}": full_run,
        f"api repos/{R}/actions/runs/{rid}/attempts/1": {**full_run, "run_attempt": 1},
        f"api repos/{R}/actions/runs/{rid}/attempts/1/jobs?per_page=100": {"total_count": len(jobs), "jobs": full_jobs},
        f"api repos/{R}": {"default_branch": "main", "full_name": R},
        f"api repos/{R}/git/ref/heads/main": {"ref": "refs/heads/main", "object": {"sha": tip}},
        f"api --method GET repos/{R}/pulls -f state=open -f head=unxmaal:{run['head_branch']}":
            [{"number": 343, "head": {"sha": tip}}] if tip else [],
        f"run rerun {rid} --repo {R} --failed": "",
    }


def _fake(tmp_path, answers):
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    gh = bindir / "gh"
    gh.write_text(FAKE_GH.format(python=sys.executable), encoding="utf-8")
    gh.chmod(0o755)
    (tmp_path / "answers.json").write_text(json.dumps(answers), encoding="utf-8")
    (tmp_path / "gh.log").write_text("", encoding="utf-8")
    env = {"PATH": str(bindir), "GH_LOG": str(tmp_path / "gh.log"), "GH_ANSWERS": str(tmp_path / "answers.json"),
           "GH_TOKEN": "t", "GITHUB_REPOSITORY": R, "GITHUB_ACTIONS": "true"}
    return env


def _calls(tmp_path):
    return [json.loads(line) for line in (tmp_path / "gh.log").read_text(encoding="utf-8").splitlines()]


def _run(tmp_path, answers, *args):
    env = _fake(tmp_path, answers)
    p = subprocess.run([sys.executable, "-I", "-S", str(SCRIPT), *args], env=env, capture_output=True, text=True)
    return p, _calls(tmp_path)


@POSIX
def test_the_entry_point_reruns_a_no_runner_cancel_on_main(tmp_path):
    rid, answers = _answers("main_no_runner")
    p, calls = _run(tmp_path, answers, str(rid))
    assert p.returncode == 0, p.stderr
    assert p.stdout == f"run {rid}: rerun, cancelled before a runner took it: {MACOS}\n"
    assert calls == [
        ["api", f"repos/{R}/actions/runs/{rid}"],
        ["api", f"repos/{R}/actions/runs/{rid}/attempts/1/jobs?per_page=100"],
        ["api", f"repos/{R}"],
        ["api", f"repos/{R}/git/ref/heads/main"],
        ["run", "rerun", str(rid), "--repo", R, "--failed"],
    ]


def _tag_answers(refs, tags=None):
    rid, answers = _answers("main_no_runner", extra_run={"head_branch": "v6.0.0"})
    answers[f"api repos/{R}/git/matching-refs/tags/v6.0.0"] = refs
    for sha, commit in (tags or {}).items():
        answers[f"api repos/{R}/git/tags/{sha}"] = {"object": {"type": "commit", "sha": commit}}
    return rid, answers, _load("main_no_runner")[0]["head_sha"]


@POSIX
@pytest.mark.parametrize("annotated", [True, False])
def test_the_entry_point_reruns_a_no_runner_cancel_on_a_tag_push(tmp_path, annotated):
    head = _load("main_no_runner")[0]["head_sha"]
    obj = {"type": "tag", "sha": "a" * 40} if annotated else {"type": "commit", "sha": head}
    refs = [{"ref": "refs/tags/v6.0.0-rc1", "object": {"type": "commit", "sha": "b" * 40}},
            {"ref": "refs/tags/v6.0.0", "object": obj}]
    rid, answers, _ = _tag_answers(refs, {"a" * 40: head} if annotated else None)
    p, calls = _run(tmp_path, answers, str(rid))
    assert p.returncode == 0, p.stderr
    assert p.stdout == f"run {rid}: rerun, cancelled before a runner took it: {MACOS}\n"
    assert calls[3] == ["api", f"repos/{R}/git/matching-refs/tags/v6.0.0"]
    assert calls[-1] == ["run", "rerun", str(rid), "--repo", R, "--failed"]
    assert not [c for c in calls if "heads/main" in " ".join(c)]


@POSIX
def test_a_push_to_another_branch_or_a_moved_tag_is_not_rerun(tmp_path):
    rid, answers, head = _tag_answers([{"ref": "refs/tags/v6.0.0-rc1", "object": {"type": "commit", "sha": "b" * 40}}])
    p, calls = _run(tmp_path, answers, str(rid))
    assert p.returncode == 0, p.stderr
    assert p.stdout == f"run {rid}: no rerun, push to v6.0.0, not to main\n"
    moved = tmp_path / "moved"
    moved.mkdir()
    rid, answers, head = _tag_answers([{"ref": "refs/tags/v6.0.0", "object": {"type": "commit", "sha": "c" * 40}}])
    p, calls = _run(moved, answers, str(rid))
    assert p.stdout == f"run {rid}: no rerun, head {head[:7]} is not the tip ccccccc\n"
    assert not [c for c in calls if c[0] == "run"]


@POSIX
def test_the_entry_point_reruns_a_no_runner_cancel_on_an_open_pull_request(tmp_path):
    rid, answers = _answers("pr_no_runner")
    p, calls = _run(tmp_path, answers, str(rid))
    assert p.returncode == 0, p.stderr
    assert calls == [
        ["api", f"repos/{R}/actions/runs/{rid}"],
        ["api", f"repos/{R}/actions/runs/{rid}/attempts/1/jobs?per_page=100"],
        ["api", f"repos/{R}"],
        ["api", "--method", "GET", f"repos/{R}/pulls", "-f", "state=open", "-f", "head=unxmaal:lesson-fit-339"],
        ["run", "rerun", str(rid), "--repo", R, "--failed"],
    ]


@POSIX
def test_the_entry_point_refuses_a_real_failure_and_issues_no_rerun(tmp_path):
    rid, answers = _answers("pr_test_failure")
    p, calls = _run(tmp_path, answers, str(rid))
    assert p.returncode == 0, p.stderr
    assert p.stdout == f"run {rid}: no rerun, Go hook (windows-latest) concluded failure\n"
    assert calls == [
        ["api", f"repos/{R}/actions/runs/{rid}"],
        ["api", f"repos/{R}/actions/runs/{rid}/attempts/1/jobs?per_page=100"],
        ["api", f"repos/{R}"],
        ["api", "--method", "GET", f"repos/{R}/pulls", "-f", "state=open", "-f", "head=unxmaal:rules-data-300"],
    ]


@POSIX
def test_a_merged_pull_request_has_no_open_head_so_nothing_is_rerun(tmp_path):
    rid, answers = _answers("pr_no_runner", tip="")
    p, calls = _run(tmp_path, answers, str(rid))
    assert p.returncode == 0, p.stderr
    assert p.stdout == f"run {rid}: no rerun, no tip to compare the head with\n"
    assert not [c for c in calls if c[0] == "run"]


@POSIX
def test_a_fork_branch_name_is_never_sent_anywhere(tmp_path):
    rid, answers = _answers("pr_no_runner", extra_run={"head_repository": {"full_name": "someone/mcm-engine"},
                                                       "head_branch": "main"})
    p, calls = _run(tmp_path, answers, str(rid))
    assert p.returncode == 0, p.stderr
    assert p.stdout == f"run {rid}: no rerun, pull request from another repository (someone/mcm-engine)\n"
    assert calls == [
        ["api", f"repos/{R}/actions/runs/{rid}"],
        ["api", f"repos/{R}/actions/runs/{rid}/attempts/1/jobs?per_page=100"],
        ["api", f"repos/{R}"],
    ]


@POSIX
def test_dry_run_says_what_it_would_do_and_issues_no_rerun(tmp_path):
    rid, answers = _answers("main_no_runner")
    p, calls = _run(tmp_path, answers, str(rid), "--dry-run")
    assert p.returncode == 0, p.stderr
    assert p.stdout == f"run {rid}: would rerun, cancelled before a runner took it: {MACOS}\n"
    assert len(calls) == 4 and not [c for c in calls if c[0] == "run"]


@POSIX
@pytest.mark.gauntlet("an-effect-reachable-from-a-run-that-is-not-the-live-deploy",
                      site=".github/scripts/rerun_no_runner.py:gh:binary:gh")
@pytest.mark.parametrize("actions", [None, "", "false"])
def test_outside_github_actions_nothing_is_rerun_whatever_the_flags(tmp_path, actions):
    rid, answers = _answers("main_no_runner")
    env = _fake(tmp_path, answers)
    del env["GITHUB_ACTIONS"]
    if actions is not None:
        env["GITHUB_ACTIONS"] = actions
    p = subprocess.run([sys.executable, "-I", "-S", str(SCRIPT), str(rid)], env=env, capture_output=True, text=True)
    assert p.returncode == 0, p.stderr
    assert p.stdout == f"run {rid}: would rerun, cancelled before a runner took it: {MACOS}\n"
    assert len(_calls(tmp_path)) == 4 and not [c for c in _calls(tmp_path) if c[0] == "run"]


@POSIX
def test_a_job_list_that_did_not_arrive_whole_is_not_judged(tmp_path):
    rid, answers = _answers("main_no_runner")
    answers[f"api repos/{R}/actions/runs/{rid}/attempts/1/jobs?per_page=100"]["total_count"] = 140
    p, calls = _run(tmp_path, answers, str(rid))
    assert p.returncode == 0, p.stderr
    assert p.stdout == f"run {rid}: no rerun, read 10 of 140 jobs\n"
    assert not [c for c in calls if c[0] == "run"]


@POSIX
def test_a_failed_read_is_an_error_not_a_refusal(tmp_path):
    rid, answers = _answers("main_no_runner")
    del answers[f"api repos/{R}/git/ref/heads/main"]
    p, calls = _run(tmp_path, answers, str(rid))
    assert p.returncode != 0
    assert "git/ref/heads/main" in p.stderr and "no rerun" not in p.stdout
    assert not [c for c in calls if c[0] == "run"]


@POSIX
def test_a_rerun_gh_refuses_fails_the_step(tmp_path):
    rid, answers = _answers("main_no_runner")
    del answers[f"run rerun {rid} --repo {R} --failed"]
    p, _ = _run(tmp_path, answers, str(rid))
    assert p.returncode != 0 and "run rerun" in p.stderr


@POSIX
@pytest.mark.parametrize("name", sorted(p.stem for p in FIXTURES.glob("*.json")))
def test_record_prints_exactly_what_the_fixtures_hold(tmp_path, name):
    rid, answers = _answers(name, extra_run={"run_attempt": 3})
    p, calls = _run(tmp_path, answers, str(rid), "--record")
    assert p.returncode == 0, p.stderr
    run, jobs = _load(name)
    assert json.loads(p.stdout) == {"run": run, "jobs": jobs}
    assert calls == [["api", f"repos/{R}/actions/runs/{rid}/attempts/1"],
                     ["api", f"repos/{R}/actions/runs/{rid}/attempts/1/jobs?per_page=100"]]


def test_the_six_recorded_payloads_are_all_there():
    assert sorted(p.stem for p in FIXTURES.glob("*.json")) == [
        "main_green", "main_no_runner", "main_started_then_cancelled",
        "pr_failure_and_no_runner", "pr_no_runner", "pr_test_failure"]


# --- the workflow -----------------------------------------------------------

def _yaml(path):
    d = yaml.safe_load(path.read_text(encoding="utf-8"))
    d["on"] = d.pop(True) if True in d else d["on"]
    return d


def _job():
    jobs = _yaml(WORKFLOW)["jobs"]
    assert list(jobs) == ["rerun"]
    return jobs["rerun"]


def test_the_trigger_names_the_ci_workflow_as_ci_yml_names_it():
    ci_name = _yaml(REPO / ".github/workflows/ci.yml")["name"]
    assert _yaml(WORKFLOW)["on"] == {"workflow_run": {"workflows": [ci_name], "types": ["completed"]}}
    assert _yaml(WORKFLOW)["name"] != ci_name


def test_the_job_starts_only_for_a_first_attempt_that_failed_on_a_push_or_a_same_repo_pull_request():
    assert " ".join(_job()["if"].split()) == (
        "github.event.workflow_run.run_attempt == 1 && "
        "(github.event.workflow_run.conclusion == 'failure' || github.event.workflow_run.conclusion == 'cancelled') && "
        "(github.event.workflow_run.event == 'push' || "
        "(github.event.workflow_run.event == 'pull_request' && "
        "github.event.workflow_run.head_repository.full_name == github.repository))")


def test_the_permissions_are_exactly_these_four():
    assert _yaml(WORKFLOW)["permissions"] == {"actions": "write", "checks": "read", "contents": "read", "pull-requests": "read"}
    assert "permissions" not in _job()


def test_it_runs_on_ubuntu_and_checks_out_the_default_branch_only():
    job = _job()
    assert job["runs-on"] == "ubuntu-latest" and job["timeout-minutes"] <= 5
    checkouts = [s for s in job["steps"] if s.get("uses", "").startswith("actions/checkout@")]
    assert len(checkouts) == 1 and job["steps"][0] is checkouts[0]
    assert checkouts[0]["with"] == {"ref": "${{ github.event.repository.default_branch }}", "persist-credentials": False}
    assert [s.get("uses") for s in job["steps"] if "uses" in s] == [checkouts[0]["uses"]]


def test_no_expression_reaches_a_run_body():
    text = WORKFLOW.read_text(encoding="utf-8")
    assert "head_sha" not in text and "head_branch }}" not in text and "pull_requests" not in text
    runs = [s for s in _job()["steps"] if "run" in s]
    assert len(runs) == 1
    assert "${{" not in runs[0]["run"]
    assert runs[0]["env"] == {"GH_TOKEN": "${{ github.token }}", "RUN_ID": "${{ github.event.workflow_run.id }}"}


@POSIX
@pytest.mark.skipif(shutil.which("bash") is None, reason="the step runs under bash")
@pytest.mark.gauntlet("each-half-verified-against-its-own-spec-the-seam-against-nothing", site="env:GITHUB_REPOSITORY")
def test_the_step_as_written_reruns_the_recorded_main_cancel(tmp_path):
    rid, answers = _answers("main_no_runner")
    env = _fake(tmp_path, answers)
    py = tmp_path / "bin" / "python3"
    py.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n', encoding="utf-8")
    py.chmod(0o755)
    step = next(s for s in _job()["steps"] if "run" in s)
    p = subprocess.run([shutil.which("bash"), "-eo", "pipefail", "-c", step["run"]], cwd=str(REPO),
                       env={**env, "RUN_ID": str(rid)}, capture_output=True, text=True)
    assert p.returncode == 0, p.stderr
    assert p.stdout == f"run {rid}: rerun, cancelled before a runner took it: {MACOS}\n"
    assert _calls(tmp_path)[-1] == ["run", "rerun", str(rid), "--repo", R, "--failed"]
