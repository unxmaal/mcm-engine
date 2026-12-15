"""Which of the hook's lookup query words pay off, read from its events log (#353)."""
from __future__ import annotations

import json
import math
import re
from pathlib import Path
from typing import Iterable, Optional

from . import hook_outcomes as ho

CLASSES = ("number", "path", "identifier", "word", "phrase", "other")
SOURCES = ("failure", "call", "words", "file", "said", "ask", "loose")
NOT_LOGGED = "not logged"
KINDS = {"r": "rule", "k": "knowledge", "n": "negative", "e": "error"}
FRESH_SECONDS = 1800.0
PAYOFFS = ("admitted", "shown", "opened", "fetched")
_NUMBER = re.compile(r"#?\d+(?:[.,]\d+)*")
_FILE = re.compile(r"\.?[\w-]+(?:\.[\w-]+)*\.[A-Za-z][A-Za-z0-9]{0,4}|\.[A-Za-z][\w-]*")
_TOKEN = re.compile(r"_*[^\W_]+(?:[_-]+[^\W_]+)*_*")
_CAMEL = re.compile(r"[a-z][A-Z]")
_COMPACT = re.compile(r"([a-z])(\d+)")


def classify(query: str) -> str:
    """The shape of a query, one of CLASSES; anything not listed is ``other``."""
    q = query.strip()
    if len(q.split()) > 1:
        return "phrase"
    if _NUMBER.fullmatch(q):
        return "number"
    if "/" in q or "\\" in q or _FILE.fullmatch(q):
        return "path"
    if _TOKEN.fullmatch(q):
        if q.isalpha() and not _CAMEL.search(q):
            return "word"
        return "identifier"
    return "other"


def _entry(compact: str) -> str:
    m = _COMPACT.fullmatch(compact)
    return f"{KINDS[m[1]]}:{int(m[2])}" if m and m[1] in KINDS else compact


def load(paths: Iterable) -> tuple[list[dict], dict]:
    """Every distinct row of the logs named. A row found twice counts once."""
    rows, seen = [], set()
    stats = {"logs": [str(p) for p in paths], "rows": 0, "malformed": 0, "repeated": 0}
    for path in stats["logs"]:
        for line in Path(path).read_bytes().decode("utf-8", "replace").split("\n"):
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                rec = None
            if not isinstance(rec, dict):
                stats["malformed"] += 1
                continue
            key = json.dumps(rec, sort_keys=True)
            if key in seen:
                stats["repeated"] += 1
                continue
            seen.add(key)
            rows.append(rec)
    stats["rows"] = len(rows)
    return rows, stats


