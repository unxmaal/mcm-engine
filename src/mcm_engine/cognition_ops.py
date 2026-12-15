"""Report, feedback, status and cleanup for unprompted observations (#301 part C)."""
from __future__ import annotations

import json
import math
import os
import re
import tempfile
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from . import jsonl

REPORT_VERSION = 1
EVENT_VERSION = 1
PREFIX = "cognition_"
EVENTS = ".claude/mcp-enforcement-events.jsonl"
LEDGER = ".claude/mcm-cognition.json"
SCAN = ".claude/mcm-picture/cognition.json"
LEDGER_VERSION = 1
LABELS = ("helpful", "irrelevant", "disruptive", "wrong", "stale", "dismissed")
LOCK_WAIT = 2.0
_FP_RE = re.compile(r"^[0-9a-f]{16}$")
PRODUCERS = ("changed_basis", "conflicting_evidence", "pending_intention", "exploration")
ACTIONS = ("opportunity", "scan", "candidate", "notice", "feedback")
NOT_A_MAIN_PROMPT = ("subagent", "invalid_mode")
SCAN_OK = ("ok", "empty", "no_project")
SCAN_TIMEOUT = ("timeout",)
SCAN_ERROR = ("error", "is_error", "refused", "no_tool", "write_failed")
SCAN_BAD = ("bad", "too_big")
TOKEN_ESTIMATOR = "bytes/4"
_SINCE_RE = re.compile(r"^([1-9][0-9]{0,6})([mhdw])$")
_UNITS = {"m": 60.0, "h": 3600.0, "d": 86400.0, "w": 7 * 86400.0}
NO_SPLIT = "the hook logs rejections per prompt, not per producer"


def root_of(cwd: Path) -> Path:
    """The project root the hook would use for this directory."""
    from .hooks.mcp_enforcement import _find_project_root

    return _find_project_root(Path(cwd))


def parse_since(text: str) -> float:
    """Seconds in a span such as 90m, 36h, 7d or 2w."""
    m = _SINCE_RE.match(text or "")
    if not m:
        raise ValueError(f"not a time span: {text!r} (use a number and m, h, d or w, such as 7d)")
    return int(m.group(1)) * _UNITS[m.group(2)]


def read_events(path: Path) -> list[dict]:
    """Every JSON object in the events file, in order; a missing file is no events."""
    try:
        raw = Path(path).read_bytes()
    except FileNotFoundError:
        return []
    out = []
    for line in jsonl.lines(raw.decode("utf-8", "replace")):
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if isinstance(rec, dict):
            out.append(rec)
    return out


def _num(value) -> Optional[float]:
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _share(part, whole, digits: int = 4) -> Optional[float]:
    return round(part / whole, digits) if whole else None


def _tally(values) -> dict[str, int]:
    out: dict[str, int] = {}
    for v in values:
        out[str(v)] = out.get(str(v), 0) + 1
    return out


def _median(values: list) -> float:
    ordered, mid = sorted(values), len(values) // 2
    return ordered[mid] if len(ordered) % 2 else (ordered[mid - 1] + ordered[mid]) / 2


def _rank(sorted_values: list, share: float):
    return sorted_values[max(0, math.ceil(share * len(sorted_values)) - 1)] if sorted_values else None


def _window(events: list[dict], start: float) -> tuple[dict[str, list[dict]], dict[str, int], int]:
    """Cognition events of this version inside the window, by kind, and why the others were left out."""
    kept: dict[str, list[dict]] = {a: [] for a in ACTIONS}
    skipped = {"version": 0, "no_timestamp": 0, "duplicate": 0, "unknown_action": 0, "before_window": 0}
    seen, read = set(), 0
    for e in events:
        action = e.get("action")
        if not isinstance(action, str) or not action.startswith(PREFIX):
            continue
        read += 1
        kind, at, cid = action[len(PREFIX):], _num(e.get("ts")), e.get("cid")
        if e.get("v") != EVENT_VERSION:
            skipped["version"] += 1
        elif kind not in kept:
            skipped["unknown_action"] += 1
        elif at is None:
            skipped["no_timestamp"] += 1
        elif at < start:
            skipped["before_window"] += 1
        elif cid and (kind, cid) in seen:
            skipped["duplicate"] += 1
        else:
            seen.add((kind, cid))
            kept[kind].append(e)
    return kept, skipped, read


