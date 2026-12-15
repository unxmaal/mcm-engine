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
STATUS_VERSION = 1
PER_SESSION, PER_DAY, GAP_SECONDS, GAP_PROMPTS, DAY_SECONDS, PROJECT_MAX = 2, 4, 1800.0, 3, 86400.0, 128
_REASON_RE = re.compile(r"^[a-z_]{1,32}$")
_PROMPT_HOOK_RE = re.compile(r"(?:^|\s)prepared\s+user-prompt-submit\s*$")
_PREPARE_RE = re.compile(r"(?:^|\s)prepare\s*$")
_WAKE_RE = re.compile(r"(?:^|\s)prepared\s+cognition-wake\s*$")
_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_FP_RE = re.compile(r"^[0-9a-f]{16}$")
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
def ledger_lock(ledger: Path, wait: float):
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


def feedback(root: Path, notice_id: str, label: str, *, now: float, wait: float) -> dict:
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


def _read_json(path: Path):
    """(document, state): state is none, ok or unreadable."""
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return None, "none"
    except OSError:
        return None, "unreadable"
    try:
        doc = json.loads(raw.decode("utf-8"))
    except ValueError:
        return None, "unreadable"
    return (doc, "ok") if isinstance(doc, dict) and doc.get("version") == LEDGER_VERSION else (None, "unreadable")


def _can_write(path: Path) -> bool:
    if path.exists():
        return os.access(path, os.W_OK)
    parent = path.parent
    while not parent.exists() and parent != parent.parent:
        parent = parent.parent
    return parent.is_dir() and os.access(parent, os.W_OK | os.X_OK)


def _prompt_commands(path: Path) -> list[str]:
    """The commands one settings file runs on UserPromptSubmit; a file that is not JSON raises."""
    doc = json.loads(path.read_bytes().decode("utf-8"))
    hooks = doc.get("hooks") if isinstance(doc, dict) else None
    groups = hooks.get("UserPromptSubmit") if isinstance(hooks, dict) else None
    return [h["command"] for g in (groups if isinstance(groups, list) else []) if isinstance(g, dict)
            for h in (g.get("hooks") if isinstance(g.get("hooks"), list) else [])
            if isinstance(h, dict) and isinstance(h.get("command"), str)]


def _wiring(root: Path) -> dict:
    """What the project, local and user settings run on a prompt; commands are read, never shown."""
    import shlex

    project = root / ".claude" / "settings.json"
    files = [project, root / ".claude" / "settings.local.json", Path.home() / ".claude" / "settings.json"]
    out = {"settings_file": str(project), "found": project.is_file(), "prompt_hook": False, "prepare": False, "wake": False,
           "binary": "", "binary_exists": None, "checked": [], "unreadable": []}
    for path in dict.fromkeys(files):
        if not path.is_file():
            continue
        try:
            commands = _prompt_commands(path)
        except (OSError, ValueError):
            out["unreadable"].append(str(path))
            continue
        out["checked"].append(str(path))
        for command in commands:
            out["prepare"] = out["prepare"] or bool(_PREPARE_RE.search(command))
            out["wake"] = out["wake"] or bool(_WAKE_RE.search(command))
            if out["prompt_hook"] or not _PROMPT_HOOK_RE.search(command):
                continue
            try:
                words = [w for w in shlex.split(command) if not _ASSIGN_RE.match(w)]
            except ValueError:
                words = []
            out.update(prompt_hook=True, settings_file=str(path), found=True)
            if words:
                out["binary"], out["binary_exists"] = words[0], Path(words[0]).is_file()
    return out


def _endpoint(cwd: Path) -> dict:
    """Where the hook would ask: scheme and host only, and whether an Authorization header would go with it."""
    from urllib.parse import urlsplit

    from .hooks.mcp_enforcement import _mcp_http_endpoint

    url, headers = _mcp_http_endpoint(cwd)
    if not url:
        return {"host": None, "scheme": None, "source": None, "authorization": False}
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "") + (f":{parts.port}" if parts.port else "")
        scheme = parts.scheme
    except ValueError:
        host, scheme = "", ""
    return {"host": host or "unreadable", "scheme": scheme or "unreadable",
            "source": "MCM_MCP_URL" if os.environ.get("MCM_MCP_URL", "").strip() else ".mcp.json",
            "authorization": any(str(k).lower() == "authorization" for k in headers)}


