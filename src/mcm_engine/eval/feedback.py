"""Does a learned per-entry usefulness weight beat the fixed one on sessions it never saw (#303)."""
from __future__ import annotations

import json
import random
from pathlib import Path
from typing import Iterable, Optional

from . import hook_outcomes as ho

VERSION = 1
PRIOR_A, PRIOR_B = 1.0, 4.0
WEIGHT_LO, WEIGHT_HI = 0.5, 2.0
SUPPRESS_SHOWN = 5
RETRY_AFTER = 30 * 86400.0
JUDGED = ("ran_ok", "call_failed", "fetched")
EFFECT = "fetched"
MIN_ENTRIES = 30
MAX_LOST = 0.05
ROUNDS = 2000


def weight(shown: int, effects: int) -> float:
    """The Go hook's fbWeight: a smoothed effect rate over its prior, clamped. No history gives 1."""
    if shown <= 0:
        return 1.0
    prior = PRIOR_A / (PRIOR_A + PRIOR_B)
    w = (float(effects) + PRIOR_A) / (float(shown) + PRIOR_A + PRIOR_B) / prior
    return min(max(w, WEIGHT_LO), WEIGHT_HI)


def suppressed(shown: int, effects: int, *, last: float, now: float) -> bool:
    return shown >= SUPPRESS_SHOWN and effects == 0 and now - last < RETRY_AFTER


def _files(paths: Iterable) -> list[Path]:
    files = []
    for p in map(Path, paths):
        files.extend(sorted(p.glob("*.jsonl")) if p.is_dir() else [p])
    return files


def load_sessions(paths: Iterable, *, window: int = 5) -> list[dict]:
    """One session per transcript that holds a lesson message: its start and its lesson messages in order.
    Each message lists (entry, had an effect) for a judged outcome, in the order the hook listed them."""
    seen, by_id = set(), {}
    for f in _files(paths):
        records = ho.load_records(f)
        stamps = [s for s in map(ho._stamp, records) if s is not None]
        for row in ho._label(records, window, f.stem):
            key = row.pop("_key")
            if row["kind"] != "lessons" or (key is not None and key in seen):
                continue
            seen.add(key)
            s = by_id.setdefault(f.stem, {"id": f.stem, "start": min(stamps) if stamps else 0.0, "messages": []})
            s["start"] = min(s["start"], min(stamps)) if stamps else s["start"]
            s["messages"].append({
                "at": row.get("at"), "outcome": row["outcome"], "judged": row["outcome"] in JUDGED,
                "entries": [(ref, row["outcome"] == EFFECT and ref in row.get("fetched_ids", ()))
                            for ref in row["ids"]]})
    return list(by_id.values())


def split(sessions: list[dict], share: float = 0.6) -> tuple[list[dict], list[dict]]:
    """Earliest ``share`` of sessions by start time, then the rest. Ties go by session id."""
    ordered = sorted(sessions, key=lambda s: (s["start"], s["id"]))
    k = int(len(ordered) * share)
    return ordered[:k], ordered[k:]


def usefulness(sessions: list[dict]) -> dict[str, dict]:
    """Per entry: times shown with a judged outcome, times with an effect, when last shown."""
    out: dict[str, dict] = {}
    for s in sessions:
        for m in s["messages"]:
            if not m["judged"]:
                continue
            for ref, effect in m["entries"]:
                e = out.setdefault(ref, {"s": 0, "e": 0, "t": 0.0})
                e["s"] += 1
                e["e"] += int(effect)
                e["t"] = max(e["t"], m["at"] or s["start"])
    return out


def _held(ledger: dict, ref: str, at: Optional[float]) -> bool:
    e = ledger.get(ref)
    return bool(e) and suppressed(e["s"], e["e"], last=e["t"], now=e["t"] if at is None else at)


def _side(sessions: list[dict]) -> dict:
    judged = [m for s in sessions for m in s["messages"] if m["judged"]]
    return {"sessions": len(sessions), "messages": len(judged),
            "injections": sum(len(m["entries"]) for m in judged),
            "entries": len({ref for m in judged for ref, _ in m["entries"]}),
            "effective": sum(1 for m in judged for _, eff in m["entries"] if eff)}


