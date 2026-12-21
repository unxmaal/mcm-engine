"""#404 step 4: a run's findings stored as relations that say who made them, and can be undone, ended and counted."""
from __future__ import annotations

import re
import secrets
from datetime import datetime, timezone
from typing import Optional

from . import ruminate, ruminate_judge
from .backends import Capability, EntityType, RelationRow, VerdictRow

STALE = "stale"
REMOVED = "removed"
STATES = ("standing", "stale", "removed")
NOT_RECORDED = "(not recorded)"


class LinkError(RuntimeError):
    """The store cannot hold a link's origin."""


def _need(storage) -> None:
    if Capability.RELATION_ORIGIN not in getattr(storage, "capabilities", ()):
        raise LinkError("this store cannot record who made a relation, so no inferred link is written to it")
    try:
        storage.list_relation_origins(run_id="")
    except Exception as e:
        raise LinkError(f"the store could not say who made its relations ({type(e).__name__}: {e}); if it is older "
                        "than schema 27, start this version's server on it once so it migrates") from None


def new_run_id(now: Optional[datetime] = None) -> str:
    return f"rum-{(now or datetime.now(timezone.utc)):%Y%m%dT%H%M%SZ}-{secrets.token_hex(4)}"


def _ref(name: str) -> tuple:
    kind, _, num = name.partition("#")
    return kind, int(num)


def _ends(o) -> tuple:
    return (str(o.source_type), o.source_id), (str(o.target_type), o.target_id)


def settled(storage) -> set:
    """Pairs the ruminator linked and did not end itself: standing, or removed by someone. Not to be judged again."""
    _need(storage)
    return {frozenset(_ends(o)) for o in storage.list_relation_origins() if o.ended_reason in (None, "", REMOVED)}


def _remembers(storage) -> bool:
    return Capability.RUMINATE_VERDICTS in getattr(storage, "capabilities", ())


def memory_of(judge: str) -> str:
    """The name answers are kept under: the judge and the wording it was asked."""
    return f"{judge}#{ruminate_judge.question_rev()}"


def remembered(storage, judge: str) -> dict:
    """What this judge answered to this wording before: (note, problem) to (verdict, note rev, problem rev)."""
    if not _remembers(storage):
        return {}
    return {((v.source_type, v.source_id), (v.target_type, v.target_id)): (v.verdict, v.source_rev, v.target_rev)
            for v in storage.list_verdicts(judge=memory_of(judge))}


def write(storage, doc: dict, run_id: str) -> dict:
    """Store each finding as a relation with its origin, in one step each, then what the judge answered."""
    _need(storage)
    written = refused = 0
    for f in doc["findings"]:
        a, b = _ref(f["source"]), _ref(f["target"])
        row = RelationRow(id=0, source_type=EntityType(a[0]), source_id=a[1], target_type=EntityType(b[0]),
                          target_id=b[1], relation=f["relation"], note=f["reason"])
        made = storage.insert_relation_with_origin(row, f"ruminator:{f['judge']}", run_id,
                                                   f["source_rev"], f["target_rev"], answered_by=f.get("answered_by") or None)
        written += bool(made)
        refused += not made
    rows = []
    for v in doc.get("verdicts", ()) if _remembers(storage) else ():
        a, b = _ref(v["source"]), _ref(v["target"])
        rows.append(VerdictRow(source_type=a[0], source_id=a[1], target_type=b[0], target_id=b[1], judge=memory_of(doc["judge"]),
                               verdict=v["verdict"], source_rev=v["source_rev"], target_rev=v["target_rev"],
                               run_id=run_id, answered_by=v.get("answered_by") or None))
    return {"run_id": run_id, "written": written, "refused": refused,
            "recorded": storage.record_verdicts(rows) if rows else 0}


def undo(storage, run_id: str) -> int:
    _need(storage)
    return storage.delete_relations_by_run(run_id)


def _states(storage, reads) -> list:
    """Each link the ruminator made and did not end itself, with where it stands now."""
    revs = {(e.kind, e.id): ruminate_judge.revision(e) for e in ruminate.corpus(reads)}
    present = {(str(getattr(x.source_type, "value", x.source_type)), x.source_id,
                str(getattr(x.target_type, "value", x.target_type)), x.target_id, x.relation)
               for x in storage.iter_relations()}
    out = []
    for o in storage.list_relation_origins():
        if o.ended_reason == REMOVED:
            out.append((o, "removed"))
            continue
        if o.ended_reason:
            continue
        a, b = _ends(o)
        here = (*a, *b, o.relation) in present
        if not here and a in revs and b in revs:
            state = "removed"
        elif not here or revs.get(a) != o.source_rev or revs.get(b) != o.target_rev:
            state = "stale"
        else:
            state = "standing"
        out.append((o, state))
    return out