def status(cwd: Path, *, now: float) -> dict:
    """How this project is set up for unprompted observations; reads only, writes nothing."""
    cwd = Path(cwd)
    root = root_of(cwd)
    raw_mode = os.environ.get("MCM_COGNITION", "")
    mode = raw_mode.strip().lower()
    named = os.environ.get("MCM_COGNITION_PROJECT", "").strip()
    project = (named or root.name).encode("utf-8")[:PROJECT_MAX].decode("utf-8", "ignore")

    scan_doc, scan_state = _read_json(root / SCAN)
    scan_doc = scan_doc or {}
    cands = scan_doc.get("candidates")
    scan = {"file": str(root / SCAN), "state": scan_state, "last_ok_at": _num(scan_doc.get("at")) or None,
            "last_tried_at": _num(scan_doc.get("tried")) or None,
            "status": scan_doc.get("status") if _REASON_RE.match(str(scan_doc.get("status"))) else None,
            "candidates": len(cands) if isinstance(cands, list) else (0 if scan_state == "ok" else None),
            "fails": int(_num(scan_doc.get("fails")) or 0) if scan_state == "ok" else None}

    try:
        logged, events_state = read_events(root / EVENTS), "ok" if (root / EVENTS).exists() else "none"
    except OSError:
        logged, events_state = [], "unreadable"
    events = [e for e in logged if e.get("v") == EVENT_VERSION and _num(e.get("ts")) is not None]
    prompts = sorted((e for e in events if e.get("action") == PREFIX + "opportunity"
                      and e.get("reason") not in NOT_A_MAIN_PROMPT), key=lambda e: e["ts"])
    silent = [e for e in prompts if e.get("decision") == "skipped"]
    said = [e["ts"] for e in events if e.get("action") == PREFIX + "notice"]
    reason = str(silent[-1].get("reason")) if silent else None
    silence = {"reason": reason if reason is None or _REASON_RE.match(reason) else "unrecognised",
               "at": silent[-1]["ts"] if silent else None,
               "last_decision": {"eligible": "eligible", "skipped": "skipped"}.get(prompts[-1].get("decision")) if prompts else None}

    doc, ledger_state = _read_json(root / LEDGER)
    doc = doc or {}
    last_at = _num(doc.get("last_notice_at")) or 0
    since_notice = (_num(doc.get("prompts")) or 0) - (_num(doc.get("last_notice_prompt")) or 0)
    held = doc.get("sessions") if isinstance(doc.get("sessions"), dict) else {}
    latest = max((v for v in held.values() if isinstance(v, dict)), key=lambda v: _num(v.get("prompt_at")) or 0, default=None)
    spent = doc.get("day") if isinstance(doc.get("day"), list) else []
    day = [d for d in spent if _num(d) is not None and now - d < DAY_SECONDS]
    readable = ledger_state != "unreadable"
    ledger = {"file": str(root / LEDGER), "state": ledger_state,
              "last_notice_at": (last_at or (max(said) if said else None)) if readable else None,
              "day_left": max(0, PER_DAY - len(day)) if readable else None,
              "session_left": max(0, PER_SESSION - int(_num(latest.get("n")) or 0)) if latest else None,
              "session": "the most recent session",
              "cooldown_seconds": (int(max(0.0, GAP_SECONDS - (now - last_at))) if last_at else 0) if readable else None,
              "cooldown_prompts": (int(max(0, GAP_PROMPTS + 1 - since_notice)) if last_at else 0) if readable else None}
    return {
        "version": STATUS_VERSION, "root": str(root), "checked_at": now,
        "mode": {"effective": "live" if mode == "live" else "off", "valid": mode in ("", "off", "live"), "set": bool(raw_mode)},
        "project": {"name": project, "source": "MCM_COGNITION_PROJECT" if named else "folder"},
        "wiring": _wiring(root), "endpoint": _endpoint(cwd), "scan": scan, "ledger": ledger, "silence": silence,
        "events": {"file": str(root / EVENTS), "state": events_state},
        "writable": {"state": _can_write(root / LEDGER) and _can_write(root / SCAN), "events": _can_write(root / EVENTS)},
    }


