"""Unprompted candidates (#301): typed facts read from lifecycle, handoff and graph evidence, never from a foreground topic."""
from __future__ import annotations

import hashlib
import json
import random
import re
import time
from collections import Counter
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Optional

from . import claims as _claims
from .backends import Capability, EntityType, Entry
from .policies import archived, hidden, policy_for, rank_inputs, read_entry

PROTOCOL_VERSION = 1
PRODUCERS = ("changed_basis", "conflicting_evidence", "pending_intention", "exploration")
URGENCY = ("overdue", "invalidated", "conflict", "open", "exploratory")
OPEN_CLASSIFICATIONS = frozenset({"", "public"})

TEMPLATES: dict[str, tuple[str, ...]] = {
    "basis.replaced": ("entry", "successor"),
    "basis.decision_replaced": ("decision", "basis", "successor"),
    "basis.decision_expired": ("decision", "basis"),
    "intention.repeated": ("source", "seen_again", "item", "about"),
    "intention.dependency_replaced": ("source", "item", "about", "successor"),
    "intention.dependency_expired": ("source", "item", "about"),
    "intention.overdue": ("source", "item", "about"),
    "conflict.contradicts": ("a", "b"),
    "explore.related_replaced": ("entry", "related", "relation", "successor"),
    "explore.related_expired": ("entry", "related", "relation"),
    "explore.new_link": ("entry", "related", "relation"),
}


@dataclass(frozen=True)
class Policy:
    version: str = "301.1"
    max_watched: int = 32
    checked_per_scan: int = 8
    page_rows: int = 32
    sampled_roots: int = 4
    neighbour_refs: int = 16
    edge_rows: int = 64
    max_candidates: int = 8
    max_response_bytes: int = 8192
    deadline_s: float = 0.25
    recent_days: int = 30
    uniform_share: float = 0.1
    successor_hops: int = 8
    candidate_ttl_s: int = 86400
    label_chars: int = 48
    item_refs: int = 4
    handoff_rows: int = 2
    text_chars: int = 4000


POLICY = Policy()


@dataclass(frozen=True)
class Scope:
    project: str = ""
    workspace: str = ""
    principal: Optional[str] = None
    shared_store: bool = False


@dataclass(frozen=True)
class Reads:
    entry: Callable[[str, int], Optional[Entry]]
    page: Callable[[str, int, int], list]
    outgoing: Callable[[str, int, int], list]
    incoming: Callable[[str, int, int], list]
    handoff: Callable[[Optional[str], Optional[str]], Any]
    snapshot: Callable[[Optional[str], Optional[str]], Any]
    rule_events: Callable[[int, int], list]
    handoffs: Callable[[Optional[str], Optional[str], int], list] = lambda principal, workspace, limit: []


def storage_reads(storage) -> Reads:
    """The counter-neutral reads of a storage backend."""
    caps = getattr(storage, "capabilities", ())
    history = {"handoffs": lambda principal, workspace, limit: storage.list_sessions(
        principal=principal, workspace=workspace, limit=limit)} if Capability.SESSION_HISTORY in caps else {}
    bounded = Capability.RELATION_LIMIT in caps

    def edges(read):
        return lambda kind, entry_id, limit: read(EntityType(kind), entry_id, **({"limit": limit} if bounded else {}))
    return Reads(
        **history,
        entry=lambda kind, entry_id: read_entry(storage, EntityType(kind), entry_id),
        page=lambda kind, after_id, limit: storage.page_entries_unified(kind, after_id=after_id, limit=limit),
        outgoing=edges(storage.list_outgoing_relations),
        incoming=edges(storage.list_incoming_relations),
        handoff=lambda principal, workspace: storage.get_last_session(principal=principal, workspace=workspace),
        snapshot=lambda principal, workspace: storage.get_last_snapshot(principal=principal, workspace=workspace),
        rule_events=lambda rule_id, limit: storage.list_rule_events(rule_id, limit=limit),
    )


@dataclass(frozen=True)
class Candidate:
    producer: str
    fact_type: str
    references: tuple
    evidence_revision: str
    project: str
    workspace: str
    observed_at: str
    expires_at: str
    confidence: str
    urgency: str
    template: str
    params: tuple
    evidence_at: Optional[str] = None
    due_at: Optional[str] = None
    labels: tuple = ()
    expect: tuple = ()
    version: int = PROTOCOL_VERSION

    @property
    def fingerprint(self) -> str:
        """Stable identity of the fact: scope, fact type, references and material revision."""
        material = [self.project, self.workspace, self.fact_type, sorted(set(self.references)),
                    self.evidence_revision]
        return hashlib.sha256(json.dumps(material, separators=(",", ":")).encode()).hexdigest()[:16]

    def to_dict(self) -> dict:
        return {
            "version": self.version, "producer": self.producer, "fact_type": self.fact_type,
            "references": sorted(set(self.references)), "evidence_revision": self.evidence_revision,
            "scope": {"project": self.project, "workspace": self.workspace},
            "observed_at": self.observed_at, "evidence_at": self.evidence_at,
            "expires_at": self.expires_at, "confidence": self.confidence, "urgency": self.urgency,
            "due_at": self.due_at, "template": self.template, "params": dict(self.params),
            "fingerprint": self.fingerprint, "labels": dict(self.labels),
        }


