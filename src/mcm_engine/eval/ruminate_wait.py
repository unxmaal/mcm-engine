"""#440: how long each rumination call holds the server, and what a search issued at the same moment waits."""
from __future__ import annotations

import json
import statistics
import threading
import time
import urllib.error
import urllib.request

JUDGE = "local:wait-440"
LEAD_S = 0.02


class WaitError(RuntimeError):
    """The server could not be measured."""


def call(url: str, name: str, args: dict, timeout: float) -> tuple:
    """One call through the API: seconds it took and the reply."""
    req = urllib.request.Request(f"{url.rstrip('/')}/api/v1/call/{name}", data=json.dumps(args).encode("utf-8"),
                                 headers={"Content-Type": "application/json"})
    started = time.perf_counter()
    try:
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=timeout) as resp:
            doc = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        raise WaitError(f"{name} answered {e.code}") from None
    except (OSError, ValueError) as e:
        raise WaitError(f"{name} could not be called at {url}: {type(e).__name__}") from None
    if isinstance(doc, dict) and doc.get("error"):
        raise WaitError(f"{name} was refused: {doc['error']}")
    return time.perf_counter() - started, doc


def _beside(url: str, name: str, args: dict, query: str, timeout: float) -> tuple:
    """The call, with a search sent just after it started: seconds each took and the call's reply."""
    box: dict = {}

    def held() -> None:
        try:
            box["held"], box["doc"] = call(url, name, args, timeout)
        except WaitError as e:
            box["error"] = e
    worker = threading.Thread(target=held)
    worker.start()
    time.sleep(LEAD_S)
    try:
        waited, _ = call(url, "search", {"query": query, "limit": 5}, timeout)
    finally:
        worker.join()
    if "error" in box:
        raise box["error"]
    return box["held"], waited, box["doc"]


def _ms(seconds: list) -> dict:
    return {"p50": round(statistics.median(seconds) * 1000, 1), "max": round(max(seconds) * 1000, 1)}


def measure(url: str, *, batches=(5, 10, 20), repeat: int = 3, query: str = "error", timeout: float = 300.0) -> dict:
    """Time questions, answers and the no-model pass at each batch size, and the report, each with a search beside
    it. The answers posted are all failed, which the server does not keep, and the pass is undone."""
    first, _ = call(url, "ruminate_questions", {"judge": JUDGE, "limit": 1}, timeout)
    alone = [call(url, "search", {"query": query, "limit": 5}, timeout)[0] for _ in range(max(repeat, 3))]
    rows, undone = [], 0

    def row(name: str, batch: int, runs: list, size: int) -> None:
        rows.append({"call": name, "batch": batch, "size": size, "runs": len(runs),
                     "held_ms": _ms([r[0] for r in runs]), "search_ms": _ms([r[1] for r in runs])})
    for batch in batches:
        asked, posted, passed, size = [], [], [], 0
        for _ in range(repeat):
            held, waited, got = _beside(url, "ruminate_questions", {"judge": JUDGE, "limit": batch}, query, timeout)
            asked.append((held, waited))
            size = len(got["questions"])
            answers = [{**{k: q[k] for k in ("source", "target", "source_rev", "target_rev")}, "verdict": "failed"}
                       for q in got["questions"]]
            held, waited, _ = _beside(url, "ruminate_answers", {"judge": JUDGE, "answers": answers, "run_id": got["run_id"],
                                                               "question_rev": got["question_rev"]}, query, timeout)
            posted.append((held, waited))
            held, waited, _ = _beside(url, "ruminate_marks", {"judge": JUDGE, "run_id": got["run_id"], "limit": batch},
                                      query, timeout)
            passed.append((held, waited))
            undone += call(url, "ruminate_undo", {"run_id": got["run_id"]}, timeout)[1]["removed"]
        row("ruminate_questions", batch, asked, size)
        row("ruminate_answers", batch, posted, size)
        row("ruminate_marks", batch, passed, batch)
    for judge in ("none", JUDGE):
        runs, size = [], 0
        for _ in range(repeat):
            held, waited, got = _beside(url, "ruminate_report", {"judge": judge}, query, timeout)
            runs.append((held, waited))
            size = len(got["questions"])
        rows.append({"call": "ruminate_report", "batch": 0, "size": size, "runs": len(runs), "judge": judge,
                     "held_ms": _ms([r[0] for r in runs]), "search_ms": _ms([r[1] for r in runs])})
    return {"url": url, "query": query, "first_questions_ms": round(first * 1000, 1), "search_alone_ms": _ms(alone),
            "undone": undone, "rows": rows}


def format_report(doc: dict) -> str:
    lines = [f"Rumination calls at {doc['url']}: how long each holds the server, and a search sent {int(LEAD_S * 1000)} ms "
             "after it started",
             f"  search alone: p50 {doc['search_alone_ms']['p50']} ms, max {doc['search_alone_ms']['max']} ms",
             f"  first ruminate_questions (shortlists not yet built): {doc['first_questions_ms']} ms",
             f"  {'call':<28}{'batch':>6}{'sent':>6}{'held p50':>10}{'held max':>10}{'search p50':>12}{'search max':>12}"]
    for r in doc["rows"]:
        name = r["call"] + (f" ({r['judge'].split(':')[0]})" if "judge" in r else "")
        lines.append(f"  {name:<28}{r['batch'] or '-':>6}{r['size']:>6}{r['held_ms']['p50']:>10}{r['held_ms']['max']:>10}"
                     f"{r['search_ms']['p50']:>12}{r['search_ms']['max']:>12}")
    lines.append(f"  links the no-model pass wrote and this run took back: {doc['undone']}")
    return "\n".join(lines)
