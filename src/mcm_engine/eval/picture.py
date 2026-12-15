"""Check the hook's session picture against hand labels (#296)."""
from __future__ import annotations

import json
import random
import re
import subprocess
import time
from pathlib import Path
from typing import Iterable, Optional, Sequence

PHASES = ("explore", "edit", "debug", "verify", "wrap-up")
VIEW_CALLS = 14
VIEW_CHARS = 200
HOOK_TIMEOUT_S = 30.0


def _cut(text: str, n: int = VIEW_CHARS) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= n else text[:n] + "..."


def _text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(str(b.get("text", "")) for b in content if isinstance(b, dict))
    return ""


_HEREDOC_RE = re.compile(r"<<-?\s*['\"]?(\w+)['\"]?")


def _fold(command: str) -> str:
    """The command with each heredoc body replaced by its line count."""
    lines, out, i = command.split("\n"), [], 0
    while i < len(lines):
        line = lines[i]
        i += 1
        for end in _HEREDOC_RE.findall(line):
            start = i
            while i < len(lines) and lines[i].strip() != end:
                i += 1
            line += f" [{i - start} lines]"
            i += 1
        out.append(line)
    return " ".join(out)


def _call_line(block: dict) -> str:
    inp = block.get("input") if isinstance(block.get("input"), dict) else {}
    what = inp.get("file_path") or inp.get("query") or inp.get("pattern") or ""
    if isinstance(inp.get("command"), str):
        what = _fold(inp["command"])
    return _cut(f"CALL {block.get('name')}: {what}")


def _result_line(block: dict) -> str:
    text = _text(block.get("content"))
    tail = text[-VIEW_CHARS:] if len(text) > VIEW_CHARS else text
    return "  " + _cut(("-> ERROR: " if block.get("is_error") else "-> ") + tail)


def _records(raw: bytes):
    """(record, byte offset just past its line) for each JSON object line."""
    pos = 0
    for line in raw.split(b"\n"):
        pos += len(line) + 1
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if isinstance(rec, dict) and not rec.get("isSidechain"):
            yield rec, pos


def _ask(rec: dict) -> Optional[str]:
    if rec.get("type") != "user" or rec.get("isMeta") or rec.get("isCompactSummary") or "toolUseResult" in rec:
        return None
    content = (rec.get("message") or {}).get("content") if isinstance(rec.get("message"), dict) else None
    if isinstance(content, list) and any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content):
        return None
    text = _text(content).strip()
    return None if not text or text.startswith(("<", "[Request interrupted")) else text


def sample(paths: Iterable[Path], *, per_session: int = 10, seed: int = 0) -> list[dict]:
    """Points to label: each just after a tool result, with the recent actions as plain text."""
    out = []
    for path in map(Path, paths):
        rng = random.Random(f"{seed}:{path.name}")
        ask, lines, points = None, [], []
        for rec, end in _records(path.read_bytes()):
            said = _ask(rec)
            if said is not None:
                ask, lines = said, []
            content = (rec.get("message") or {}).get("content") if isinstance(rec.get("message"), dict) else None
            hit = False
            for block in content if isinstance(content, list) else []:
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "tool_use" and rec.get("type") == "assistant":
                    lines.append(_call_line(block))
                elif block.get("type") == "tool_result":
                    lines.append(_result_line(block))
                    hit = True
            if hit:
                view = [_cut(f"USER: {ask}")] if ask else []
                points.append({"transcript": str(path), "upto": end, "view": view + lines[-2 * VIEW_CALLS:],
                               "phase": None, "failing": None})
        keep = sorted(rng.sample(range(len(points)), min(per_session, len(points))))
        out.extend(points[i] for i in keep)
    return out


def load_labels(path: Path) -> list[dict]:
    rows = []
    for n, line in enumerate(Path(path).read_text(encoding="utf-8").split("\n"), 1):
        if not line.strip():
            continue
        row = json.loads(line)
        if row.get("phase") is not None and row["phase"] not in PHASES:
            raise ValueError(f"{path}:{n}: phase {row['phase']!r} is not one of {', '.join(PHASES)}")
        if row.get("failing") is not None and not isinstance(row["failing"], bool):
            raise ValueError(f"{path}:{n}: failing must be true or false")
        rows.append(row)
    return rows


def _picture(hook_cmd: Sequence[str], transcript: str, upto: int) -> tuple[Optional[dict], float]:
    event = json.dumps({"transcript_path": transcript, "upto": upto}).encode("utf-8")
    t0 = time.perf_counter()
    try:
        p = subprocess.run([*hook_cmd, "x-picture"], input=event, capture_output=True, timeout=HOOK_TIMEOUT_S)
        got = json.loads(p.stdout.decode("utf-8"))
    except (OSError, ValueError, subprocess.TimeoutExpired):
        got = None
    return (got if isinstance(got, dict) else None), (time.perf_counter() - t0) * 1000.0


def score(rows: list[dict], hook_cmd: Sequence[str]) -> dict:
    """Agreement of the hook's picture with each labelled row, on phase and on whether a failure is open."""
    labelled = [r for r in rows if r.get("phase") is not None and r.get("failing") is not None]
    confusion: dict[str, dict[str, int]] = {}
    misses, phase_ok, failing_ok, slowest = [], 0, 0, 0.0
    for row in labelled:
        got, ms = _picture(hook_cmd, row["transcript"], row["upto"])
        slowest = max(slowest, ms)
        phase = got.get("phase") if got else None
        failing = bool(got.get("open")) if got else None
        cell = confusion.setdefault(row["phase"], {})
        cell[str(phase)] = cell.get(str(phase), 0) + 1
        where = {"transcript": row["transcript"], "upto": row["upto"]}
        if phase == row["phase"]:
            phase_ok += 1
        else:
            misses.append({**where, "field": "phase", "want": row["phase"], "got": phase})
        if failing == row["failing"]:
            failing_ok += 1
        else:
            misses.append({**where, "field": "failing", "want": row["failing"], "got": failing})
    n = len(labelled)
    return {"labelled": n, "unlabelled": len(rows) - n, "sessions": len({r["transcript"] for r in labelled}),
            "phase_agree": phase_ok, "phase_agreement": round(phase_ok / n, 4) if n else None,
            "failing_agree": failing_ok, "failing_agreement": round(failing_ok / n, 4) if n else None,
            "confusion": confusion, "misses": misses, "max_ms": round(slowest, 1)}


def format_report(rep: dict) -> str:
    n = rep["labelled"]
    if not n:
        return "no labelled rows"
    lines = [f"{n} labelled points in {rep['sessions']} sessions ({rep['unlabelled']} not labelled)",
             f"phase: {rep['phase_agree']} of {n} ({rep['phase_agree'] / n:.0%})",
             f"failing: {rep['failing_agree']} of {n} ({rep['failing_agree'] / n:.0%})",
             "labelled phase -> what the hook said"]
    for want in PHASES:
        if want in rep["confusion"]:
            got = ", ".join(f"{k} {v}" for k, v in sorted(rep["confusion"][want].items(), key=lambda kv: -kv[1]))
            lines.append(f"  {want:<8} {got}")
    lines.append(f"slowest picture: {rep['max_ms']} ms (whole transcript prefix, no cache)")
    return "\n".join(lines)