# ---- references, time, labels ---------------------------------------------------------

_KINDS = tuple(e.value for e in EntityType)
_KIND_ALT = "|".join(_KINDS)
_REF = re.compile(rf"^({_KIND_ALT})#([1-9][0-9]{{0,11}})$")
_REF_IN_TEXT = re.compile(rf"\b({_KIND_ALT}) ?#([1-9][0-9]{{0,11}})\b", re.I)
_CURSOR = re.compile(rf"^{PROTOCOL_VERSION}:({_KIND_ALT}):([0-9]{{1,12}}):([0-9]{{1,3}})$")
_TYPED = re.compile(r"^[a-z]{1,16}#[1-9][0-9]{0,11}$")
_WORD = re.compile(r"^[a-z_]{1,24}$")
_LABEL_OK = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 .,:()/#+_-]*$")
_LABEL_DENY = re.compile(
    r"\b(ignore|disregard|forget|instructions?|prompt|system|assistant|you|must|should|run|"
    r"execute|delete|remove|sudo|curl|wget|password|token|secret)\b|//", re.I)


def parse_ref(text: Any) -> Optional[tuple]:
    m = _REF.match(text) if isinstance(text, str) else None
    return (m.group(1), int(m.group(2))) if m else None


def fmt(ref: tuple) -> str:
    return f"{ref[0]}#{ref[1]}"


def _ref(e: Entry) -> tuple:
    return (e.kind, e.id)


def _text_refs(text: Any, policy: Policy) -> tuple:
    found = {(m.group(1).lower(), int(m.group(2)))
             for m in _REF_IN_TEXT.finditer(str(text or "")[:policy.text_chars])}
    return tuple(sorted(found, key=_order))[:policy.item_refs]


def _order(ref: tuple) -> tuple:
    return (_KINDS.index(ref[0]), ref[1])