def _census(sessions: list[dict]) -> dict:
    counts, mix, in_sessions = {}, {}, {}
    for s in sessions:
        for m in s["messages"]:
            for ref, _ in m["entries"]:
                counts[ref] = counts.get(ref, 0) + 1
                in_sessions.setdefault(ref, set()).add(s["id"])
                mix[m["outcome"]] = mix.get(m["outcome"], 0) + 1
    starts = [s["start"] for s in sessions if s["start"]]
    return {"sessions": len(sessions), "messages": sum(len(s["messages"]) for s in sessions),
            "injections": sum(counts.values()), "entries": len(counts),
            "shown_2": sum(1 for n in counts.values() if n >= 2), "shown_5": sum(1 for n in counts.values() if n >= 5),
            "shown_10": sum(1 for n in counts.values() if n >= 10),
            "in_2_sessions": sum(1 for v in in_sessions.values() if len(v) >= 2),
            "labels": dict(sorted(mix.items(), key=lambda kv: -kv[1])),
            "first": min(starts) if starts else None, "last": max(starts) if starts else None}


def _replay(test: list[dict], ledger: dict) -> tuple[list[tuple[int, int, int]], dict, dict]:
    """Per test session (scored messages, learned picks with an effect, fixed picks with an effect);
    effective injections lost and in all; per suppressed entry its showings and its effective ones."""
    per, lost, held = [], {"effective": 0, "of": 0}, {}
    for s in test:
        n = learned = fixed = 0
        for m in s["messages"]:
            if not m["judged"] or not m["entries"]:
                continue
            open_ = []
            for ref, effect in m["entries"]:
                lost["of"] += int(effect)
                if _held(ledger, ref, m["at"]):
                    h = held.setdefault(ref, {"ref": ref, "shown": ledger[ref]["s"], "test_showings": 0, "effective_lost": 0})
                    h["test_showings"] += 1
                    h["effective_lost"] += int(effect)
                    lost["effective"] += int(effect)
                else:
                    e = ledger.get(ref)
                    open_.append((-(weight(e["s"], e["e"]) if e else 1.0), len(open_), effect))
            if not open_:
                continue
            n += 1
            learned += int(min(open_)[2])
            fixed += int(m["entries"][0][1])
        per.append((n, learned, fixed))
    return per, lost, held


def _delta(per: list[tuple[int, int, int]]) -> Optional[float]:
    n = sum(p[0] for p in per)
    return (sum(p[1] for p in per) - sum(p[2] for p in per)) / n if n else None


def gate(sessions: list[dict], *, share: float = 0.6, seed: int = 0, rounds: int = ROUNDS) -> dict:
    """The pre-registered measure (issue #303): usefulness from the train sessions, frozen, replayed on the test ones."""
    train, test = split(sessions, share)
    ledger = usefulness(train)
    per, lost, held = _replay(test, ledger)
    listed = {ref for s in test for m in s["messages"] if m["judged"] for ref, _ in m["entries"]}
    exercised = sum(1 for ref, e in ledger.items() if e["s"] >= SUPPRESS_SHOWN and ref in listed)
    scored = sum(p[0] for p in per)
    delta, interval = _delta(per), None
    if scored:
        rng = random.Random(seed)
        draws = []
        for _ in range(rounds):
            d = _delta([per[rng.randrange(len(per))] for _ in per])
            if d is not None:
                draws.append(d)
        draws.sort()
        interval = [draws[int(0.025 * len(draws))], draws[max(int(0.975 * len(draws)) - 1, 0)]]
    reasons = []
    if exercised < MIN_ENTRIES:
        reasons.append(f"{exercised} entries shown {SUPPRESS_SHOWN}+ times in train are also listed in test; "
                       f"{MIN_ENTRIES} are needed")
    if not lost["of"]:
        reasons.append("no injection in test had an effect")
    if not scored:
        reasons.append("no test message could be scored")
    if reasons:
        verdict = "cannot be decided"
    elif interval[0] > 0 and lost["effective"] <= MAX_LOST * lost["of"]:
        verdict = "passes"
    else:
        verdict = "does not pass"
        if interval[0] <= 0:
            reasons.append("the interval of the difference does not lie above 0")
        if lost["effective"] > MAX_LOST * lost["of"]:
            reasons.append(f"more than {MAX_LOST:.0%} of effective injections would be lost")
    return {"verdict": verdict, "reasons": reasons, "split": share, "seed": seed, "rounds": rounds,
            "census": _census(sessions), "train": _side(train), "test": _side(test),
            "train_ids": [s["id"] for s in train], "test_ids": [s["id"] for s in test],
            "exercised_entries": exercised, "scored_messages": scored,
            "fixed": {"effective": sum(p[2] for p in per), "of": scored},
            "learned": {"effective": sum(p[1] for p in per), "of": scored},
            "delta": delta, "interval": interval, "lost": lost,
            "suppressed": sorted(held.values(), key=lambda h: (-h["effective_lost"], h["ref"])),
            "ledger": {"version": VERSION, "entries": dict(sorted(ledger.items()))}}