def audit(storage, reads) -> dict:
    """How the ruminator's links have fared: standing, stale (an end changed or left), or removed by someone."""
    _need(storage)

    def blank() -> dict:
        return {"links": 0, **{s: 0 for s in STATES}}
    total, by_origin, by_run, by_model, ended = blank(), {}, {}, {}, {}
    for o in storage.list_relation_origins():
        if o.ended_reason and o.ended_reason != REMOVED:
            ended[o.ended_reason] = ended.get(o.ended_reason, 0) + 1
    for o, state in _states(storage, reads):
        for bucket in (total, by_origin.setdefault(o.origin, blank()), by_run.setdefault(o.run_id, blank()),
                       by_model.setdefault(o.answered_by or NOT_RECORDED, blank())):
            bucket["links"] += 1
            bucket[state] += 1
    return {**total, "ended": ended, "by_origin": by_origin, "by_run": by_run, "by_model": by_model}


def settle(storage, reads) -> int:
    """End every stale link: the relation goes, its origin stays and says why."""
    _need(storage)
    stale = [o.id for o, state in _states(storage, reads) if state == STALE]
    return storage.end_relation_origins(stale, STALE) if stale else 0


def format_audit(doc: dict) -> str:
    def line(name: str, b: dict) -> str:
        return (f"  {name}: {b['links']} links; standing: {b['standing']}; stale: {b['stale']}; "
                f"removed by someone: {b['removed']}")
    lines = ["Links the ruminator made", line("all", doc)]
    if doc["ended"]:
        lines.append("  ended by the ruminator: " + ", ".join(f"{k} {v}" for k, v in sorted(doc["ended"].items())))
    lines += ["By who made them"] + [line(k, v) for k, v in sorted(doc["by_origin"].items())]
    lines += ["By the model that answered"] + [line(k, v) for k, v in sorted(doc.get("by_model", {}).items())]
    lines += ["By run"] + [line(k, v) for k, v in sorted(doc["by_run"].items())]
    return "\n".join(lines)


class _Still:
    """A counter store that reads and never writes."""

    def __init__(self, inner):
        self._inner = inner

    def increment(self, *args, **kwargs) -> None:
        return None

    def __getattr__(self, name):
        return getattr(self._inner, name)


def _query(e, df: dict) -> str:
    """The two rarest plain words of an entry, as a search for it would be typed."""
    words = sorted({t for k, t in ruminate.signals(ruminate.text_of(e)) if k == "word" and t.isalpha()},
                   key=lambda t: (df.get(t, 0), t))
    return " ".join(words[:2])


def recall(ctx, pairs: Optional[list] = None, *, limit: int = 10, most: Optional[int] = None) -> dict:
    """For each problem and the note said to fix it: does a search on the problem's own rarest words show the
    note, with inferred links followed and without. Pairs default to the inferred fixes links still in place;
    most stops after that many."""
    from .tools import search as search_mod

    reads = ruminate.reads_of(ctx.storage)
    entries = {(e.kind, e.id): e for e in ruminate.corpus(reads)}
    if pairs is None:
        pairs = [{"source": f"{a[0]}#{a[1]}", "target": f"{b[0]}#{b[1]}", "label": o.relation}
                 for o, state in _states(ctx.storage, reads) if state != "removed" for a, b in [_ends(o)]]
    df: dict = {}
    for e in entries.values():
        for k, t in ruminate.signals(ruminate.text_of(e)):
            if k == "word":
                df[t] = df.get(t, 0) + 1
    counters = _Still(ctx.counters)

    def shows(query: str, ref: tuple, cap: int) -> bool:
        out = search_mod._search_all_scopes(ctx.search, ctx.storage, counters, query, limit, [],
                                            min_rank=0.0, project="", linked_cap=cap)
        return re.search(rf"\[{ref[0].upper()}(/\w+)? #{ref[1]}\]", out) is not None
    n = found = before = after = 0
    for row in pairs:
        if row.get("label") != "fixes":
            continue
        note, problem = _ref(row["source"]), _ref(row["target"])
        query = _query(entries[problem], df) if problem in entries and note in entries else ""
        if not query:
            continue
        if most is not None and n >= most:
            break
        n += 1
        found += shows(query, problem, 0)
        before += shows(query, note, 0)
        after += shows(query, note, max(1, search_mod._linked_cap()))
    return {"pairs": n, "problem_found": found, "shown_without_links": before, "shown_with_links": after,
            "share_without_links": round(before / n, 4) if n else None,
            "share_with_links": round(after / n, 4) if n else None}


def format_recall(doc: dict) -> str:
    n = doc["pairs"]
    return "\n".join([
        f"Searching each of {n} problems by its own two rarest words",
        f"  the problem itself is among the hits: {doc['problem_found']} of {n}",
        f"  the note that fixes it is shown, links not followed: {doc['shown_without_links']} of {n}",
        f"  the note that fixes it is shown, links followed: {doc['shown_with_links']} of {n}"])
