"""Replay of the hook's prepared candidates (#297): at each search an agent made, did the file hold what it found?"""
from __future__ import annotations

import json
import os
import random
import re
import subprocess
import tempfile
from pathlib import Path
from typing import Optional, Sequence

_HEAD = re.compile(r"^\[([A-Z]+)(?:/[A-Za-z_]+)? #(\d+)\]\s*(.*)$")


def _entries(text: str) -> list[dict]:
    out = []
    for line in text.split("\n"):
        m = _HEAD.match(line.strip())
        if m:
            out.append({"kind": m[1].lower(), "id": str(int(m[2])), "title": m[3].strip()})
    return out


def _unwrap(text: str) -> str:
    """A tool's structured answer arrives as the text of a JSON object with one ``result`` string."""
    if text.lstrip().startswith("{"):
        try:
            inner = json.loads(text).get("result")
        except (ValueError, AttributeError):
            return text
        if isinstance(inner, str):
            return inner
    return text


def _result_text(content) -> str:
    if isinstance(content, str):
        return _unwrap(content)
    if isinstance(content, list):
        return "\n".join(_unwrap(b.get("text", "")) for b in content
                         if isinstance(b, dict) and b.get("type") == "text")
    return ""


def _is_search(name) -> bool:
    return isinstance(name, str) and name.endswith("__search") and "mcm" in name


def targets(path) -> list[dict]:
    """Each store search in a transcript that found entries, with the byte offset where the hook last ran before it."""
    out, pending, seen = [], {}, set()
    pos = fire = 0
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
            for b in blocks:
                if b.get("type") == "tool_result" and b.get("tool_use_id") in pending:
                    query, offset = pending.pop(b["tool_use_id"])
                    found = _entries(_result_text(b.get("content")))
                    if found:
                        out.append({"transcript": str(path), "offset": offset, "query": query, "found": found})
            fire = pos
        elif rec.get("type") == "assistant":
            for b in blocks:
                if b.get("type") != "tool_use" or b.get("id") in seen or not _is_search(b.get("name")):
                    continue
                seen.add(b.get("id"))
                query = (b.get("input") or {}).get("query")
                if isinstance(query, str) and query.strip():
                    pending[b.get("id")] = (query.strip(), fire)
    return out


def sample(points: list[dict], n: int, *, seed: int = 0) -> list[dict]:
    """At most ``n`` points from each transcript, so one long session does not decide the number."""
    if not n:
        return points
    by: dict[str, list[int]] = {}
    for i, pt in enumerate(points):
        by.setdefault(pt["transcript"], []).append(i)
    rng = random.Random(seed)
    keep = sorted(i for name in sorted(by) for i in (by[name] if len(by[name]) <= n else rng.sample(by[name], n)))
    return [points[i] for i in keep]


def _run(hook_cmd: Sequence[str], event: dict, env: dict, command: str = "x-prepare") -> dict:
    p = subprocess.run([*hook_cmd, command], input=json.dumps(event).encode("utf-8"),
                       capture_output=True, env=env, timeout=1800)
    try:
        got = json.loads(p.stdout)
    except ValueError:
        return {}
    return got if isinstance(got, dict) else {}


def _answer(got: dict) -> dict:
    return {"queries": got.get("queries") or [], "entries": got.get("entries") or []}


def _ask(hook_cmd: Sequence[str], event: dict, env: dict) -> dict:
    return _answer(_run(hook_cmd, event, env))