def report(events_path: Path, *, since: float, now: float, producer: str = "") -> dict:
    """What the hook logged in the window; a rate with nothing under it is None."""
    events_path = Path(events_path)
    events = read_events(events_path)
    kept, skipped, read = _window(events, now - since)
    counted = sum(len(v) for v in kept.values())

    prompts = [e for e in kept["opportunity"] if e.get("channel") != "wake"]
    wakes = [e for e in kept["opportunity"] if e.get("channel") == "wake"]
    eligible = [e for e in prompts if e.get("decision") == "eligible"]
    silent = [e for e in prompts if e.get("decision") == "skipped"]
    main = [e for e in prompts if e.get("reason") not in NOT_A_MAIN_PROMPT]
    scans = kept["scan"]
    by_status = _tally(e.get("status") or "unstated" for e in scans)
    good = [e for e in scans if e.get("status") in SCAN_OK]

    def found(e: dict) -> bool:
        per = e.get("producers") if isinstance(e.get("producers"), dict) else {}
        return bool(_num(per.get(producer)) if producer else _num(e.get("candidates")))

    notices = [e for e in kept["notice"] if not producer or e.get("producer") == producer]
    picked = [e for e in kept["candidate"] if _num(e.get("selected")) and (not producer or e.get("producer") == producer)]
    rejected: dict[str, int] = {}
    evaluated = unreconciled = 0
    for e in kept["candidate"]:
        per = e.get("rejected") if isinstance(e.get("rejected"), dict) else {}
        ends = int(_num(e.get("selected")) or 0)
        for reason, n in per.items():
            rejected[reason] = rejected.get(reason, 0) + int(_num(n) or 0)
            ends += int(_num(n) or 0)
        evaluated += int(_num(e.get("total")) or 0)
        unreconciled += ends != int(_num(e.get("total")) or 0)

    sessions = {e.get("session_id") for e in main + notices if e.get("session_id")}
    stamps = sorted(e["ts"] for e in notices)
    gaps = [b - a for a, b in zip(stamps, stamps[1:])]
    timed = sorted(e["ms"] for e in scans if _num(e.get("ms")) is not None)
    emitted = sum(int(_num(e.get("bytes")) or 0) for e in notices)

    ids = {e.get("notice") for e in notices}
    of_producer = {e.get("notice") for e in events if e.get("action") == PREFIX + "notice" and e.get("producer") == producer}
    said = [e for e in kept["feedback"] if not producer or e.get("notice") in of_producer]
    latest = {e.get("notice"): e.get("label") for e in said}
    labels = _tally(label for notice, label in latest.items() if notice in ids)
    rated = sum(labels.values())
    woke = sum(1 for e in wakes if e.get("decision") == "eligible")

    def count(statuses: tuple) -> int:
        return sum(1 for e in scans if e.get("status") in statuses)

    timeouts, errors, bad = count(SCAN_TIMEOUT), count(SCAN_ERROR), count(SCAN_BAD)
    return {
        "version": REPORT_VERSION, "events_file": str(events_path), "producer": producer,
        "window": {"since_seconds": since, "from": now - since, "to": now},
        "empty": counted == 0,
        "events": {"read": read, "counted": counted, "skipped": skipped,
                   "sessions": len({e.get("session_id") for v in kept.values() for e in v if e.get("session_id")})},
        "reach": {
            "opportunities": len(prompts), "eligible": len(eligible), "skipped": len(silent),
            "undecided": len(prompts) - len(eligible) - len(silent),
            "skipped_by_reason": _tally(e.get("reason") or "unstated" for e in silent),
            "main_prompts": len(main), "eligible_share": _share(len(eligible), len(main)),
            "wake": {"opportunities": len(wakes), "eligible": woke,
                     "skipped_by_reason": _tally(e.get("reason") or "unstated" for e in wakes if e.get("decision") == "skipped")},
            "scans": len(scans), "scans_by_status": by_status, "scans_successful": len(good),
            "scans_with_candidates": sum(1 for e in good if found(e)),
            "with_candidates_share": _share(sum(1 for e in good if found(e)), len(good)),
        },
        "candidates": {"evaluated": None if producer else evaluated, "selected": len(picked),
                       "rejected": None if producer else sum(rejected.values()),
                       "rejected_by_reason": None if producer else rejected, "unreconciled": unreconciled},
        "interruption": {
            "notices": len(notices), "per_100_prompts": _share(100 * len(notices), len(main), 2),
            "sessions": len(sessions), "per_session": _share(len(notices), len(sessions), 2),
            "median_gap_seconds": round(_median(gaps), 1) if gaps else None,
            "by_producer": _tally(e.get("producer") or "unstated" for e in notices),
            "by_fact_type": _tally(f"{e.get('producer') or 'unstated'}/{e.get('fact_type') or 'unstated'}" for e in notices),
            "by_channel": _tally(e.get("channel") or "unstated" for e in notices),
        },
        "reliability": {"attempts": len(scans), "timeouts": timeouts, "timeout_share": _share(timeouts, len(scans)),
                        "errors": errors, "error_share": _share(errors, len(scans)),
                        "bad_answers": bad, "bad_share": _share(bad, len(scans)),
                        "other": len(scans) - len(good) - timeouts - errors - bad},
        "cost": {"scans_timed": len(timed), "scan_ms_p50": _rank(timed, 0.5), "scan_ms_p95": _rank(timed, 0.95),
                 "scan_ms_max": timed[-1] if timed else None, "emitted_bytes": emitted,
                 "approx_tokens": emitted // 4, "token_estimator": TOKEN_ESTIMATOR},
        "feedback": {"events": len(said), "rated": rated, "by_label": labels, "rated_share": _share(rated, len(notices)),
                     "helpful_share": _share(labels.get("helpful", 0), rated),
                     "other_notices": len({n for n in latest if n not in ids})},
        "checks": {"opportunities_add_up": len(prompts) == len(eligible) + len(silent),
                   "scans_add_up": "unstated" not in by_status,
                   "candidates_add_up": unreconciled == 0,
                   "notices_match_selected": len(notices) == len(picked),
                   "notices_match_eligible": None if producer else len(notices) == len(eligible) + woke},
        "unavailable": {k: NO_SPLIT for k in ("evaluated", "rejected", "rejected_by_reason", "notices_match_eligible")} if producer else {},
    }


def _span(seconds: float) -> str:
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60)):
        if seconds >= size and seconds % size == 0:
            return f"{int(seconds // size)}{unit}"
    return f"{seconds:g}s"