def _number(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _strings(v) -> bool:
    return isinstance(v, list) and all(isinstance(s, str) for s in v)


def _lookup(rec: dict) -> Optional[dict]:
    """A prepare row checked, or None when its shape is not one this reader knows."""
    queries, session = rec.get("queries"), rec.get("session_id")
    if not (_strings(queries) and isinstance(session, str) and session and _number(rec.get("ts"))):
        return None
    out = {"ts": float(rec["ts"]), "session": session, "queries": queries, "status": str(rec.get("status") or ""),
           "ms": rec.get("ms") if _number(rec.get("ms")) else None,
           "asked": rec.get("asked") if isinstance(rec.get("asked"), int) and not isinstance(rec.get("asked"), bool) else None,
           "fresh": None, "src": None, "found": None, "counts": None, "deferred": None}
    if "src" in rec:
        if not (_strings(rec["src"]) and len(rec["src"]) == len(queries)):
            return None
        out["src"] = rec["src"]
    if "fresh" not in rec:
        return out if not {"found", "counts", "deferred"} & set(rec) else None
    fresh = rec["fresh"]
    if not (isinstance(fresh, list) and all(isinstance(i, int) and not isinstance(i, bool) and 0 <= i < len(queries)
                                            for i in fresh) and len(set(fresh)) == len(fresh)):
        return None
    out["fresh"] = fresh
    if "deferred" in rec:
        waits = rec["deferred"]
        if not (isinstance(waits, list) and all(isinstance(i, int) and not isinstance(i, bool) and 0 <= i < len(queries)
                                                and i not in fresh for i in waits) and len(set(waits)) == len(waits)):
            return None
        out["deferred"] = waits
    if out["status"] == "ok":
        found, counts = rec.get("found"), rec.get("counts")
        if not (isinstance(found, list) and isinstance(counts, list) and len(found) == len(counts) == len(fresh)
                and all(_strings(f) for f in found)
                and all(isinstance(n, int) and not isinstance(n, bool) and n >= len(f) for n, f in zip(counts, found))):
            return None
        out["found"], out["counts"] = [[_entry(i) for i in f] for f in found], counts
    return out


def transcript_facts(paths: Iterable, *, window: int = 5) -> list[tuple]:
    """(session, time, entry, what) for each lesson the agent was shown or then opened, and each entry it fetched.
    A subagent's file counts for the session its records name."""
    files = []
    for p in map(Path, paths):
        files += sorted(p.glob("*.jsonl")) + sorted(p.glob("*/subagents/*.jsonl")) if p.is_dir() else [p]
    facts, owner, seen = [], {}, set()
    for f in files:
        for rec in ho.load_records(f):
            owner.setdefault(f.stem, str(rec.get("sessionId") or f.stem))
            at = ho._stamp(rec)
            for b in ho._blocks(rec):
                if b.get("type") != "tool_use" or not b.get("id") or b["id"] in seen or at is None:
                    continue
                seen.add(b["id"])
                entry = ho._fetched_id({"name": str(b.get("name") or ""),
                                        "input": b.get("input") if isinstance(b.get("input"), dict) else {}})
                if entry:
                    facts.append((owner[f.stem], at, entry, "fetched"))
    for row in ho.label_paths(files, window=window):
        if row["kind"] != "lessons" or row.get("at") is None:
            continue
        session = owner.get(row["session"], row["session"])
        facts += [(session, row["at"], i, "shown") for i in row["ids"]]
        facts += [(session, row["at"], i, "opened") for i in row.get("fetched_ids") or []]
    return facts


def _rank(values: list, share: float):
    ordered = sorted(values)
    return ordered[max(0, math.ceil(share * len(ordered)) - 1)]


def _spread(values: list) -> Optional[dict]:
    return {"median": _rank(values, 0.5), "p95": _rank(values, 0.95), "max": max(values)} if values else None


class _Tally:
    def __init__(self):
        self.names, self.listed, self.sent, self.measured, self.returned = set(), 0, 0, 0, 0
        self.empty, self.capped, self.entries, self.sources, self.new = 0, 0, set(), {}, None
        self.paid = {k: set() for k in PAYOFFS}
        self.deferred = None

    def row(self, name: str, total_sent: int, payoffs: tuple, group: bool) -> dict:
        known = self.measured > 0
        out = {"name": name}
        if group:
            out["queries"] = len(self.names)
        out.update({"listed": self.listed, "sent": self.sent,
                    "share": round(self.sent / total_sent, 4) if total_sent else None, "measured": self.measured,
                    "returned": self.returned if known else None, "distinct": len(self.entries) if known else None,
                    "empty": self.empty if known else None, "capped": self.capped if known else None,
                    "deferred": self.deferred})
        if self.new is not None:
            out["new"] = self.new if known else None
        for k in payoffs:
            out[k] = len(self.paid[k]) if known else None
        return out


def measure(rows: list[dict], stats: Optional[dict] = None, facts: Optional[list] = None) -> dict:
    """The yield report. ``facts`` are transcript_facts; without them only what the log holds is counted."""
    payoffs = PAYOFFS if facts is not None else PAYOFFS[:1]
    lookups, events, bad = [], [], 0
    for rec in rows:
        if rec.get("action") == "prepare":
            got = _lookup(rec)
            bad += got is None
            if got:
                got["order"] = json.dumps(rec, sort_keys=True)
                lookups.append(got)
        elif rec.get("action") == "lessons" and rec.get("status") == "injected":
            if _strings(rec.get("ids")) and isinstance(rec.get("session_id"), str) and _number(rec.get("ts")):
                events += [(rec["session_id"], float(rec["ts"]), i, "admitted") for i in rec["ids"]]
            else:
                bad += 1
    sessions = {lk["session"] for lk in lookups}
    events = [e for e in events + list(facts or []) if e[0] in sessions]
    stream = sorted([(lk["ts"], 0, lk["order"], lk) for lk in lookups]
                    + [(e[1], 1, json.dumps(e), e) for e in events], key=lambda t: t[:3])

    by_query, by_class, by_source, by_place = {}, {c: _Tally() for c in CLASSES}, {}, {}
    live: dict[str, dict] = {}
    paid = {k: {"events": 0, "credited": 0, "lookups": set(), "unlinked": {}} for k in payoffs}
    worked_out = unknown = with_results = 0
    for _, is_event, _, item in stream:
        if is_event:
            session, ts, entry, what = item
            state = live.get(session)
            tally = paid[what]
            tally["events"] += 1
            if state is None or ts - state["ts"] > FRESH_SECONDS:
                why = "no live lookup"
            else:
                held = [(q, h) for q, h in state["have"].items() if h is not None and entry in h["ids"]]
                if held:
                    tally["credited"] += 1
                    tally["lookups"].add(state["n"])
                    for q, h in held:
                        for t in (by_query[q], by_class[classify(q)], by_source[h["src"]], by_place[h["at"]]):
                            t.paid[what].add((session, entry))
                    continue
                why = ("results not in the log" if any(h is None for h in state["have"].values())
                       else "past the id cap" if any(h["capped"] for h in state["have"].values())
                       else "not among the candidates")
            tally["unlinked"][why] = tally["unlinked"].get(why, 0) + 1
            continue
        lk = item
        state = live.get(lk["session"])
        fresh = lk["fresh"]
        if fresh is None:
            was = set(state["queries"]) if state and lk["ts"] - state["ts"] <= FRESH_SECONDS else set()
            guess = [i for i, q in enumerate(lk["queries"]) if q not in was]
            fresh = guess if len(guess) == lk["asked"] else None
            worked_out += fresh is not None
            unknown += fresh is None
        with_results += lk["fresh"] is not None
        have = {}
        waits = lk["deferred"]
        for i, q in enumerate(lk["queries"]):
            src = NOT_LOGGED if lk["src"] is None else lk["src"][i] if lk["src"][i] in SOURCES else "other"
            tallies = (by_query.setdefault(q, _Tally()), by_class[classify(q)], by_source.setdefault(src, _Tally()),
                       by_place.setdefault(i, _Tally()))
            by_place[i].new = by_place[i].new or 0
            for t in tallies:
                t.names.add(q)
                t.listed += 1
                t.sent += fresh is not None and i in fresh
                if waits is not None:
                    t.deferred = (t.deferred or 0) + (i in waits)
            by_query[q].sources[src] = by_query[q].sources.get(src, 0) + 1
            if waits is not None and i in waits:
                have[q] = {"ids": set(), "capped": False, "src": src, "at": i, "now": False, "waiting": True}
            elif lk["found"] is not None and i in fresh:
                k = fresh.index(i)
                ids, count = lk["found"][k], lk["counts"][k]
                for t in tallies:
                    t.measured += 1
                    t.returned += count
                    t.empty += count == 0
                    t.capped += count > len(ids)
                    t.entries.update(ids)
                have[q] = {"ids": set(ids), "capped": count > len(ids), "src": src, "at": i, "now": True}
            elif (lk["fresh"] is not None and state and state["have"].get(q) is not None
                  and not state["have"][q].get("waiting")):
                have[q] = {**state["have"][q], "src": src, "at": i, "now": False}
            else:
                have[q] = None
        before: set = set()
        for h in filter(None, have.values()):
            if h["now"]:
                by_place[h["at"]].new += len(h["ids"] - before)
            before |= h["ids"]
        if lk["status"] == "ok":
            live[lk["session"]] = {"ts": lk["ts"], "queries": lk["queries"], "have": have, "n": lk["order"]}

    total = sum(t.sent for t in by_query.values())
    queries = []
    for q, t in by_query.items():
        row = t.row(q, total, payoffs, group=False)
        row["class"], row["sources"] = classify(q), dict(sorted(t.sources.items()))
        queries.append(row)
    queries.sort(key=lambda r: (-r["sent"], -r["listed"], r["name"]))
    order = [*SOURCES, "other", NOT_LOGGED]
    status: dict[str, int] = {}
    for lk in lookups:
        status[lk["status"]] = status.get(lk["status"], 0) + 1
    not_ok = sum(n for s, n in status.items() if s != "ok")
    timed: dict[int, list] = {}
    for lk in lookups:
        if lk["ms"] is not None and lk["asked"] is not None:
            timed.setdefault(lk["asked"], []).append(lk["ms"])
    rep = dict(stats or {})
    rep.update({
        "bad_shape": bad, "lookups": len(lookups), "sessions": len(sessions), "with_results": with_results,
        "sent_only": len(lookups) - with_results, "asked_worked_out": worked_out, "asked_unknown": unknown,
        "cost": {"ms": _spread([lk["ms"] for lk in lookups if lk["ms"] is not None]),
                 "queries": _spread([len(lk["queries"]) for lk in lookups]),
                 "asked": _spread([lk["asked"] for lk in lookups if lk["asked"] is not None]),
                 "deferred": _spread([len(lk["deferred"]) for lk in lookups if lk["deferred"] is not None]),
                 "by_asked": [{"asked": k, "lookups": len(v), "ms": _spread(v)} for k, v in sorted(timed.items())],
                 "status": dict(sorted(status.items())), "not_ok": not_ok,
                 "not_ok_share": round(not_ok / len(lookups), 4) if lookups else None},
        "deferred_logged": sum(lk["deferred"] is not None for lk in lookups),
        "transcripts": facts is not None,
        "paid": {k: {**v, "lookups": len(v["lookups"]), "unlinked": dict(sorted(v["unlinked"].items()))}
                 for k, v in paid.items()},
        "classes": [by_class[c].row(c, total, payoffs, group=True) for c in CLASSES],
        "sources": [by_source[s].row(s, total, payoffs, group=True) for s in order if s in by_source],
        "positions": [by_place[i].row(str(i + 1), total, payoffs, group=True) for i in sorted(by_place)],
        "queries": queries,
    })
    return rep


def _cell(v) -> str:
    return "-" if v is None else str(v)


def _table(head: list[str], rows: list[list]) -> list[str]:
    cells = [head] + [[_cell(c) for c in r] for r in rows]
    widths = [max(len(r[i]) for r in cells) for i in range(len(head))]
    return ["  ".join(c.ljust(w) if i == 0 else c.rjust(w) for i, (c, w) in enumerate(zip(r, widths))).rstrip()
            for r in cells]


def format_report(rep: dict, *, top: int = 20) -> str:
    payoffs = [k for k in PAYOFFS if k in rep["paid"]]
    n, s = rep["lookups"], rep["sessions"]
    lines = [f"{n} lookup{'' if n == 1 else 's'} in {s} session{'' if s == 1 else 's'} "
             f"(rows {rep.get('rows', 0)}, malformed {rep.get('malformed', 0)}, repeated {rep.get('repeated', 0)}, "
             f"bad shape {rep['bad_shape']})"]
    lines.append(f"results per query: {rep['with_results']} lookups; {rep['sent_only']} logged before the row carried "
                 f"results (sent columns only; the queries asked worked out for {rep['asked_worked_out']}, "
                 f"unknown for {rep['asked_unknown']})")
    cost = rep["cost"]
    for key, label in (("ms", "ms per lookup"), ("queries", "queries per lookup"), ("asked", "asked per lookup"),
                       ("deferred", "deferred per lookup")):
        if cost[key]:
            lines.append(f"{label}: median {cost[key]['median']}, p95 {cost[key]['p95']}, max {cost[key]['max']}")
    if cost["by_asked"]:
        lines.append("ms by queries asked (median, lookups): "
                     + ", ".join(f"{b['asked']}: {b['ms']['median']} ({b['lookups']})" for b in cost["by_asked"]))
    if n:
        parts = ", ".join(f"{k or 'none'} {v}" for k, v in cost["status"].items())
        lines.append(f"not ok: {cost['not_ok']} of {n} ({cost['not_ok_share']:.0%}); {parts}")
    for k in payoffs:
        p = rep["paid"][k]
        why = "; ".join(f"{w} {c}" for w, c in p["unlinked"].items())
        lines.append(f"{k}: {p['events']} in these sessions, {p['credited']} traced to a query, from "
                     f"{p['lookups']} lookups" + (f"; not traced: {why}" if why else ""))
    if not rep["transcripts"]:
        lines.append("transcripts not given: shown, opened and fetched are not counted; admitted is from the log alone")
    for title, key in (("class", "classes"), ("source", "sources"), ("place", "positions")):
        tail = ["measured", "returned", *(["new"] if key == "positions" else []), "distinct", "empty", "capped", *payoffs,
                "deferred"]
        rows = [[r["name"], r["queries"], r["listed"], r["sent"],
                 "-" if r["share"] is None else f"{r['share']:.0%}", *[r[c] for c in tail]] for r in rep[key]]
        if rows:
            lines += ["", *_table([title, "queries", "listed", "sent", "share", *tail], rows)]
    shown = rep["queries"][:top] if top >= 0 else rep["queries"]
    tail = ["measured", "returned", "distinct", "empty", *payoffs]
    rows = [[r["name"], r["class"], max(r["sources"], key=lambda k: (r["sources"][k], k)), r["listed"], r["sent"],
             *[r[c] for c in tail]] for r in shown]
    if rows:
        lines += ["", *_table(["query", "class", "source", "listed", "sent", *tail], rows)]
    if len(rep["queries"]) > len(shown):
        lines.append(f"{len(rep['queries']) - len(shown)} more (--top N, or --json for all)")
    return "\n".join(lines)