def format_status(doc: dict) -> str:
    mode, wiring, end, scan, ledger, quiet = (doc[k] for k in ("mode", "wiring", "endpoint", "scan", "ledger", "silence"))
    yes = {True: "yes", False: "no", None: "unknown"}

    def left(n, cap) -> str:
        return "unknown" if n is None else f"{n} of {cap}"

    lines = [
        f"project root: {doc['root']}",
        f"mode: {mode['effective']}" + ("" if mode["valid"] else " (MCM_COGNITION is set to a value that is not valid; only `live` turns it on)")
        + ("" if mode["set"] else " (MCM_COGNITION is not set)"),
        f"project name sent with a scan: {doc['project']['name']} (from {doc['project']['source']})",
        f"settings: {wiring['settings_file']}" + ("" if wiring["found"] else " (no such file)")
        + f"; read: {', '.join(wiring['checked']) or 'none of the project, local or user settings files'}"
        + "".join(f"; {name} is not JSON this can read, so its hooks are unknown" for name in wiring["unreadable"]),
        "  prepared prompt hook: " + (yes[wiring["prompt_hook"]] if wiring["prompt_hook"] else "no: this project is not wired for observations")
        + f"; background prepare: {yes[wiring['prepare']]}; wake hook: {yes[wiring['wake']]}",
        "  hook binary: " + (f"{wiring['binary']} ({'found' if wiring['binary_exists'] else 'missing'})" if wiring["binary"] else "none named"),
        "KB endpoint: " + (f"{end['scheme']}://{end['host']} (from {end['source']}; authorization header: {yes[end['authorization']]})"
                           if end["host"] else "no HTTP endpoint: the hook cannot scan"),
        f"last scan: {_when(scan['last_ok_at'])}; last attempt {_when(scan['last_tried_at'])}, status {scan['status'] or 'unknown'}, "
        + ("no scan file" if scan["state"] == "none" else "scan file unreadable" if scan["state"] != "ok"
           else f"{scan['candidates']} candidates held, {scan['fails']} failures in a row"),
        f"last notice: {_when(ledger['last_notice_at'])}" + (" (ledger unreadable)" if ledger["state"] == "unreadable" else ""),
        f"budget left: today {left(ledger['day_left'], PER_DAY)}; {ledger['session']} {left(ledger['session_left'], PER_SESSION)}; "
        f"cooldown {_or_unavailable(ledger['cooldown_seconds'], ' s')} and {_or_unavailable(ledger['cooldown_prompts'], ' prompts')}",
        "latest silence: " + ("the events file cannot be read" if doc["events"]["state"] == "unreadable"
                              else f"{quiet['reason']} at {_when(quiet['at'])}" if quiet["reason"] else "none logged")
        + (f" (the latest prompt was {quiet['last_decision']})" if quiet["last_decision"] else ""),
        "writable: state " + ("yes" if doc["writable"]["state"] else "no, the ledger or scan file cannot be written")
        + "; events " + ("yes" if doc["writable"]["events"] else "no, the events file cannot be written"),
        f"checked {_when(doc['checked_at'])}; nothing was written",
    ]
    return "\n".join(lines)


def _is_cognition_line(line: bytes) -> bool:
    try:
        rec = json.loads(line.decode("utf-8", "replace"))
    except ValueError:
        return False
    return isinstance(rec, dict) and isinstance(rec.get("action"), str) and rec["action"].startswith(PREFIX)


def clean(root: Path, *, yes: bool = False) -> dict:
    """The cognition files and events of one project; removed only with ``yes``. Nothing else is touched."""
    root = Path(root)
    ledger, events_path = root / LEDGER, root / EVENTS
    files = [p for p in (root / SCAN, ledger, Path(str(ledger) + ".lock"), Path(str(ledger) + ".lock.held")) if p.is_file()]
    try:
        lines = events_path.read_bytes().split(b"\n")
    except FileNotFoundError:
        lines = []
    stay = [line for line in lines if not _is_cognition_line(line)]
    dropped = len(lines) - len(stay)
    if yes:
        if dropped:
            _write_atomic(events_path, b"\n".join(stay))
        for doomed in files:
            doomed.unlink(missing_ok=True)
    return {"root": str(root), "files": [str(p) for p in files], "events_file": str(events_path),
            "cognition_events": dropped, "removed": bool(yes and (files or dropped))}


def format_clean(doc: dict, yes: bool) -> str:
    if not doc["files"] and not doc["cognition_events"]:
        return f"nothing to remove: no cognition files or events under {doc['root']}"
    verb = "removed" if yes else "would remove"
    lines = [f"{verb} {path}" for path in doc["files"]]
    lines.append(f"{verb} {doc['cognition_events']} cognition events from {doc['events_file']}; its other lines are kept as they are")
    if not yes:
        lines.append("nothing was removed; run again with --yes to remove these. The KB is never touched.")
    return "\n".join(lines)
