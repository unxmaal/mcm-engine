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
PIECES_MAX = 5000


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


def whole(url: str, name: str, args: dict, timeout: float) -> tuple:
    """One call carried to its end: seconds each piece took and the last reply. A server that is out of time for a
    call says "working", and the same call sent again goes on from there."""
    args, pieces = dict(args), []
    for _ in range(PIECES_MAX):
        took, doc = call(url, name, args, timeout)
        pieces.append(took)
        if not isinstance(doc, dict) or "working" not in doc:
            return pieces, doc
        if "run_id" in args and not args["run_id"]:
            args["run_id"] = doc.get("run_id", "")
    raise WaitError(f"{name} was still working after {PIECES_MAX} calls")


def _search(url: str, query: str, timeout: float) -> float:
    return call(url, "search", {"query": query, "limit": 5}, timeout)[0]


def _beside(url: str, name: str, args: dict, query: str, timeout: float) -> tuple:
    """The call, with a search sent just after it started: seconds its longest piece took, seconds the search took,
    the call's reply and how many pieces it came in."""
    box: dict = {}

    def held() -> None:
        try:
            box["pieces"], box["doc"] = whole(url, name, args, timeout)
        except WaitError as e:
            box["fault"] = e
    worker = threading.Thread(target=held)
    worker.start()
    time.sleep(LEAD_S)
    try:
        waited = _search(url, query, timeout)
    finally:
        worker.join()
    if "fault" in box:
        raise box["fault"]
    return max(box["pieces"]), waited, box["doc"], len(box["pieces"])


def _searchers(url: str, query: str, timeout: float, agents: int) -> tuple:
    """Agents that search back to back until told to stop: the stop, their waits, their faults, the threads."""
    stop, waits, faults = threading.Event(), [], []

    def agent() -> None:
        while True:
            try:
                waits.append(_search(url, query, timeout))
            except WaitError as e:
                faults.append(e)
                return
            if stop.is_set():
                return
    threads = [threading.Thread(target=agent) for _ in range(agents)]
    for t in threads:
        t.start()
    return stop, waits, faults, threads


def _ms(seconds: list) -> dict:
    return {"p50": round(statistics.median(seconds) * 1000, 1), "max": round(max(seconds) * 1000, 1)}


def _first(url: str, name: str, query: str, timeout: float, alone: bool = False) -> dict:
    """The first call a server gets, when nothing is built yet, with one agent searching back to back beside it.
    Alone, nothing is beside it, and a piece's time is what it held the server."""
    stop, waits, faults, threads = _searchers(url, query, timeout, 0 if alone else 1)
    time.sleep(LEAD_S)
    started = time.perf_counter()
    try:
        pieces, _ = whole(url, name, {"judge": "none"} if name == "ruminate_report" else {"judge": JUDGE, "limit": 1},
                          timeout)
    finally:
        total = time.perf_counter() - started
        stop.set()
        for t in threads:
            t.join()
    if faults:
        raise faults[0]
    return {"call": name, "pieces": len(pieces), "total_ms": round(total * 1000, 1), "held_ms": _ms(pieces),
            "searches": len(waits), "search_ms": _ms(waits or [0.0])}


def _spread(waits: list) -> dict:
    ranked = sorted(waits)
    return {"searches": len(ranked), "p50": round(statistics.median(ranked) * 1000, 1),
            "p95": round(ranked[min(len(ranked) - 1, int(len(ranked) * 0.95))] * 1000, 1),
            "max": round(ranked[-1] * 1000, 1)}


def crowd(url: str, *, agents: int, seconds: float, think: float = 0.0, batch: int = 10, query: str = "error",
          timeout: float = 300.0) -> dict:
    """What agents searching back to back wait, alone and then beside a rumination run whose client takes think
    seconds over each batch. The run's answers are all failed and its pass is undone."""
    def spell(run) -> tuple:
        stop, waits, faults, threads = _searchers(url, query, timeout, agents)
        box = {"cycles": 0, "undone": 0}
        worker = threading.Thread(target=run, args=(stop, box)) if run else None
        if worker:
            worker.start()
        time.sleep(seconds)
        stop.set()
        for t in threads + ([worker] if worker else []):
            t.join()
        for fault in faults + ([box["fault"]] if "fault" in box else []):
            raise fault
        return waits, box

    def run(stop, box) -> None:
        try:
            while not stop.is_set():
                _, got = whole(url, "ruminate_questions", {"judge": JUDGE, "limit": batch, "run_id": ""}, timeout)
                stop.wait(think)
                answers = [{**{k: q[k] for k in ("source", "target", "source_rev", "target_rev")}, "verdict": "failed"}
                           for q in got["questions"]]
                whole(url, "ruminate_answers", {"judge": JUDGE, "answers": answers, "run_id": got["run_id"],
                                                "question_rev": got["question_rev"]}, timeout)
                whole(url, "ruminate_marks", {"judge": JUDGE, "run_id": got["run_id"], "limit": batch}, timeout)
                box["undone"] += call(url, "ruminate_undo", {"run_id": got["run_id"]}, timeout)[1]["removed"]
                box["cycles"] += 1
        except WaitError as e:
            box["fault"] = e
    alone, _ = spell(None)
    beside, box = spell(run)
    return {"agents": agents, "seconds": seconds, "think_ms": round(think * 1000), "batch": batch,
            "alone": _spread(alone), "beside": {**_spread(beside), "cycles": box["cycles"]}, "undone": box["undone"]}