def score(points: list[dict], hook_cmd: Sequence[str], *, kb_url: str, top: int = 3) -> dict:
    """A point is scorable when the store finds something for the agent's own query; it is a hit when one of
    the first ``top`` of those entries is among the candidates the hook prepared before the search. The
    chance figure scores each point against another point's candidates."""
    env = {k: v for k, v in os.environ.items() if not k.startswith(("MCM_", "CLAUDE"))}
    env["MCM_MCP_URL"] = kb_url
    rows, refs, cands = [], {}, {}
    with tempfile.TemporaryDirectory() as tmp:
        cwd = Path(tmp).resolve()
        (cwd / ".git").mkdir()
        for pt in points:
            if pt["query"] not in refs:
                refs[pt["query"]] = [(e["kind"], e["id"]) for e in _ask(
                    hook_cmd, {"cwd": str(cwd), "queries": [pt["query"]], "search": True}, env)["entries"]]
        cuts: dict[str, set] = {}
        for pt in points:
            if refs[pt["query"]]:
                cuts.setdefault(pt["transcript"], set()).add(pt["offset"])
        for transcript, offsets in cuts.items():
            uptos = sorted(offsets)
            got = _run(hook_cmd, {"cwd": str(cwd), "transcript_path": transcript, "uptos": uptos,
                                  "search": True}, env).get("results") or []
            for upto, one in zip(uptos, got):
                cands[(transcript, upto)] = _answer(one if isinstance(one, dict) else {})
    for pt in points:
        ref = refs[pt["query"]]
        row = {"transcript": pt["transcript"], "offset": pt["offset"], "query": pt["query"],
               "reference": len(ref), "scorable": bool(ref)}
        if ref:
            got = cands.get((pt["transcript"], pt["offset"]), _answer({}))
            cand = {(e["kind"], e["id"]) for e in got["entries"]}
            row.update(queries=got["queries"], candidates=len(cand), keys=sorted(cand), ref=ref[:top],
                       hit=any(k in cand for k in ref[:top]), top1=ref[0] in cand)
        rows.append(row)
    scored = [r for r in rows if r["scorable"]]
    n = len(scored)
    shift = n // 2
    chance = sum(any(tuple(k) in {tuple(c) for c in scored[(i + shift) % n]["keys"]} for k in r["ref"])
                 for i, r in enumerate(scored)) if n > 1 else 0
    hits = sum(r["hit"] for r in scored)
    for r in scored:
        del r["keys"], r["ref"]
    return {
        "points": len(rows), "scorable": n, "unscorable": len(rows) - n, "top": top,
        "hits": hits, "recall": hits / n if n else None, "chance_hits": chance,
        "top1_hits": sum(r["top1"] for r in scored),
        "no_candidates": sum(1 for r in scored if not r["candidates"]),
        "mean_queries": sum(len(r["queries"]) for r in scored) / n if n else None,
        "mean_candidates": sum(r["candidates"] for r in scored) / n if n else None,
        "misses": [{"transcript": r["transcript"], "offset": r["offset"], "query": r["query"],
                    "queries": r["queries"]} for r in scored if not r["hit"]],
        "rows": rows,
    }


def battery_recall(tasks, hook_cmd: Sequence[str], *, kb_url: str) -> dict:
    """For each task with a seed: do the candidates prepared from its prompt alone hold that seed."""
    env = {k: v for k, v in os.environ.items() if not k.startswith(("MCM_", "CLAUDE"))}
    env["MCM_MCP_URL"] = kb_url
    held, missed = [], []
    with tempfile.TemporaryDirectory() as tmp:
        cwd = Path(tmp).resolve()
        (cwd / ".git").mkdir()
        for t in tasks:
            wanted = _seed_words(t)
            if not wanted:
                continue
            got = _ask(hook_cmd, {"cwd": str(cwd), "prompt": t.prompt, "search": True}, env)
            titles = " | ".join(e["title"] for e in got["entries"])
            (held if any(w in titles for w in wanted) else missed).append(
                {"task": t.id, "queries": got["queries"], "candidates": len(got["entries"])})
    return {"tasks": len(held) + len(missed), "held": len(held), "missed": missed, "rows": held + missed}


def _seed_words(task) -> list[str]:
    return [w for s in task.seed for w in [s["args"].get("title") or s["args"].get("topic")
                                           or (s["args"].get("what_failed") or "")[:40]] if w]


