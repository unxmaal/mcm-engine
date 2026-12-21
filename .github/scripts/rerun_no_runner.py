#!/usr/bin/env python3
"""Rerun a CI run once when its only unfinished jobs never got a runner (#345). Stdlib only."""
import argparse
import datetime
import json
import os
import subprocess
import sys
from urllib.parse import quote

DONE = ("success", "skipped")
RETRIED = ("failure", "cancelled")


def started(job):
    return bool(job.get("runner_name")) or any(s.get("started_at") for s in job.get("steps") or [])


def decide(run, jobs, tip, default_branch="main", tag=False):
    if run.get("run_attempt") != 1:
        return False, f"attempt {run.get('run_attempt')} is not the first"
    event = run.get("event")
    if event == "push":
        if run.get("head_branch") != default_branch and not tag:
            return False, f"push to {run.get('head_branch')}, not to {default_branch}"
    elif event == "pull_request":
        head = (run.get("head_repository") or {}).get("full_name")
        if not head or head != (run.get("repository") or {}).get("full_name"):
            return False, f"pull request from another repository ({head})"
    else:
        return False, f"event {event} is neither a push nor a pull request"
    if run.get("conclusion") not in RETRIED:
        return False, f"run concluded {run.get('conclusion')}"
    unfinished = [j for j in jobs if j.get("conclusion") not in DONE]
    for job in unfinished:
        if job.get("conclusion") != "cancelled":
            return False, f"{job.get('name')} concluded {job.get('conclusion')}"
    for job in unfinished:
        if started(job):
            return False, f"{job.get('name')} started before it was cancelled"
    if not unfinished:
        return False, "no job was cancelled"
    if not tip:
        return False, "no tip to compare the head with"
    if run.get("head_sha") != tip:
        return False, f"head {str(run.get('head_sha'))[:7]} is not the tip {tip[:7]}"
    return True, "cancelled before a runner took it: " + ", ".join(str(j.get("name")) for j in unfinished)


def _seconds(start, end):
    if not start or not end:
        return None
    at = [datetime.datetime.fromisoformat(t.replace("Z", "+00:00")) for t in (start, end)]
    return int((at[1] - at[0]).total_seconds())


def explain(job, notes):
    """One line on why a job did not finish; notes are GitHub's annotations on it (#477)."""
    name, how = job.get("name"), job.get("conclusion") or job.get("status")
    whole, steps = _seconds(job.get("started_at"), job.get("completed_at")), job.get("steps") or []
    said = "GitHub: " + " / ".join(" ".join(str(n).split()) for n in notes) if notes else "GitHub said nothing"
    if not started(job):
        return f"{name}: {how}, no runner took it in {whole} s, no step ran. {said}"
    at = next((s for s in steps if s.get("started_at") and s.get("conclusion") not in DONE), None)
    if at is None:
        return f"{name}: {how} before its first step, {whole} s in all. {said}"
    there = _seconds(at.get("started_at"), at.get("completed_at") or job.get("completed_at"))
    return f'{name}: {how} in step "{at.get("name")}" after {there} s there, {whole} s in all. {said}'


def why(run_id, repo, attempts):
    lines = []
    for attempt in attempts:
        jobs = json.loads(gh("api", f"repos/{repo}/actions/runs/{run_id}/attempts/{attempt}/jobs?per_page=100"))["jobs"]
        open_ = [j for j in jobs if j.get("conclusion") not in DONE]
        for job in open_:
            notes = [n.get("message") for n in json.loads(gh("api", f"repos/{repo}/check-runs/{job['id']}/annotations"))]
            lines.append(f"run {run_id} attempt {attempt}: {explain(job, notes)}")
        if not open_:
            lines.append(f"run {run_id} attempt {attempt}: every job finished")
    return lines


