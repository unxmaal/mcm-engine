"""Replay of the prepared hook's admission at the calls two readers already labelled (#339)."""
from __future__ import annotations

import json
import os
import subprocess
import tempfile
from pathlib import Path
from typing import Iterable, Optional, Sequence

from . import lesson_labels as ll

SOURCES = ("candidates", "store", "line")
PATHS = ("kind", "stand-out")
MISSING = ("window", "hook", "store")
TOP_TERMS = 12


def calls(path) -> dict[str, dict]:
    """Each tool call of a transcript's main thread, with the byte offset where the hook last ran before it,
    the call whose result came last before it and the working directory it ran in."""
    out: dict[str, dict] = {}
    by_id: dict[str, dict] = {}
    pos = fire = 0
    last = None
    for raw in Path(path).read_bytes().split(b"\n"):
        pos += len(raw) + 1
        if not raw.strip():
            continue
        try:
            rec = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(rec, dict) or rec.get("isSidechain"):
            continue
        message = rec.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        blocks = [b for b in content if isinstance(b, dict)] if isinstance(content, list) else []
        if rec.get("type") == "user":
            results = [by_id[b["tool_use_id"]] for b in blocks
                       if b.get("type") == "tool_result" and b.get("tool_use_id") in by_id]
            last = results[-1] if results else None
            fire = pos
        elif rec.get("type") == "assistant":
            for b in blocks:
                if b.get("type") != "tool_use" or not b.get("id") or b["id"] in by_id:
                    continue
                call = {"tool_name": str(b.get("name") or ""),
                        "tool_input": b.get("input") if isinstance(b.get("input"), dict) else {}}
                by_id[b["id"]] = call
                cwd = rec.get("cwd")
                out[b["id"]] = {**call, "upto": fire, "last": last, "cwd": cwd if isinstance(cwd, str) else ""}
    return out


def points(files: Iterable[Path], labels: list[dict]) -> list[dict]:
    """One point per label, in label order: the hooked call, its cut and the entry shown. A label whose
    window or call is not in the transcripts is kept and marked missing."""
    files = list(files)
    shown = {(w["session"], w["tool_use_id"], w["entry"]): w for w in ll.windows_of(files)}
    by_session = {f.stem: f for f in files}
    made: dict[str, dict] = {}
    out = []
    for row in labels:
        key = (row["session"], row["tool_use_id"], row["entry"])
        pt = {"session": key[0], "tool_use_id": key[1], "entry": key[2], "labels": list(row["labels"])}
        w, f = shown.get(key), by_session.get(key[0])
        if f is not None and key[0] not in made:
            made[key[0]] = calls(f)
        call = made.get(key[0], {}).get(key[1])
        if w is None or call is None:
            out.append({**pt, "missing": "window"})
            continue
        out.append({**pt, "title": w["title"], "fix": w["fix"], "transcript": str(f), **call})
    return out


def replay(pts: list[dict], hook_cmd: Sequence[str], *, kb_url: str = "") -> list[dict]:
    """Each point with the hook's own answer for it; a point the hook did not answer is marked missing."""
    env = {k: v for k, v in os.environ.items() if not k.startswith(("MCM_", "CLAUDE"))}
    if kb_url:
        env["MCM_MCP_URL"] = kb_url
    by_file: dict[str, list[int]] = {}
    for i, pt in enumerate(pts):
        if "missing" not in pt:
            by_file.setdefault(pt["transcript"], []).append(i)
    rows = [dict(pt) for pt in pts]
    with tempfile.TemporaryDirectory() as tmp:
        cwd = Path(tmp).resolve()
        (cwd / ".git").mkdir()
        for transcript, idx in by_file.items():
            idx = sorted(idx, key=lambda i: pts[i]["upto"])
            kind_id = [pts[i]["entry"].split(":", 1) for i in idx]
            event = {"cwd": str(cwd), "transcript_path": transcript, "search": bool(kb_url), "points": [
                {"upto": pts[i]["upto"], "tool_name": pts[i]["tool_name"], "tool_input": pts[i]["tool_input"],
                 "last": pts[i]["last"], "cwd": pts[i].get("cwd", ""),
                 "entry": {"kind": k, "id": n, "title": pts[i]["title"], "fix": pts[i]["fix"]}}
                for i, (k, n) in zip(idx, kind_id)]}
            p = subprocess.run([*hook_cmd, "x-fit"], input=json.dumps(event).encode("utf-8"),
                               capture_output=True, env=env, timeout=1800)
            try:
                got = json.loads(p.stdout).get("results")
            except (ValueError, AttributeError):
                got = None
            if not isinstance(got, list) or len(got) != len(idx):
                for i in idx:
                    rows[i]["missing"] = "hook"
                continue
            for i, one in zip(idx, got):
                rows[i].update(one)
                if one.get("lookup_failed"):
                    rows[i]["missing"] = "store"
    return rows


def _agreed(row: dict) -> Optional[str]:
    a, b = row["labels"]
    return a if a == b else None


def _terms(rows: list[dict]) -> list[dict]:
    n: dict[tuple, int] = {}
    generic = {}
    for r in rows:
        for key in {(t["from"], t["term"]) for t in r["terms"]}:
            n[key] = n.get(key, 0) + 1
        for t in r["terms"]:
            generic[(t["from"], t["term"])] = bool(t.get("generic"))
    return [{"from": f, "term": t, "windows": c, "generic": generic[(f, t)]}
            for (f, t), c in sorted(n.items(), key=lambda kv: (-kv[1], kv[0]))]