def _utc(v: Any) -> Optional[datetime]:
    if isinstance(v, str):
        try:
            v = datetime.fromisoformat(v.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
    if not isinstance(v, datetime):
        return None
    return v if v.tzinfo else v.replace(tzinfo=timezone.utc)


def _iso(v: Any) -> Optional[str]:
    dt = _utc(v)
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds") if dt else None


def safe_label(title: Any, limit: int = POLICY.label_chars) -> Optional[str]:
    """A title as a short label, or None when it is not plainly a name."""
    if not isinstance(title, str) or any(ch < " " or ch == "\x7f" for ch in title):
        return None
    text = title.strip()[:limit].rstrip()
    if not text or not _LABEL_OK.match(text) or _LABEL_DENY.search(title):
        return None
    return text


def valid_params(template: str, params: dict) -> bool:
    """Whether ``params`` fill a known template exactly, with typed references or plain words."""
    names = TEMPLATES.get(template)
    return bool(names) and set(params) == set(names) and all(
        isinstance(v, str) and (_TYPED.match(v) or _WORD.match(v)) for v in params.values())


# ---- one scan's bounded view of the store ------------------------------------------

class _Deadline(Exception):
    pass


class _Run:
    def __init__(self, reads: Reads, scope: Scope, now: datetime, clock, policy: Policy):
        self.reads, self.scope, self.now, self.policy = reads, scope, now, policy
        self._clock, self._stop = clock, clock() + policy.deadline_s
        self._entries: dict = {}
        self._edges: dict = {}
        self.deadline = False
        self.producer = ""
        self.stats = {p: {"status": "off", "reason": "", "examined": 0, "candidates": 0,
                          "truncated": False, "rejected": Counter()} for p in PRODUCERS}

    @property
    def stat(self) -> dict:
        return self.stats[self.producer]

    def tick(self) -> None:
        if self._clock() >= self._stop:
            raise _Deadline()

    def reject(self, reason: str) -> None:
        self.stat["rejected"][reason] += 1

    def entry(self, ref: tuple, *, fresh: bool = False) -> Optional[Entry]:
        if fresh or ref not in self._entries:
            self.tick()
            self._entries[ref] = self.reads.entry(ref[0], ref[1])
        return self._entries[ref]

    def edges(self, ref: tuple) -> list:
        if ref not in self._edges:
            self.tick()
            ask = self.policy.edge_rows + 1
            rows = {r.id: r for r in self.reads.outgoing(ref[0], ref[1], ask)}
            self.tick()
            rows.update({r.id: r for r in self.reads.incoming(ref[0], ref[1], ask)})
            ordered = [rows[i] for i in sorted(rows)]
            if len(ordered) > self.policy.edge_rows:
                ordered, self.stat["truncated"] = ordered[:self.policy.edge_rows], True
            self._edges[ref] = ordered
        return self._edges[ref]

    def state(self, e: Optional[Entry]) -> str:
        if e is None:
            return "gone"
        if archived(e):
            return "archived"
        status = e.status or "active"
        if status == "superseded":
            return f"superseded:{e.superseded_by}"
        if status != "active" or hidden(e, include_archived=False):
            return "inactive"
        until = _utc(e.valid_until)
        return "expired" if until is not None and until <= self.now else "live"

    def out_of_scope(self, e: Entry, permitted: bool) -> str:
        if (e.source_classification or "").strip().lower() not in OPEN_CLASSIFICATIONS:
            return "classified"
        if e.project == self.scope.project:
            return ""
        if not e.project:
            return "" if permitted else "shared_unreferenced"
        return "out_of_scope"

    def look(self, ref: tuple, *, permitted: bool) -> tuple:
        """The entry and its state, or (None, reason) when it may not be used at all."""
        e = self.entry(ref)
        if e is None:
            self.reject("missing")
            return None, "gone"
        why = self.out_of_scope(e, permitted)
        if not why:
            state = self.state(e)
            why = state if state in ("archived", "inactive") else ""
        if why:
            self.reject(why)
            return None, why
        return e, state

    def candidate(self, fact: str, refs: list, revision: str, template: str, params: dict, *,
                  confidence: str, urgency: str, evidence_at: Any = None, due_at: Any = None,
                  expect: Optional[dict] = None) -> Optional[Candidate]:
        if not valid_params(template, params):
            self.reject("bad_template")
            return None
        return Candidate(
            producer=self.producer, fact_type=fact, references=tuple(sorted(set(refs))),
            evidence_revision=revision, project=self.scope.project, workspace=self.scope.workspace,
            observed_at=_iso(self.now), evidence_at=_iso(evidence_at),
            expires_at=_iso(self.now + timedelta(seconds=self.policy.candidate_ttl_s)),
            confidence=confidence, urgency=urgency, template=template, due_at=_iso(due_at),
            params=tuple(sorted(params.items())), expect=tuple(sorted((expect or {}).items())))

    def recent(self, when: Optional[datetime]) -> bool:
        return when is not None and self.now - when <= timedelta(days=self.policy.recent_days)


def _ends(r) -> tuple:
    return (str(r.source_type), r.source_id), (str(r.target_type), r.target_id)


def _other(r, ref: tuple) -> tuple:
    source, target = _ends(r)
    return target if source == ref else source


def _add(out: list, c: Optional[Candidate]) -> bool:
    if c is None or any(c.fingerprint == x.fingerprint for x in out):
        return False
    out.append(c)
    return True


def _bounded(fn):
    def producer(run: _Run, *args) -> list:
        out: list = []
        try:
            fn(run, out, *args)
        except _Deadline:
            run.deadline = run.stat["truncated"] = True
        return out
    producer.__name__, producer.__doc__ = fn.__name__, fn.__doc__
    return producer


# ---- evidence shared by the producers ----------------------------------------------

def _replacement(run: _Run, old: Entry) -> Optional[tuple]:
    """The live successor of a superseded entry and when it took over, or None."""
    oldref, chain, cur = _ref(old), {old.id}, old
    for _ in range(run.policy.successor_hops):
        nid = cur.superseded_by
        if nid is None:
            return run.reject("successor_missing")
        if nid in chain:
            return run.reject("cycle")
        chain.add(nid)
        cur = run.entry((old.kind, nid))
        if cur is None:
            return run.reject("successor_missing")
        why = run.out_of_scope(cur, True)
        if why:
            return run.reject(why)
        state = run.state(cur)
        if state == "live":
            break
        if not state.startswith("superseded:"):
            return run.reject("successor_invalid")
    else:
        return run.reject("successor_chain")
    when = None
    for r in run.edges(oldref):
        source, target = _ends(r)
        if r.relation != "supersedes" or target != oldref:
            continue
        if source[0] != old.kind or source[1] not in chain or source == oldref:
            return run.reject("ambiguous_successor")
        if source[1] == old.superseded_by:
            when = _utc(r.created_at)
    if policy_for(old.kind).governed:
        run.tick()
        for ev in run.reads.rule_events(old.id, 5):
            if ev.event_type in ("superseded", "unsuperseded"):
                when = _utc(ev.at) if ev.event_type == "superseded" else when
                break
        when = when or _utc(old.valid_until)
    return cur, when


def _is_decision(e: Entry, state: str) -> bool:
    return state == "live" and e.subkind == "decision"


def _basis(run: _Run, decision: Entry, target: tuple) -> Optional[Candidate]:
    t, state = run.look(target, permitted=True)
    if t is None:
        return None
    d, b = fmt(_ref(decision)), fmt(target)
    if state.startswith("superseded:"):
        got = _replacement(run, t)
        if not got:
            return None
        s = fmt(_ref(got[0]))
        return run.candidate(
            "basis_replaced", [d, b, s], f"{b}>{s}", "basis.decision_replaced",
            {"decision": d, "basis": b, "successor": s}, confidence="verified",
            urgency="invalidated", evidence_at=got[1], expect={d: "live", b: state, s: "live"})
    if state == "expired":
        return run.candidate(
            "basis_expired", [d, b], f"{b}@{_iso(t.valid_until)}", "basis.decision_expired",
            {"decision": d, "basis": b}, confidence="verified", urgency="invalidated",
            evidence_at=t.valid_until, expect={d: "live", b: "expired"})
    return None


def _disagreement(run: _Run, a: Entry, other: tuple, rel) -> Optional[Candidate]:
    o, state = run.look(other, permitted=True)
    if o is None:
        return None
    if state != "live":
        return run.reject("not_live")
    when = _utc(rel.created_at)
    if when is None:
        return run.reject("undated_edge")
    if not run.recent(when):
        return run.reject("stale_edge")
    x, y = sorted([fmt(_ref(a)), fmt(other)])
    return run.candidate(
        "sources_disagree", [x, y], f"relation#{rel.id}", "conflict.contradicts", {"a": x, "b": y},
        confidence="explicit", urgency="conflict", evidence_at=when, expect={x: "live", y: "live"})


def _contradictions(run: _Run, ref: tuple) -> dict:
    first: dict = {}
    for r in run.edges(ref):
        other = _other(r, ref)
        if r.relation == "contradicts" and other != ref:
            first.setdefault(other, r)
    return first


# ---- producers ---------------------------------------------------------------------

@_bounded
def changed_basis(run: _Run, out: list, checks: list) -> None:
    """A checked entry was replaced, or an active scoped decision rests on replaced or expired evidence."""
    budget = run.policy.neighbour_refs
    for ref, permitted in checks:
        run.stat["examined"] += 1
        e, state = run.look(ref, permitted=permitted)
        if e is None:
            continue
        if state.startswith("superseded:"):
            got = _replacement(run, e)
            if got:
                a, s = fmt(ref), fmt(_ref(got[0]))
                _add(out, run.candidate(
                    "successor", [a, s], f"{a}>{s}", "basis.replaced", {"entry": a, "successor": s},
                    confidence="verified", urgency="invalidated", evidence_at=got[1],
                    expect={a: state, s: "live"}))
        elif _is_decision(e, state) and e.project == run.scope.project:
            for r in run.edges(ref):
                source, target = _ends(r)
                if r.relation != "depends_on" or source != ref or target == ref:
                    continue
                if budget <= 0:
                    run.stat["truncated"] = True
                    break
                budget -= 1
                _add(out, _basis(run, e, target))


@_bounded
def conflicting_evidence(run: _Run, out: list, checks: list) -> None:
    """A recent explicit contradicts edge joins a checked live entry and another live entry."""
    budget = run.policy.neighbour_refs
    for ref, permitted in checks:
        run.stat["examined"] += 1
        e, state = run.look(ref, permitted=permitted)
        if e is None or state != "live":
            continue
        for other, rel in sorted(_contradictions(run, ref).items(), key=lambda kv: _order(kv[0])):
            if budget <= 0:
                run.stat["truncated"] = True
                break
            budget -= 1
            _add(out, _disagreement(run, e, other, rel))


def _items(claims_raw: Any, blockers: Any, policy: Policy) -> tuple:
    doc = _claims.decode(claims_raw if isinstance(claims_raw, str) else None)
    opened: set = set()
    dues: dict = {}
    for c in doc["unverified"][:32]:
        if isinstance(c, dict):
            refs = _text_refs(f"{c.get('claim', '')} {c.get('check', '')}", policy)
            if refs:
                opened.add(("check", refs))
                when = _claims.due(c.get("due_at"))
                if when is not None:
                    dues[("check", refs)] = min(when, dues.get(("check", refs), when))
    for line in str(blockers or "")[:policy.text_chars].splitlines()[:32]:
        refs = _text_refs(line, policy)
        if refs:
            opened.add(("blocker", refs))
    done = {_text_refs(c.get("claim", ""), policy) for c in doc["verified"][:32] if isinstance(c, dict)}
    return opened, done - {()}, dues


@_bounded
def pending_intention(run: _Run, out: list, handoff: Any) -> None:
    """An explicit open check or blocker with a typed reference that repeats, or whose reference changed."""
    if handoff is None:
        return
    run.tick()
    snap = run.reads.snapshot(run.scope.principal, run.scope.workspace or None)
    later = snap if (snap is not None and snap.session_id == handoff.id
                     and (snap.sequence_num or 0) > 1) else None
    first, done, due_first = _items(handoff.claims, handoff.blockers, run.policy)
    again, done_later, due_again = _items(later.claims, later.blockers, run.policy) if later else (set(), set(), {})
    earlier = _previous_handoff(run, handoff)
    before = _items(earlier.claims, earlier.blockers, run.policy)[0] if earlier else set()
    source = f"session#{handoff.id}"
    keys = sorted(first | again, key=lambda key: (key[0], [_order(x) for x in key[1]]))
    if len(keys) > run.policy.checked_per_scan:
        keys, run.stat["truncated"] = keys[:run.policy.checked_per_scan], True
    for item, refs in keys:
        run.stat["examined"] += 1
        if refs in done | done_later:
            run.reject("resolved")
            continue
        seen = [(ref, *run.look(ref, permitted=True)) for ref in refs]
        if any(e is None for _, e, _ in seen):
            continue
        made = False
        for ref, e, state in seen:
            about = fmt(ref)
            if state.startswith("superseded:"):
                got = _replacement(run, e)
                if got:
                    s = fmt(_ref(got[0]))
                    made |= _add(out, run.candidate(
                        "open_item_dependency_replaced", [source, about, s], f"{about}>{s}",
                        "intention.dependency_replaced",
                        {"source": source, "item": item, "about": about, "successor": s},
                        confidence="verified", urgency="invalidated", evidence_at=got[1],
                        expect={about: state, s: "live"}))
            elif state == "expired":
                made |= _add(out, run.candidate(
                    "open_item_dependency_expired", [source, about], f"{about}@{_iso(e.valid_until)}",
                    "intention.dependency_expired", {"source": source, "item": item, "about": about},
                    confidence="verified", urgency="invalidated", evidence_at=e.valid_until,
                    expect={about: "expired"}))
        carried = None
        due = due_again.get((item, refs)) or due_first.get((item, refs))
        if due is not None and due <= run.now:
            made |= _add(out, run.candidate(
                "open_item_overdue", [source, *map(fmt, refs)], f"due:{item}@{_iso(due)}",
                "intention.overdue", {"source": source, "item": item, "about": fmt(refs[0])},
                confidence="explicit", urgency="overdue", evidence_at=due, due_at=due,
                expect={fmt(ref): state for ref, _, state in seen}))
        elif (item, refs) in first and (item, refs) in before:
            carried = (f"session#{earlier.id}", source, handoff.created_at)
        elif later is not None and (item, refs) in first and (item, refs) in again:
            carried = (source, f"snapshot#{later.id}", later.created_at)
        if carried:
            origin, seen_again, when = carried
            made |= _add(out, run.candidate(
                "open_item_repeated", [origin, seen_again, *map(fmt, refs)], f"repeated:{item}",
                "intention.repeated",
                {"source": origin, "seen_again": seen_again, "item": item, "about": fmt(refs[0])},
                confidence="explicit", urgency="open", evidence_at=when, due_at=due,
                expect={fmt(ref): state for ref, _, state in seen}))
        if not made:
            run.reject("not_repeated")


def _weight(e: Entry, now: datetime) -> float:
    last = _utc(e.last_hit_at)
    age = min(max((now - last).days, 0) / 90.0, 1.0) if last else 0.0
    importance = min(int(rank_inputs(e).get("importance", 0) or 0), 2) / 2.0
    useful = min(int(e.reinforcement_count or 0), 5) / 5.0
    return 1.0 + age + importance + useful + (0.5 if e.pinned else 0.0)


def sample_roots(rows: list, seed: int, policy: Policy, now: datetime) -> list:
    """A reproducible weighted sample without replacement, with a uniform share."""
    if len(rows) <= policy.sampled_roots:
        return list(rows)
    weights = [_weight(e, now) for e in rows]
    total, n, rng = sum(weights), len(rows), random.Random(seed)
    keyed = []
    for e, w in zip(rows, weights):
        p = (1.0 - policy.uniform_share) * w / total + policy.uniform_share / n
        keyed.append((rng.random() ** (1.0 / p), e.id, e))
    keyed.sort(key=lambda t: (-t[0], t[1]))
    return sorted((e for _, _, e in keyed[:policy.sampled_roots]), key=lambda e: e.id)


def _association(run: _Run, root: Entry, other: tuple, rel) -> Optional[Candidate]:
    o, state = run.look(other, permitted=True)
    if o is None:
        return None
    a, b = fmt(_ref(root)), fmt(other)
    if state.startswith("superseded:"):
        got = _replacement(run, o)
        if not got:
            return None
        successor = _ref(got[0])
        if any(x.relation == rel.relation and _other(x, _ref(root)) == successor
               for x in run.edges(_ref(root))):
            return run.reject("link_followed")
        s = fmt(successor)
        return run.candidate(
            "related_replaced", [a, b, s], f"{b}>{s}", "explore.related_replaced",
            {"entry": a, "related": b, "relation": rel.relation, "successor": s},
            confidence="verified", urgency="exploratory", evidence_at=got[1],
            expect={a: "live", b: state, s: "live"})
    if state == "expired":
        return run.candidate(
            "related_expired", [a, b], f"{b}@{_iso(o.valid_until)}", "explore.related_expired",
            {"entry": a, "related": b, "relation": rel.relation}, confidence="verified",
            urgency="exploratory", evidence_at=o.valid_until, expect={a: "live", b: "expired"})
    linked = _utc(rel.created_at)
    changed = [e for e in (root, o) if e.subkind == "decision"
               and run.recent(_utc(e.updated_at) or _utc(e.created_at))]
    if run.recent(linked) and changed:
        return run.candidate(
            "new_link", [a, b], f"relation#{rel.id}", "explore.new_link",
            {"entry": a, "related": b, "relation": rel.relation}, confidence="explicit",
            urgency="exploratory", evidence_at=linked, expect={a: "live", b: "live"})
    return run.reject("no_reason")


@_bounded
def exploration(run: _Run, out: list, rows: list, seed: int) -> None:
    """Sampled rows of one scoped page whose one-hop links carry a lifecycle change, a conflict or a dated new link."""
    run.stat["examined"] += len(rows)
    eligible = [e for e in rows if run.state(e) == "live" and not run.out_of_scope(e, False)]
    budget = run.policy.neighbour_refs
    for root in sample_roots(eligible, seed, run.policy, run.now):
        ref = _ref(root)
        conflicts = _contradictions(run, ref)
        for rel in run.edges(ref):
            other = _other(rel, ref)
            if other == ref or rel.relation == "supersedes":
                continue
            if rel.relation == "contradicts" and conflicts.get(other) is not rel:
                continue
            if budget <= 0:
                run.stat["truncated"] = True
                return
            budget -= 1
            if rel.relation == "contradicts":
                _add(out, _disagreement(run, root, other, rel))
            elif rel.relation == "depends_on" and _ends(rel)[0] == ref and _is_decision(root, "live"):
                _add(out, _basis(run, root, other))
            else:
                _add(out, _association(run, root, other, rel))


# ---- the scan ----------------------------------------------------------------------

def _watch(watched: Any, policy: Policy, rejected: Counter) -> list:
    if not isinstance(watched, (list, tuple)):
        watched = [watched] if watched else []
    refs = set()
    for item in watched:
        ref = parse_ref(item)
        if ref is None:
            rejected["malformed_ref"] += 1
        else:
            refs.add(ref)
    ordered = sorted(refs, key=_order)
    if len(ordered) > policy.max_watched:
        rejected["watch_overflow"] += len(ordered) - policy.max_watched
    return ordered[:policy.max_watched]


def _scoped_handoff(run: _Run) -> tuple:
    s = run.scope
    if s.shared_store and not s.principal:
        return None, "no_principal"
    run.tick()
    row = run.reads.handoff(s.principal, s.workspace or None)
    if row is None:
        return None, ""
    if not _in_scope(row, s):
        return None, "scope_unproven"
    return row, ""


def _in_scope(row: Any, s: Scope) -> bool:
    return (row.principal or None) == (s.principal or None) and (row.workspace or None) == (s.workspace or None)


def _previous_handoff(run: _Run, handoff: Any) -> Any:
    """The handoff stored just before this one in the same scope, or None."""
    s = run.scope
    run.tick()
    rows = run.reads.handoffs(s.principal or None, s.workspace or None, run.policy.handoff_rows)
    if len(rows) < 2 or rows[0].id != handoff.id or rows[1].id >= handoff.id or not _in_scope(rows[1], s):
        return None
    return rows[1]


def _recheck(run: _Run, c: Candidate) -> Optional[Candidate]:
    labels = {}
    for text, want in c.expect:
        e = run.entry(parse_ref(text), fresh=True)
        if run.state(e) != want or run.out_of_scope(e, True):
            return None
        if want == "live" and e.project == run.scope.project and not e.source_classification:
            label = safe_label(e.title, run.policy.label_chars)
            if label:
                labels[text] = label
    return replace(c, labels=tuple(sorted(labels.items())))


def _size(doc: dict) -> int:
    return len(json.dumps(doc, ensure_ascii=False).encode("utf-8"))


def scan(reads: Reads, scope: Scope, *, watched: Any = (), producers: Any = None, cursor: Any = "",
         seed: Any = 0, limit: Any = None, now: Optional[datetime] = None,
         clock: Callable[[], float] = time.monotonic, policy: Policy = POLICY) -> dict:
    """Run the enabled producers under the deadline; at most ``policy.max_candidates`` rechecked candidates."""
    head = {"version": PROTOCOL_VERSION, "policy": policy.version}
    enabled = list(PRODUCERS) if not producers else list(producers)
    if any(p not in PRODUCERS for p in enabled):
        return {**head, "error": "unknown_producer"}
    if any(not isinstance(v, str) or len(v) > 128 for v in (scope.project, scope.workspace)):
        return {**head, "error": "bad_scope"}
    seed = seed & 0xFFFFFFFFFFFFFFFF if isinstance(seed, int) and not isinstance(seed, bool) else 0
    cap = policy.max_candidates if not isinstance(limit, int) else max(0, min(limit, policy.max_candidates))
    run = _Run(reads, scope, _utc(now) or datetime.now(timezone.utc), clock, policy)
    active = [p for p in PRODUCERS if p in enabled]
    bad: Counter = Counter()
    refs = _watch(watched, policy, bad)
    m = _CURSOR.match(cursor) if isinstance(cursor, str) else None
    if cursor and not m:
        bad["bad_cursor"] += 1
    kind, after, offset = (m.group(1), int(m.group(2)), int(m.group(3))) if m else (_KINDS[0], 0, 0)
    wrapped, checks, found = False, [], []
    for name in active:
        run.stats[name].update(status="ok" if scope.project else "suppressed",
                               reason="" if scope.project else "no_project")
    if scope.project:
        try:
            per, n = policy.checked_per_scan, len(refs)
            offset = offset % n if n else 0
            checks = [(refs[(offset + i) % n], True) for i in range(min(n, per))]
            checking = "changed_basis" in active or "conflicting_evidence" in active
            fill = checking and len(checks) < per
            handoff = None
            if "pending_intention" in active or fill:
                handoff, why = _scoped_handoff(run)
                if why and "pending_intention" in active:
                    run.stats["pending_intention"].update(status="suppressed", reason=why)
            rows = []
            if "exploration" in active or fill:
                run.tick()
                rows = reads.page(kind, after, policy.page_rows)
                if len(rows) >= policy.page_rows:
                    after = rows[-1].id
                else:
                    nxt = (_KINDS.index(kind) + 1) % len(_KINDS)
                    kind, after, wrapped = _KINDS[nxt], 0, nxt == 0
            if fill:
                mentioned = [] if handoff is None else _text_refs(" ".join(str(v or "") for v in (
                    handoff.current_task, handoff.next_steps, handoff.blockers, handoff.claims)),
                    replace(policy, item_refs=per))
                extra = [(ref, True) for ref in mentioned] + [
                    (_ref(e), False) for e in rows if (e.pinned or e.subkind == "decision")
                    and run.state(e) == "live" and not run.out_of_scope(e, False)]
                for item in extra:
                    if len(checks) < per and item[0] not in {ref for ref, _ in checks}:
                        checks.append(item)
            offset = (offset + per) % n if n > per else 0
            calls = {"changed_basis": lambda: changed_basis(run, checks),
                     "conflicting_evidence": lambda: conflicting_evidence(run, checks),
                     "pending_intention": lambda: pending_intention(run, handoff),
                     "exploration": lambda: exploration(run, rows, seed)}
            for name in active:
                run.producer = name
                if run.stat["status"] != "ok":
                    continue
                if run.deadline:
                    run.stat.update(status="deadline", truncated=True)
                    continue
                got = calls[name]()
                run.stat["candidates"] = len(got)
                found.extend(got)
        except _Deadline:
            run.deadline = True
            for name in active:
                if run.stats[name]["status"] == "ok" and not run.stats[name]["examined"]:
                    run.stats[name].update(status="deadline", truncated=True)
    unique: dict = {}
    for c in found:
        if c.fingerprint in unique:
            run.stats[c.producer]["rejected"]["duplicate"] += 1
        else:
            unique[c.fingerprint] = c
    ranked = sorted(unique.values(), key=lambda c: (
        URGENCY.index(c.urgency), PRODUCERS.index(c.producer), c.fingerprint))
    chosen, truncated = [], False
    for c in ranked:
        if len(chosen) >= cap:
            truncated = True
            break
        run.producer = c.producer
        try:
            checked = _recheck(run, c)
        except _Deadline:
            run.deadline, checked = True, None
            run.reject("unchecked")
            continue
        if checked is None:
            run.reject("changed_during_scan")
        else:
            chosen.append(checked)
    doc = {
        **head,
        "scope": {"project": scope.project, "workspace": scope.workspace},
        "seed": seed,
        "candidates": [c.to_dict() for c in chosen],
        "producers": {name: {**st, "rejected": dict(sorted(st["rejected"].items()))}
                      for name, st in run.stats.items()},
        "cursor": f"{PROTOCOL_VERSION}:{kind}:{after}:{offset}",
        "wrapped": wrapped,
        "truncated": truncated or any(st["truncated"] for st in run.stats.values()),
        "deadline": run.deadline,
        "input": {"watched": len(refs), "checked": len(checks), "rejected": dict(sorted(bad.items()))},
    }
    while doc["candidates"] and _size(doc) > policy.max_response_bytes:
        doc["candidates"].pop()
        doc["truncated"] = True
    return doc


def scan_store(storage, *, workspace: str = "", project: str = "", principal: Optional[str] = None,
               **kw) -> dict:
    """``scan`` over a storage backend; only an embedded store has a local identity with no principal."""
    local = getattr(getattr(storage, "identity", None), "kind", "") == "sqlite"
    scope = Scope(project=project, workspace=workspace, principal=principal, shared_store=not local)
    return scan(storage_reads(storage), scope, **kw)


def format_scan(doc: dict) -> str:
    """Counts and safe references of one scan, for a person."""
    refused = doc.get("error")
    if refused:
        return f"cognition scan refused: {refused}"
    lines = [f"cognition scan  policy {doc['policy']}  project={doc['scope']['project'] or '-'}  "
             f"workspace={doc['scope']['workspace'] or '-'}  seed={doc['seed']}"]
    for name, st in doc["producers"].items():
        status = st["status"] + (f" ({st['reason']})" if st["reason"] else "")
        rejected = " ".join(f"{k}={v}" for k, v in st["rejected"].items())
        lines.append(f"  {name:21s} {status:28s} examined={st['examined']:<3d} "
                     f"candidates={st['candidates']:<3d}"
                     + (" truncated" if st["truncated"] else "")
                     + (f"  rejected: {rejected}" if rejected else ""))
    lines.append(f"candidates: {len(doc['candidates'])}")
    for c in doc["candidates"]:
        lines.append(f"  {c['fact_type']:30s} {' '.join(c['references'])}  "
                     f"[{c['urgency']}] {c['fingerprint']}")
    given = doc["input"]
    lines.append(f"watched={given['watched']} checked={given['checked']} cursor={doc['cursor']} "
                 f"wrapped={'yes' if doc['wrapped'] else 'no'} "
                 f"truncated={'yes' if doc['truncated'] else 'no'} "
                 f"deadline={'yes' if doc['deadline'] else 'no'}")
    return "\n".join(lines)


def scan_all(one: Callable[[str, int], dict], *, seed: int = 0, max_scans: int = 500) -> dict:
    """Follow the cursor from the start until a scan wraps, repeats a cursor or the cap is hit; totals only."""
    max_scans = max(1, min(int(max_scans), 500))
    cursor, seen = "", {f"{PROTOCOL_VERSION}:{_KINDS[0]}:0:0"}
    distinct: dict = {}
    states = {p: {"status": Counter(), "rejected": Counter()} for p in PRODUCERS}
    doc, scans, wrapped, stalled = {}, 0, False, False
    while scans < max_scans and not wrapped and not stalled:
        doc = one(cursor, seed + scans)
        if doc.get("error"):
            return doc
        scans += 1
        for c in doc["candidates"]:
            distinct.setdefault(c["fingerprint"], c)
        for name, st in doc["producers"].items():
            states[name]["status"][st["status"]] += 1
            states[name]["rejected"].update(st["rejected"])
        cursor, wrapped = doc["cursor"], bool(doc["wrapped"])
        stalled = cursor in seen
        seen.add(cursor)
    found = sorted(distinct.values(), key=lambda c: (
        URGENCY.index(c["urgency"]), PRODUCERS.index(c["producer"]), c["fingerprint"]))
    return {
        "version": PROTOCOL_VERSION, "policy": doc["policy"], "scope": doc["scope"], "seed": seed,
        "scans": scans, "wrapped": wrapped, "truncated": not wrapped and not stalled,
        "distinct": len(found),
        "by_fact": dict(sorted(Counter(f"{c['producer']}/{c['fact_type']}" for c in found).items())),
        "producers": {name: {key: dict(sorted(n.items())) for key, n in st.items()}
                      for name, st in states.items()},
        "examples": [{key: c[key] for key in ("producer", "fact_type", "references", "urgency", "fingerprint")}
                     for c in found[:10]],
    }


def format_scan_all(doc: dict) -> str:
    """Totals of a whole-store scan, for a person."""
    refused = doc.get("error")
    if refused:
        return f"cognition scan refused: {refused}"

    def counts(n: dict) -> str:
        return " ".join(f"{k}={v}" for k, v in n.items()) or "-"

    lines = [f"cognition scan --all  policy {doc['policy']}  project={doc['scope']['project'] or '-'}  "
             f"workspace={doc['scope']['workspace'] or '-'}  seed={doc['seed']}",
             f"scans={doc['scans']} distinct={doc['distinct']} "
             f"wrapped={'yes' if doc['wrapped'] else 'no'} truncated={'yes' if doc['truncated'] else 'no'}"]
    lines += [f"  {name:40s} {n}" for name, n in doc["by_fact"].items()]
    for name, st in doc["producers"].items():
        lines.append(f"  {name:21s} status: {counts(st['status'])}  rejected: {counts(st['rejected'])}")
    lines.append(f"examples: {len(doc['examples'])}")
    lines += [f"  {c['fact_type']:30s} {' '.join(c['references'])}  [{c['urgency']}] {c['fingerprint']}"
              for c in doc["examples"]]
    return "\n".join(lines)
