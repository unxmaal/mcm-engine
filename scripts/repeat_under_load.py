"""Run one command many times while every CPU is kept busy, and count the runs that fail (#454)."""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

SPIN = "while True: pass"


def hogs(count: int) -> list[subprocess.Popen]:
    return [subprocess.Popen([sys.executable, "-c", SPIN]) for _ in range(count)]


def end(procs: list[subprocess.Popen]) -> None:
    for proc in procs:
        proc.kill()
    for proc in procs:
        proc.wait(timeout=30)


def one(command: list[str], index: int, keep: Path, limit: float) -> tuple[int, str, float]:
    """A run's verdict: passed, failed, or timeout (the command did not end; it is killed)."""
    env = {**os.environ, "REPEAT_INDEX": str(index)}
    began = time.monotonic()
    try:
        done = subprocess.run(command, env=env, capture_output=True, text=True, timeout=limit)
        verdict, said = ("passed" if done.returncode == 0 else "failed"), done.stdout + done.stderr
    except subprocess.TimeoutExpired as late:
        verdict, said = "timeout", f"{late.stdout or ''}{late.stderr or ''}"
    if verdict != "passed":
        keep.mkdir(parents=True, exist_ok=True)
        (keep / f"run-{index}.{verdict}.log").write_text(said, encoding="utf-8")
    return index, verdict, time.monotonic() - began


def repeat(command: list[str], *, times: int, jobs: int, load: int, keep: Path, limit: float) -> dict:
    busy = hogs(load)
    try:
        with ThreadPoolExecutor(max_workers=jobs) as pool:
            runs = list(pool.map(lambda i: one(command, i, keep, limit), range(times)))
    finally:
        end(busy)
    count = {v: sum(1 for r in runs if r[1] == v) for v in ("passed", "failed", "timeout")}
    return {**count, "runs": times, "load": load, "jobs": jobs, "slowest": max((r[2] for r in runs), default=0.0),
            "bad": [r[0] for r in runs if r[1] != "passed"]}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--times", type=int, default=50)
    ap.add_argument("--jobs", type=int, default=4, help="runs of the command at once")
    ap.add_argument("--load", type=int, default=(os.cpu_count() or 2) * 2, help="processes that only spin")
    ap.add_argument("--keep", type=Path, default=Path("tmp/repeat"), help="where a bad run's output is kept")
    ap.add_argument("--limit", type=float, default=900, help="seconds before one run counts as a timeout")
    ap.add_argument("command", nargs=argparse.REMAINDER)
    args = ap.parse_args(argv)
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    if not command:
        ap.error("no command given")
    got = repeat(command, times=args.times, jobs=args.jobs, load=args.load, keep=args.keep, limit=args.limit)
    print(f"{got['passed']} passed, {got['failed']} failed, {got['timeout']} did not end, of {got['runs']} runs "
          f"with {got['load']} spinning processes and {got['jobs']} at once; slowest {got['slowest']:.1f}s"
          + (f"; output of the bad runs is in {args.keep}" if got["bad"] else ""))
    return 0 if got["passed"] == got["runs"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