def _unfit(unfit: list[dict]) -> dict:
    let_in = [r for r in unfit if r["admitted"]]
    return {
        "windows": len(unfit), "silent": len(unfit) - len(let_in), "admitted": len(let_in),
        "share": (len(unfit) - len(let_in)) / len(unfit) if unfit else None,
        "by_path": {p: sum(1 for r in let_in if r["path"] == p) for p in PATHS},
        "by_source": {s: {"windows": sum(1 for r in unfit if r["source"] == s),
                          "admitted": sum(1 for r in let_in if r["source"] == s)} for s in SOURCES},
        "by_term": _terms(let_in),
    }


def _kept(followed: list[dict]) -> dict:
    kept = sum(1 for r in followed if r["admitted"])
    return {"windows": len(followed), "kept": kept, "share": kept / len(followed) if followed else None}


def _open(r: dict) -> dict:
    return {**r["open"], "source": r["source"]}


def report(rows: list[dict]) -> dict:
    done = [r for r in rows if "missing" not in r]
    both = [(r, _agreed(r)) for r in done]
    unfit = [r for r, a in both if a == "not_applicable"]
    followed = [r for r, a in both if a == "followed"]

    def same(r: dict) -> bool:
        return r["admitted"] and r["source"] == "candidates"

    return {
        "labels": len(rows), "replayed": len(done),
        "not_replayed": {why: sum(1 for r in rows if r.get("missing") == why) for why in MISSING},
        "answers": {a: sum(1 for _, got in both if got == a) for a in ll.ANSWERS},
        "disagreed": sum(1 for _, got in both if got is None),
        "sources": {s: sum(1 for r in done if r["source"] == s) for s in SOURCES},
        "line_page_full": sum(1 for r in done if r["source"] == "line" and r.get("lookup_full")),
        "not_applicable": {
            **_unfit(unfit),
            "not_admissible": sum(1 for r in unfit if not r["admissible"]),
            "turned_down": sum(1 for r in unfit if r["admissible"] and not r["admitted"]),
            "end_to_end": {"same": sum(1 for r in unfit if same(r)),
                           "other": sum(1 for r in unfit if not same(r) and r["shown"]),
                           "nothing": sum(1 for r in unfit if not same(r) and not r["shown"])},
        },
        "followed": {**_kept(followed), "end_to_end_same": sum(1 for r in followed if same(r))},
        "open": {"not_applicable": _unfit([_open(r) for r in unfit]), "followed": _kept([_open(r) for r in followed])},
    }


def _share(n: int, of: int) -> str:
    return f"{n} of {of} ({n / of:.0%})" if of else "unavailable (no such window)"


def format_report(rep: dict) -> str:
    na, kept, src, miss = rep["not_applicable"], rep["followed"], rep["sources"], rep["not_replayed"]
    out = [f"{rep['labels']} labelled windows; {rep['replayed']} replayed through the hook's admission"]
    if "store" in rep:
        out.insert(0, f"store: {rep['store']}" if rep["store"] else "no store: every entry is built from its lesson line")
    if miss["window"]:
        out.append(f"{miss['window']} name a window or call that is not in these transcripts")
    if miss["hook"]:
        out.append(f"{miss['hook']} got no answer from the hook")
    if miss["store"]:
        out.append(f"{miss['store']} could not be looked up in the store (it did not answer, or the entry's kind "
                   "has no lookup), left out")
    out.append("both readers: " + ", ".join(f"{a} {n}" for a, n in rep["answers"].items())
               + f"; {rep['disagreed']} disagreed, left out")
    out.append(f"the entry shown was: among the prepared candidates {src['candidates']}, in the store but not "
               f"among them {src['store']}, in neither (built from its lesson line) {src['line']}")
    if rep["line_page_full"]:
        out.append(f"  for {rep['line_page_full']} of them the lookup filled its page without the entry, so the "
                   "store may hold it below the cut")
    out.append(f"not applicable, admission stays silent when offered the entry: {_share(na['silent'], na['windows'])}")
    out.append(f"  silent because the call is not one admission acts on: {na['not_admissible']}; "
               f"scored and turned down: {na['turned_down']}")
    out += _admitted_lines(na)
    out.append(f"followed, admission keeps the entry: {_share(kept['kept'], kept['windows'])}")
    e2e = na["end_to_end"]
    out.append(f"with only its own candidates, on the not-applicable windows the hook shows: the same entry "
               f"{e2e['same']}, another entry {e2e['other']}, nothing {e2e['nothing']}")
    wide = rep["open"]
    out.append("with the gate set aside, every call counted (the score alone; a hook that does not exist):")
    out.append(f"  not applicable, silent: {_share(wide['not_applicable']['silent'], wide['not_applicable']['windows'])}")
    out += _admitted_lines(wide["not_applicable"])
    out.append(f"  followed, kept: {_share(wide['followed']['kept'], wide['followed']['windows'])}")
    return "\n".join(out)


def _admitted_lines(na: dict) -> list[str]:
    out = [f"  still admitted: {na['admitted']} (" + ", ".join(f"{p} {n}" for p, n in na["by_path"].items()) + ")",
           "  still admitted, by where the entry came from: " + ", ".join(
               f"{s} {v['admitted']} of {v['windows']}" for s, v in na["by_source"].items())]
    if na["by_term"]:
        top = na["by_term"][:TOP_TERMS]
        out.append("  terms of the call that matched an admitted entry (windows): " + ", ".join(
            f"{t['from']} {t['term']} {t['windows']}" for t in top)
            + (f", and {len(na['by_term']) - len(top)} more" if len(na["by_term"]) > len(top) else ""))
    return out