def _share(part: int, whole: int) -> str:
    return f"{part} of {whole} ({part / whole:.1%})" if whole else f"unavailable ({part} of 0)"


def _day(ts: Optional[float]) -> str:
    from datetime import datetime, timezone

    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d") if ts else "unknown"


def format_report(rep: dict) -> str:
    c, tr, te = rep["census"], rep["train"], rep["test"]
    labels = ", ".join(f"{k} {v}" for k, v in c["labels"].items()) or "none"
    lines = [
        f"lesson injections: {c['injections']} in {c['messages']} messages, {c['entries']} entries, "
        f"{c['sessions']} sessions, {_day(c['first'])} to {_day(c['last'])}",
        f"  entries shown 2+ times: {c['shown_2']}; 5+: {c['shown_5']}; 10+: {c['shown_10']}; "
        f"in 2+ sessions: {c['in_2_sessions']}",
        f"  labels per injection: {labels}",
        f"train: {tr['sessions']} sessions, {tr['entries']} entries, {tr['injections']} judged injections, "
        f"{tr['effective']} with an effect",
        f"test: {te['sessions']} sessions, {te['entries']} entries, {te['injections']} judged injections, "
        f"{te['effective']} with an effect",
        f"entries shown {SUPPRESS_SHOWN}+ times in train and listed in test: {rep['exercised_entries']} "
        f"(needed: {MIN_ENTRIES})",
        f"scored test messages (one pick a side): {rep['scored_messages']}",
        f"  fixed picks with an effect:   {_share(rep['fixed']['effective'], rep['fixed']['of'])}",
        f"  learned picks with an effect: {_share(rep['learned']['effective'], rep['learned']['of'])}",
    ]
    if rep["delta"] is None:
        lines.append("  difference (learned - fixed): unavailable")
    else:
        lo, hi = rep["interval"]
        lines.append(f"  difference (learned - fixed): {rep['delta']:+.3f}, 95% interval [{lo:+.3f}, {hi:+.3f}] "
                     f"(bootstrap over {te['sessions']} test sessions, {rep['rounds']} rounds, seed {rep['seed']})")
    lines.append(f"effective injections lost to suppression: {_share(rep['lost']['effective'], rep['lost']['of'])} "
                 f"(allowed: {MAX_LOST:.0%})")
    lines.append(f"entries suppressed in test: {len(rep['suppressed'])}")
    for h in rep["suppressed"]:
        lines.append(f"  {h['ref']}: shown {h['shown']} times in train, listed {h['test_showings']} times in test, "
                     f"{h['effective_lost']} effective lost")
    lines.append(f"verdict: {rep['verdict']}" + (" (" + "; ".join(rep["reasons"]) + ")" if rep["reasons"] else ""))
    lines.append("MCM_FEEDBACK may default to live" if rep["verdict"] == "passes" else "MCM_FEEDBACK stays off by default")
    return "\n".join(lines)