def _when(at: Optional[float]) -> str:
    if at is None:
        return "never"
    return datetime.fromtimestamp(at, timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def _of(part, whole, share: Optional[float]) -> str:
    return f"{part} of {whole} ({share:.1%})" if share is not None else f"unavailable ({part} of {whole})"


def _each(counts: Optional[dict]) -> str:
    if counts is None:
        return "unavailable"
    return ", ".join(f"{k} {n}" for k, n in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))) or "none"


def _or_unavailable(value, unit: str = "") -> str:
    return "unavailable" if value is None else f"{value}{unit}"


def format_report(rep: dict) -> str:
    """The report as text; every figure comes from the same object --json prints."""
    win, ev, reach, cands = rep["window"], rep["events"], rep["reach"], rep["candidates"]
    vol, rel, cost, fb = rep["interruption"], rep["reliability"], rep["cost"], rep["feedback"]
    span = f"last {_span(win['since_seconds'])}, {_when(win['from'])} to {_when(win['to'])}"
    head = [f"cognition report v{rep['version']} for {rep['events_file']}", f"window: {span}"]
    if rep["producer"]:
        head.append(f"producer: {rep['producer']} (notices, selections and feedback only)")
    counted = (f"events: {ev['counted']} counted of {ev['read']} cognition events, {ev['sessions']} sessions; "
               f"left out: {_each(ev['skipped'])}")
    if rep["empty"]:
        why = ("the hook writes them only in prepared mode with MCM_COGNITION=live; "
               "`mcm-engine cognition status` says how this project is set up")
        return "\n".join(head + [f"no cognition events in {rep['events_file']} for the {span}", counted, why])
    wake = reach["wake"]
    failed = [name for name, ok in rep["checks"].items() if ok is False]
    lines = head + [
        counted,
        "accounting: " + ("adds up" if not failed else "does not add up: " + ", ".join(failed)),
        "",
        "reach and silence",
        f"  {reach['main_prompts']} main prompts seen ({reach['opportunities']} opportunities logged, the rest subagent or invalid mode)",
        f"  eligible (a notice went out): {_of(reach['eligible'], reach['main_prompts'], reach['eligible_share'])}",
        f"  skipped: {reach['skipped']} ({_each(reach['skipped_by_reason'])}); undecided: {reach['undecided']}",
        f"  wake runs: {wake['opportunities']}, spoke {wake['eligible']}, silent: {_each(wake['skipped_by_reason'])}",
        f"  scans: {reach['scans']} ({_each(reach['scans_by_status'])})",
        "  scans with candidates: "
        f"{_of(reach['scans_with_candidates'], reach['scans_successful'], reach['with_candidates_share'])} of successful scans",
        "",
        "interruption volume",
        f"  {vol['notices']} notices: {_or_unavailable(vol['per_100_prompts'])} per 100 main prompts, "
        f"{_or_unavailable(vol['per_session'])} per session over {vol['sessions']} sessions, "
        f"median gap {_or_unavailable(vol['median_gap_seconds'], ' s')}",
        f"  by producer: {_each(vol['by_producer'])}",
        f"  by fact type: {_each(vol['by_fact_type'])}",
        f"  by channel: {_each(vol['by_channel'])}",
        f"  candidates evaluated: {_or_unavailable(cands['evaluated'])}, selected {cands['selected']}, "
        f"rejected {_or_unavailable(cands['rejected'])}, tallies that do not add up: {cands['unreconciled']}",
        f"  suppressed by reason: {_each(cands['rejected_by_reason'])}",
        "",
        "reliability (over attempted scans)",
        f"  timeouts: {_of(rel['timeouts'], rel['attempts'], rel['timeout_share'])}",
        f"  errors: {_of(rel['errors'], rel['attempts'], rel['error_share'])}",
        f"  bad answers: {_of(rel['bad_answers'], rel['attempts'], rel['bad_share'])}",
        f"  other statuses: {rel['other']}",
        "",
        "cost",
        f"  scan time over {cost['scans_timed']} timed scans: p50 {_or_unavailable(cost['scan_ms_p50'], ' ms')}, "
        f"p95 {_or_unavailable(cost['scan_ms_p95'], ' ms')}, max {_or_unavailable(cost['scan_ms_max'], ' ms')}",
        f"  emitted: {cost['emitted_bytes']} bytes, about {cost['approx_tokens']} tokens (an estimate, {cost['token_estimator']})",
        "",
        "feedback (a label is what the operator said, not a measurement)",
        f"  rated notices: {_of(fb['rated'], vol['notices'], fb['rated_share'])} from {fb['events']} feedback events; "
        f"labels for notices outside this report: {fb['other_notices']}",
        f"  by label: {_each(fb['by_label'])}",
        f"  helpful among rated: {_of(fb['by_label'].get('helpful', 0), fb['rated'], fb['helpful_share'])}",
    ]
    lines += [f"  unavailable: {name}: {why}" for name, why in rep["unavailable"].items()]
    return "\n".join(lines)


