"""Fixes the hook's session picture finds in transcripts, scored against labels (#299)."""
from __future__ import annotations

import json
import random
import subprocess
from pathlib import Path
from typing import Iterable, Optional, Sequence

from mcm_engine import jsonl
from mcm_engine.eval.picture import _call_line, _cut, _result_line, _text

HOOK_TIMEOUT_S = 120.0
VIEW_BEFORE = 2
VIEW_AFTER = 4
VIEW_MAX_LINES = 120


def transcripts(paths: Iterable[Path]) -> list[Path]:
    out: list[Path] = []
    for p in map(Path, paths):
        out += sorted(p.rglob("*.jsonl")) if p.is_dir() else [p]
    return out


def detect(paths: Iterable[Path], hook_cmd: Sequence[str]) -> list[dict]:
    """Every fix the hook finds, in transcript order, with the line of the passing result."""
    rows = []
    for path in transcripts(paths):
        p = subprocess.run([*hook_cmd, "x-fixes"], input=json.dumps({"transcript_path": str(path)}).encode("utf-8"),
                           capture_output=True, timeout=HOOK_TIMEOUT_S)
        try:
            got = json.loads(p.stdout.decode("utf-8", "replace") or "{}")
        except ValueError:
            got = {}
        for f in got.get("fixes") or []:
            rows.append({"transcript": str(path), "line": f["line"], "opened_line": f.get("opened_line") or f["line"],
                         "cmd": f.get("cmd", ""), "text": f.get("text", ""), "files": f.get("files") or [],
                         "stored": bool(f.get("stored")), "reported": bool(f.get("reported"))})
    return rows


def view(path: Path, start: int, end: int, limit: int = VIEW_MAX_LINES) -> str:
    """Lines start..end of a transcript as one short line per call, result or user text."""
    out = []
    with open(path, "rb") as f:
        for n, raw in enumerate(f, 1):
            if n < start:
                continue
            if n > end:
                break
            try:
                rec = json.loads(raw)
            except ValueError:
                continue
            content = (rec.get("message") or {}).get("content") if isinstance(rec, dict) and isinstance(rec.get("message"), dict) else None
            if isinstance(content, str) and content.strip():
                out.append(f"L{n} {rec.get('type', '?').upper()}: {_cut(content)}")
            for b in content if isinstance(content, list) else []:
                if not isinstance(b, dict):
                    continue
                if b.get("type") == "tool_use":
                    out.append(f"L{n} {_call_line(b)}")
                elif b.get("type") == "tool_result":
                    out.append(f"L{n} {_result_line(b).strip()}")
                elif b.get("type") == "text" and _text([b]).strip():
                    out.append(f"L{n} SAID: {_cut(_text([b]))}")
    if limit and len(out) > limit:
        half = limit // 2
        out = out[:half] + [f"... {len(out) - limit} lines left out ..."] + out[-half:]
    return "\n".join(out)


def _lines(path: Path) -> int:
    with open(path, "rb") as f:
        return sum(1 for _ in f)


def sample(paths: Iterable[Path], hook_cmd: Sequence[str], out: Path, *, fixes_n: int, windows_n: int,
           window_lines: int = 400, seed: int = 0) -> int:
    """Write rows to label: detected fixes to judge (real: null) and windows to search for fixes (found: [])."""
    rng = random.Random(seed)
    files = transcripts(paths)
    found = detect(files, hook_cmd)
    rows = []
    for f in rng.sample(found, min(fixes_n, len(found))):
        rows.append({"transcript": f["transcript"], "line": f["line"], "real": None,
                     "view": view(Path(f["transcript"]), max(1, f["opened_line"] - VIEW_BEFORE), f["line"] + VIEW_AFTER)})
    for _ in range(windows_n):
        path = rng.choice(files)
        total = _lines(path)
        start = rng.randint(1, max(1, total - window_lines + 1))
        end = start + window_lines - 1
        rows.append({"transcript": str(path), "from": start, "to": end, "found": [], "view": view(path, start, end, limit=0)})
    out.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8", newline="\n")
    return len(rows)


def load_labels(path: Path) -> list[dict]:
    rows = []
    for line in jsonl.lines(Path(path).read_text(encoding="utf-8")):
        if line.strip():
            row = json.loads(line)
            row.pop("view", None)
            rows.append(row)
    return rows


def score(detected: list[dict], labels: list[dict], *, tolerance: int = 3) -> dict:
    """Recall over fixes a reader found in labelled windows; false-draft rate over the detections a reader judged."""
    by: dict[str, list[int]] = {}
    for d in detected:
        by.setdefault(d["transcript"], []).append(d["line"])
    found, hit, missed = 0, 0, []
    verdict: dict[tuple, bool] = {}
    for row in labels:
        if "from" in row:
            lines = row.get("found")
            for n in [lines] if isinstance(lines, int) else lines or []:
                found += 1
                if any(abs(n - d) <= tolerance for d in by.get(row["transcript"], [])):
                    hit += 1
                else:
                    missed.append({"transcript": row["transcript"], "found": n})
        elif isinstance(row.get("real"), bool):
            verdict[(row["transcript"], row["line"])] = row["real"]
    judged = [verdict[(d["transcript"], d["line"])] for d in detected if (d["transcript"], d["line"]) in verdict]
    false = sum(1 for real in judged if not real)
    return {"fixes": len(detected), "stored": sum(1 for d in detected if d.get("stored")),
            "reported": sum(1 for d in detected if d.get("reported")),
            "found": found, "found_detected": hit, "recall": hit / found if found else None, "missed": missed,
            "judged": len(judged), "false": false, "false_rate": false / len(judged) if judged else None,
            "unjudged": len(detected) - len(judged)}


def format_report(rep: dict, sessions: Optional[int] = None) -> str:
    where = f" in {sessions} transcripts" if sessions is not None else ""
    out = [f"{rep['fixes']} fixes{where}: {rep['stored']} stored within reach of the fix, {rep['reported']} with the error reported first"]
    if rep["found"]:
        out.append(f"fixes a reader found that the hook also found: {rep['found_detected']} of {rep['found']} ({rep['recall']:.0%})")
    if rep["judged"]:
        out.append(f"detections a reader judged not a fix: {rep['false']} of {rep['judged']} ({rep['false_rate']:.0%})")
    for m in rep["missed"][:20]:
        out.append(f"  missed {m['transcript']} line {m['found']}")
    return "\n".join(out)