def measure(url: str, *, batches=(5, 10, 20), repeat: int = 3, query: str = "error", timeout: float = 300.0,
            first: str = "ruminate_report", agents: int = 0, seconds: float = 10.0, think: float = 0.0,
            alone: bool = False) -> dict:
    """Time the first call, then questions, answers and the no-model pass at each batch size, and the report, each
    with a search beside it; with agents, a crowd beside a run. The answers posted are all failed, which the
    server does not keep, and the pass is undone."""
    cold = _first(url, first, query, timeout, alone)
    whole(url, "ruminate_questions", {"judge": JUDGE, "limit": 1, "run_id": ""}, timeout)
    alone = [_search(url, query, timeout) for _ in range(max(repeat, 3))]
    rows, undone = [], 0

    def row(name: str, batch: int, runs: list, size: int, **more) -> None:
        rows.append({"call": name, "batch": batch, "size": size, "runs": len(runs), **more,
                     "pieces": max(r[2] for r in runs),
                     "held_ms": _ms([r[0] for r in runs]), "search_ms": _ms([r[1] for r in runs])})
    for batch in batches:
        asked, posted, passed, size = [], [], [], 0
        for _ in range(repeat):
            held, waited, got, n = _beside(url, "ruminate_questions", {"judge": JUDGE, "limit": batch, "run_id": ""},
                                           query, timeout)
            asked.append((held, waited, n))
            size = len(got["questions"])
            answers = [{**{k: q[k] for k in ("source", "target", "source_rev", "target_rev")}, "verdict": "failed"}
                       for q in got["questions"]]
            held, waited, _, n = _beside(url, "ruminate_answers", {"judge": JUDGE, "answers": answers,
                                                                   "run_id": got["run_id"],
                                                                   "question_rev": got["question_rev"]}, query, timeout)
            posted.append((held, waited, n))
            held, waited, _, n = _beside(url, "ruminate_marks", {"judge": JUDGE, "run_id": got["run_id"], "limit": batch},
                                         query, timeout)
            passed.append((held, waited, n))
            undone += call(url, "ruminate_undo", {"run_id": got["run_id"]}, timeout)[1]["removed"]
        row("ruminate_questions", batch, asked, size)
        row("ruminate_answers", batch, posted, size)
        row("ruminate_marks", batch, passed, batch)
    for judge in ("none", JUDGE):
        runs, size = [], 0
        for _ in range(repeat):
            held, waited, got, n = _beside(url, "ruminate_report", {"judge": judge}, query, timeout)
            runs.append((held, waited, n))
            size = len(got["questions"])
        row("ruminate_report", 0, runs, size, judge=judge)
    doc = {"url": url, "query": query, "cold": cold, "search_alone_ms": _ms(alone), "undone": undone, "rows": rows}
    if agents > 0:
        doc["crowd"] = crowd(url, agents=agents, seconds=seconds, think=think, query=query, timeout=timeout)
    return doc


def format_report(doc: dict) -> str:
    cold = doc["cold"]
    lines = [f"Rumination calls at {doc['url']}: how long each holds the server, and a search sent {int(LEAD_S * 1000)} ms "
             "after it started",
             f"  search alone: p50 {doc['search_alone_ms']['p50']} ms, max {doc['search_alone_ms']['max']} ms",
             f"  first {cold['call']} (nothing built yet): {cold['total_ms']} ms in {cold['pieces']} pieces; a piece held "
             f"p50 {cold['held_ms']['p50']} ms, max {cold['held_ms']['max']} ms; "
             + (f"{cold['searches']} searches beside it waited p50 {cold['search_ms']['p50']} ms, "
                f"max {cold['search_ms']['max']} ms" if cold["searches"] else "nothing beside it"),
             f"  {'call':<28}{'batch':>6}{'sent':>6}{'pieces':>8}{'held p50':>10}{'held max':>10}{'search p50':>12}"
             f"{'search max':>12}"]
    for r in doc["rows"]:
        name = r["call"] + (f" ({r['judge'].split(':')[0]})" if "judge" in r else "")
        lines.append(f"  {name:<28}{r['batch'] or '-':>6}{r['size']:>6}{r['pieces']:>8}{r['held_ms']['p50']:>10}"
                     f"{r['held_ms']['max']:>10}{r['search_ms']['p50']:>12}{r['search_ms']['max']:>12}")
    lines.append(f"  links the no-model pass wrote and this run took back: {doc['undone']}")
    if "crowd" in doc:
        c = doc["crowd"]
        lines.append(f"  {c['agents']} agents searching back to back for {c['seconds']} s, alone and beside a run "
                     f"(batch {c['batch']}, {c['think_ms']} ms over each batch):")
        for part, note in (("alone", ""), ("beside", f", {c['beside']['cycles']} rounds of the run")):
            s = c[part]
            lines.append(f"    {part:<7}{s['searches']:>6} searches: p50 {s['p50']} ms, p95 {s['p95']} ms, "
                         f"max {s['max']} ms{note}")
    return "\n".join(lines)