def battery_admission(tasks, answers: dict, hook_cmd: Sequence[str], *, kb_url: str) -> dict:
    """For each task: prepare from the prompt, then offer the hook a Write of the task's planted answer.
    Counts the tasks where the seed is shown, and the entries shown that are not the seed."""
    env = {k: v for k, v in os.environ.items() if not k.startswith(("MCM_", "CLAUDE"))}
    env["MCM_MCP_URL"] = kb_url
    rows = []
    with tempfile.TemporaryDirectory() as tmp:
        cwd = Path(tmp).resolve()
        (cwd / ".git").mkdir()
        for t in tasks:
            wanted, files = _seed_words(t), answers.get(t.id) or {}
            if not wanted or not files:
                continue
            name, content = next(iter(files.items()))
            got = _run(hook_cmd, {"cwd": str(cwd), "prompt": t.prompt, "tool_name": "Write", "without": wanted,
                                  "tool_input": {"file_path": str(cwd / name), "content": content}}, env, "x-admit")
            scored = got.get("scored") or []
            shown = set(got.get("admitted") or [])
            seeds = [e for e in scored if any(w in e["title"] for w in wanted)]
            held = [e for e in got.get("entries") or scored if any(w in e["title"] for w in wanted)]
            seed_keys = {f"{e['kind']}:{e['id']}" for e in held}
            titles = {f"{e['kind']}:{e['id']}": e["title"] for e in scored}
            rows.append({"task": t.id, "file": name, "candidates": got.get("candidates", 0),
                         "shown_titles": [titles.get(k, k) for k in sorted(shown - seed_keys)],
                         "scored": [{**e, "seed": f"{e['kind']}:{e['id']}" in seed_keys} for e in scored],
                         "seed_in_candidates": bool(held), "seed_score": max((e["score"] for e in seeds), default=None),
                         "seed_shown": bool(seed_keys & shown), "others_shown": len(shown - seed_keys),
                         "shown_without_seed": len(got.get("admitted_without") or []),
                         "best_other": max((e["score"] for e in scored if f"{e['kind']}:{e['id']}" not in seed_keys),
                                           default=None)})
    return {"tasks": len(rows), "seed_shown": sum(r["seed_shown"] for r in rows),
            "seed_in_candidates": sum(r["seed_in_candidates"] for r in rows),
            "others_shown": sum(r["others_shown"] for r in rows),
            "shown_without_seed": sum(r["shown_without_seed"] for r in rows), "rows": rows}


def format_report(rep: dict) -> str:
    n = rep["scorable"]
    lines = [f"{rep['points']} searches that found something in the transcripts"]
    if rep["unscorable"]:
        lines.append(f"{rep['unscorable']} could not be scored: this store finds nothing for the agent's query")
    if not n:
        return "\n".join(lines + ["nothing to score"])
    lines += [
        f"candidates held one of the first {rep['top']} entries the search finds: "
        f"{rep['hits']} of {n} ({rep['hits'] / n:.0%})",
        f"candidates held the first entry: {rep['top1_hits']} of {n} ({rep['top1_hits'] / n:.0%})",
        f"with another point's candidates instead (chance): {rep['chance_hits']} of {n} "
        f"({rep['chance_hits'] / n:.0%})",
        f"no candidates at all: {rep['no_candidates']} of {n}",
        f"per point: {rep['mean_queries']:.1f} queries, {rep['mean_candidates']:.1f} candidates",
    ]
    return "\n".join(lines)


def load_points(path: Path) -> list[dict]:
    out = []
    for line in Path(path).read_text(encoding="utf-8").split("\n"):
        if line.strip():
            row = json.loads(line)
            if not isinstance(row, dict) or not {"transcript", "offset", "query"} <= set(row):
                raise ValueError(f"{path}: a point needs transcript, offset and query")
            out.append(row)
    return out