def trim(run, jobs):
    return {
        "run": {
            **{k: run.get(k) for k in ("id", "event", "status", "conclusion", "run_attempt", "head_sha", "head_branch")},
            "head_repository": {"full_name": (run.get("head_repository") or {}).get("full_name")},
            "repository": {"full_name": (run.get("repository") or {}).get("full_name")},
        },
        "jobs": [{"name": j.get("name"), "conclusion": j.get("conclusion"), "runner_name": j.get("runner_name"),
                  "steps": [{"started_at": s.get("started_at")} for s in j.get("steps") or []]} for j in jobs],
    }


def gh(*argv):
    p = subprocess.run(["gh", *argv], capture_output=True, text=True)
    if p.returncode != 0:
        raise SystemExit(f"gh {' '.join(argv)}: exit {p.returncode}: {p.stderr.strip()}")
    return p.stdout


def tag_commit(repo, name):
    """The commit a tag of exactly this name points at, or None when there is no such tag."""
    for ref in json.loads(gh("api", f"repos/{repo}/git/matching-refs/tags/{quote(name, safe='/')}")):
        if ref.get("ref") == f"refs/tags/{name}":
            obj = ref["object"]
            if obj.get("type") == "tag":
                obj = json.loads(gh("api", f"repos/{repo}/git/tags/{obj['sha']}"))["object"]
            return obj["sha"]
    return None


def tip_of(run, repo, default_branch):
    if run.get("event") == "push" and run.get("head_branch") != default_branch:
        return tag_commit(repo, str(run.get("head_branch")))
    if run.get("event") == "push":
        return json.loads(gh("api", f"repos/{repo}/git/ref/heads/{default_branch}"))["object"]["sha"]
    if run.get("event") == "pull_request" and (run.get("head_repository") or {}).get("full_name") == repo:
        head = f"{repo.split('/')[0]}:{run.get('head_branch')}"
        pulls = json.loads(gh("api", "--method", "GET", f"repos/{repo}/pulls", "-f", "state=open", "-f", f"head={head}"))
        return pulls[0]["head"]["sha"] if pulls else ""
    return ""


def rerun_failed(run_id, repo, dry_run):
    if dry_run or os.environ.get("GITHUB_ACTIONS") != "true":
        return "would rerun"
    gh("run", "rerun", str(run_id), "--repo", repo, "--failed")
    return "rerun"


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("run_id", type=int)
    ap.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY"), required="GITHUB_REPOSITORY" not in os.environ)
    ap.add_argument("--dry-run", action="store_true", help="say what would be done; rerun nothing")
    ap.add_argument("--record", action="store_true", help="print the run and its jobs cut down to what the decision reads")
    ap.add_argument("--why", action="store_true", help="say why each unfinished job of each attempt stopped; rerun nothing")
    a = ap.parse_args(argv)
    if a.why:
        last = json.loads(gh("api", f"repos/{a.repo}/actions/runs/{a.run_id}"))["run_attempt"]
        print("\n".join(why(a.run_id, a.repo, range(1, last + 1))))
        return 0
    run = json.loads(gh("api", f"repos/{a.repo}/actions/runs/{a.run_id}" + ("/attempts/1" if a.record else "")))
    listing = json.loads(gh("api", f"repos/{a.repo}/actions/runs/{a.run_id}/attempts/1/jobs?per_page=100"))
    jobs = listing["jobs"]
    if a.record:
        print(json.dumps(trim(run, jobs), indent=1))
        return 0
    default_branch = json.loads(gh("api", f"repos/{a.repo}"))["default_branch"]
    if listing["total_count"] != len(jobs):
        rerun, reason = False, f"read {len(jobs)} of {listing['total_count']} jobs"
    else:
        tip = tip_of(run, a.repo, default_branch)
        tag = run.get("event") == "push" and run.get("head_branch") != default_branch and tip is not None
        rerun, reason = decide(run, jobs, tip or "", default_branch, tag=tag)
    verdict = rerun_failed(a.run_id, a.repo, a.dry_run) if rerun else "no rerun"
    print(f"run {a.run_id}: {verdict}, {reason}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