class OpsError(Exception):
    """A command that cannot go on; ``code`` is its exit status."""

    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code


@contextmanager
def ledger_lock(ledger: Path, wait: float = LOCK_WAIT):
    """The lock the Go hook takes around the ledger: flock on <ledger>.lock, or a .held file on Windows."""
    path = Path(str(ledger) + ".lock")
    path.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + wait
    busy = OpsError(1, f"the hook holds the lock {path}; nothing was written, try again")
    if os.name == "nt":
        held = Path(str(path) + ".held")
        while True:
            try:
                os.close(os.open(held, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
                break
            except FileExistsError:
                if time.monotonic() > deadline:
                    raise busy from None
                time.sleep(0.005)
        try:
            yield
        finally:
            held.unlink(missing_ok=True)
        return
    import fcntl

    with open(path, "a", encoding="utf-8") as fh:
        while True:
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() > deadline:
                    raise busy from None
                time.sleep(0.005)
        yield


def _write_atomic(path: Path, data: bytes) -> None:
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _load_ledger(path: Path) -> Optional[dict]:
    """The ledger, None when there is none; one the hook would not accept raises."""
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return None
    try:
        doc = json.loads(raw.decode("utf-8"))
    except ValueError:
        doc = None
    if not isinstance(doc, dict) or doc.get("version") != LEDGER_VERSION or not isinstance(doc.get("dismissed", {}), dict):
        raise OpsError(1, f"the ledger {path} is not one the hook would read; it was left alone and nothing was recorded")
    return doc


def _fingerprint(notice: dict, ledger: Optional[dict]) -> str:
    fp = notice.get("fingerprint")
    if isinstance(fp, str) and _FP_RE.match(fp):
        return fp
    shown = (ledger or {}).get("emitted")
    for fp, entry in (shown.items() if isinstance(shown, dict) else ()):
        if isinstance(entry, dict) and entry.get("id") == notice.get("notice") and _FP_RE.match(fp):
            return fp
    return ""


def feedback(root: Path, notice_id: str, label: str, *, now: float, wait: float = LOCK_WAIT) -> dict:
    """Append one label for a notice; ``dismissed`` also tells the hook not to say it again."""
    root, notice_id = Path(root), notice_id.strip().upper()
    if label not in LABELS:
        raise OpsError(2, f"unknown label {label!r}; use one of: {', '.join(LABELS)}")
    events_path, ledger_path = root / EVENTS, root / LEDGER
    events = read_events(events_path)
    known = [e for e in events if e.get("action") == PREFIX + "notice" and e.get("v") == EVENT_VERSION
             and e.get("notice") == notice_id]
    if not known:
        raise OpsError(2, f"no notice {notice_id} in {events_path}; nothing was written")
    earlier = [e.get("label") for e in events if e.get("action") == PREFIX + "feedback" and e.get("notice") == notice_id]
    out = {"notice": notice_id, "label": label, "recorded": earlier[-1:] != [label], "fingerprint": ""}
    if label == "dismissed":
        if not _fingerprint(known[-1], _load_ledger(ledger_path)):
            raise OpsError(2, f"notice {notice_id} has no fingerprint in its event or in the ledger, so it cannot be "
                              "dismissed; nothing was written")
        with ledger_lock(ledger_path, wait):
            ledger = _load_ledger(ledger_path)
            out["fingerprint"] = _fingerprint(known[-1], ledger)
            ledger = ledger if ledger is not None else {"version": LEDGER_VERSION}
            ledger.setdefault("dismissed", {})[out["fingerprint"]] = now
            _write_atomic(ledger_path, json.dumps(ledger).encode("utf-8"))
    if out["recorded"]:
        line = json.dumps({"ts": now, "action": PREFIX + "feedback", "v": EVENT_VERSION, "notice": notice_id, "label": label})
        with open(events_path, "ab") as f:
            f.write((line + "\n").encode("utf-8"))
    return out