def usefulness_report(file: Path, events: Path, *, now: float, since_ts: float = 0.0, top: int = 10) -> dict:
    """What the hook's own usefulness file and event log say (#303)."""
    state, entries = "ok", {}
    try:
        data = json.loads(Path(file).read_text(encoding="utf-8"))
        entries = data["entries"] if data.get("version") == VERSION and isinstance(data.get("entries"), dict) else None
        if entries is None:
            state, entries = "unreadable", {}
    except FileNotFoundError:
        state = "missing"
    except (OSError, ValueError, AttributeError, KeyError):
        state = "unreadable"
    rows = []
    for ref, e in entries.items():
        if isinstance(e, dict):
            rows.append({"ref": ref, "shown": int(e.get("s") or 0), "effects": int(e.get("e") or 0),
                         "last": float(e.get("t") or 0.0)})
    rows.sort(key=lambda r: (-r["shown"], r["ref"]))
    slim = lambda r: {"ref": r["ref"], "shown": r["shown"], "effects": r["effects"]}
    audited = {"admissions": 0, "changed": 0, "held_back": 0, "of_lookups": 0}
    updates = {"n": 0, "shown": 0, "effects": 0}
    try:
        lines = ho.load_records(Path(events))
    except OSError:
        lines = []
    for e in lines:
        if e.get("ts", 0) < since_ts:
            continue
        if e.get("action") == "feedback_update":
            updates["n"] += 1
            updates["shown"] += int(e.get("shown") or 0)
            updates["effects"] += int(e.get("effects") or 0)
        if e.get("action") != "lessons":
            continue
        audited["of_lookups"] += 1
        f = e.get("feedback")
        if isinstance(f, dict):
            audited["admissions"] += 1
            audited["changed"] += int(bool(f.get("changed")))
            audited["held_back"] += sum(1 for x in f.get("entries") or [] if x.get("suppressed") and x.get("fixed"))
    return {"file": state, "path": str(file), "entries": len(rows),
            "shown": sum(r["shown"] for r in rows), "effects": sum(r["effects"] for r in rows),
            "by_shown": [slim(r) for r in rows[:top]],
            "suppressed": [slim(r) for r in rows if suppressed(r["shown"], r["effects"], last=r["last"], now=now)],
            "ranked_up": [{**slim(r), "weight": weight(r["shown"], r["effects"])} for r in rows
                          if weight(r["shown"], r["effects"]) > 1.0],
            "audited": audited, "updates": updates}


def format_usefulness(rep: dict) -> str:
    if rep["file"] != "ok":
        return f"usefulness: unavailable ({rep['file']} file {rep['path']})"
    n = rep["entries"]
    pair = lambda r: f"{r['ref']} {r['effects']}/{r['shown']}"
    rate = (f"{rep['effects']} of {rep['shown']} showings had an effect ({rep['effects'] / rep['shown']:.1%})"
            if rep["shown"] else "effect rate unavailable (0 showings)")
    a = rep["audited"]
    changed = (f"changed {a['changed']} of {a['admissions']} audited admissions" if a["admissions"]
               else "changed unavailable (0 audited admissions)")
    lines = [f"usefulness ({rep['path']}): {n} entries, {rate}",
             "  most shown (effects/shown): " + (", ".join(pair(r) for r in rep["by_shown"]) or "none"),
             f"  suppressed: {len(rep['suppressed'])} of {n} entries"
             + (": " + ", ".join(pair(r) for r in rep["suppressed"]) if rep["suppressed"] else ""),
             f"  ranked up: {len(rep['ranked_up'])} of {n} entries"
             + (": " + ", ".join(f"{pair(r)} x{r['weight']:.2f}" for r in rep["ranked_up"]) if rep["ranked_up"] else ""),
             f"  {changed}; {a['held_back']} entries held back; {a['of_lookups']} lesson lookups in the log",
             f"  updates: {rep['updates']['n']} ({rep['updates']['shown']} showings, {rep['updates']['effects']} effects)"]
    return "\n".join(lines)
