"""#404 step 4: a run's findings stored as relations that say who made them, and can be undone, ended and counted."""
from __future__ import annotations

import secrets
from datetime import datetime, timezone
from typing import Optional

from . import ruminate, ruminate_judge
from .backends import Capability, EntityType, RelationRow

STALE = "stale"
STATES = ("standing", "stale", "removed")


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
    return {frozenset(_ends(o)) for o in storage.list_relation_origins() if not o.ended_reason}


def write(storage, doc: dict, run_id: str) -> dict:
    """Store each finding as a relation with its origin, in one step each."""
    _need(storage)
    written = refused = 0
    for f in doc["findings"]:
        a, b = _ref(f["source"]), _ref(f["target"])
        row = RelationRow(id=0, source_type=EntityType(a[0]), source_id=a[1], target_type=EntityType(b[0]),
                          target_id=b[1], relation=f["relation"], note=f["reason"])
        made = storage.insert_relation_with_origin(row, f"ruminator:{f['judge']}", run_id,
                                                   f["source_rev"], f["target_rev"])
        written += bool(made)
        refused += not made
    return {"run_id": run_id, "written": written, "refused": refused}


def undo(storage, run_id: str) -> int:
    _need(storage)
    return storage.delete_relations_by_run(run_id)


def _states(storage, reads) -> list:
    """Each link the ruminator made and did not end, with where it stands now."""
    revs = {(e.kind, e.id): ruminate_judge.revision(e) for e in ruminate.corpus(reads)}
    present = {(str(getattr(x.source_type, "value", x.source_type)), x.source_id,
                str(getattr(x.target_type, "value", x.target_type)), x.target_id, x.relation)
               for x in storage.iter_relations()}
    out = []
    for o in storage.list_relation_origins():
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
    total, by_origin, by_run, ended = blank(), {}, {}, {}
    for o in storage.list_relation_origins():
        if o.ended_reason:
            ended[o.ended_reason] = ended.get(o.ended_reason, 0) + 1
    for o, state in _states(storage, reads):
        for bucket in (total, by_origin.setdefault(o.origin, blank()), by_run.setdefault(o.run_id, blank())):
            bucket["links"] += 1
            bucket[state] += 1
    return {**total, "ended": ended, "by_origin": by_origin, "by_run": by_run}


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
    lines += ["By run"] + [line(k, v) for k, v in sorted(doc["by_run"].items())]
    return "\n".join(lines)
