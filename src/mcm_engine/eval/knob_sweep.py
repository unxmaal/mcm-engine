"""Score the ranking weights and the search gate against click labels (#168),
on the search path the server uses. Read-only: hit counts are not bumped."""
from __future__ import annotations

import random
from contextlib import contextmanager
from datetime import datetime
from typing import Any, Iterable, Optional

from .. import scoring
from ..tools import search as search_mod
from .click_labels import Label

KNOBS: dict[str, tuple[Any, str]] = {
    name: (scoring, name) for name in (
        "W_RELEVANCE", "W_HIT", "W_REINFORCEMENT", "W_CORRECTNESS", "W_RECENCY",
        "W_IMPORTANCE", "W_SCOPE", "PINNED_WEIGHT")
}
MULTIPLIERS = (0.0, 0.25, 0.5, 1.0, 2.0, 4.0)
THRESHOLDS = (0.0, 0.25, 0.5, 1.0, 2.0, 4.0)


class _NoBump:
    def __init__(self, inner):
        self._inner = inner

    def increment(self, *a, **k):
        return None

    def __getattr__(self, name):
        return getattr(self._inner, name)


class Harness:
    """``as_of`` fixes "now" for age terms, so an old corpus copy is scored as
    it stood on that day."""

    def __init__(self, server, *, limit: int = 10, as_of: Optional[datetime] = None):
        self.ctx = server.ctx
        self.counters = _NoBump(server.ctx.counters)
        self.limit = limit
        self.as_of = as_of

    def _ids(self, label: Label, min_rank: float) -> list[tuple[str, int]]:
        ids: list = []
        kinds = search_mod._SCOPE_MAP.get(label.scope, search_mod._SCOPE_MAP["all"])
        with self._clock():
            search_mod._search_all_scopes(
                self.ctx.search, self.ctx.storage, self.counters, label.query, self.limit, [],
                min_rank=min_rank, project="", entity_types=kinds, ids_out=ids)
        return [(str(k).lower(), int(i)) for k, i in ids]

    @contextmanager
    def _clock(self):
        if self.as_of is None:
            yield
            return
        real = search_mod._age_days
        as_of = self.as_of

        def age(ts):
            if ts is None:
                return None
            now = as_of if ts.tzinfo is not None else as_of.replace(tzinfo=None)
            if ts.tzinfo is not None and now.tzinfo is None:
                now = now.replace(tzinfo=ts.tzinfo)
            return (now - ts).total_seconds() / 86400.0

        search_mod._age_days = age
        try:
            yield
        finally:
            search_mod._age_days = real

    def rank(self, label: Label, min_rank: float = 0.0) -> Optional[int]:
        """Best 1-based position of a clicked entry among hits of its own kind."""
        return self._rank(self._ids(label, min_rank), label)

    @staticmethod
    def _rank(ids, label: Label) -> Optional[int]:
        best = None
        seen: dict[str, int] = {}
        for kind, eid in ids:
            seen[kind] = seen.get(kind, 0) + 1
            if (kind, eid) in label.clicked and (best is None or seen[kind] < best):
                best = seen[kind]
        return best

    def gated(self, label: Label, threshold: float) -> tuple[bool, int]:
        ids = self._ids(label, threshold)
        return self._rank(ids, label) is not None, len(ids)

    @contextmanager
    def setting(self, knob: str, value: float):
        mod, attr = KNOBS[knob]
        old = getattr(mod, attr)
        setattr(mod, attr, value)
        try:
            yield
        finally:
            setattr(mod, attr, old)


def answerable(h: Harness, labels: Iterable[Label]) -> list[Label]:
    """Labels with a clicked entry that exists in this store."""
    from ..backends import EntityType

    def has(kind: str, eid: int) -> bool:
        try:
            return bool(h.ctx.storage.entry_exists(EntityType(kind), eid))
        except Exception:
            return False

    return [lab for lab in labels if any(has(k, i) for k, i in lab.clicked)]


def _rr(rank: Optional[int]) -> float:
    return 1.0 / rank if rank else 0.0


def metrics(ranks: list[Optional[int]]) -> dict:
    n = len(ranks)
    if not n:
        return {"n": 0, "found": 0, "mrr": None, "recall_at_1": None, "recall_at_5": None,
                "recall_at_10": None}
    at = lambda k: sum(1 for r in ranks if r and r <= k) / n
    return {"n": n, "found": sum(1 for r in ranks if r), "mrr": sum(_rr(r) for r in ranks) / n,
            "recall_at_1": at(1), "recall_at_5": at(5), "recall_at_10": at(10)}


def bootstrap_ci(deltas: list[float], *, seed: int = 0, rounds: int = 2000) -> tuple[float, float]:
    """95% interval of the mean of paired differences."""
    if not deltas:
        return (0.0, 0.0)
    rng = random.Random(seed)
    n = len(deltas)
    means = sorted(sum(deltas[rng.randrange(n)] for _ in range(n)) / n for _ in range(rounds))
    return (means[int(0.025 * rounds)], means[int(0.975 * rounds) - 1])


def sweep(h: Harness, labels: Iterable[Label], *, grid: Optional[dict] = None,
          seed: int = 0) -> dict:
    """One knob at a time around the current values. ``d_mrr`` and its interval
    are paired by label against the baseline."""
    labels = list(labels)
    base = [h.rank(lab) for lab in labels]
    if grid is None:
        grid = {k: sorted({getattr(m, a) * x for x in MULTIPLIERS}) for k, (m, a) in KNOBS.items()}
    report = {"labels": len(labels), "limit": h.limit, "baseline": metrics(base), "knobs": {}}
    for knob, values in grid.items():
        mod, attr = KNOBS[knob]
        default = getattr(mod, attr)
        rows = []
        for v in values:
            with h.setting(knob, v):
                ranks = [h.rank(lab) for lab in labels]
            m = metrics(ranks)
            deltas = [_rr(a) - _rr(b) for a, b in zip(ranks, base)]
            rows.append({"value": v, "is_default": v == default, "mrr": m["mrr"],
                         "recall_at_5": m["recall_at_5"],
                         "d_mrr": (m["mrr"] or 0.0) - (report["baseline"]["mrr"] or 0.0),
                         "ci": list(bootstrap_ci(deltas, seed=seed)),
                         "moved": sum(1 for d in deltas if d)})
        report["knobs"][knob] = rows
    return report


def threshold_curve(h: Harness, labels: Iterable[Label], values=THRESHOLDS) -> list[dict]:
    """Per gate value: labels whose clicked entry the gate still returns, and
    how many hits a query brings back."""
    labels = list(labels)
    rows = []
    for t in values:
        got = [h.gated(lab, t) for lab in labels]
        rows.append({"threshold": t, "labels": len(labels), "kept": sum(1 for k, _ in got if k),
                     "returned_per_query": (sum(c for _, c in got) / len(got)) if got else 0.0})
    return rows


def format_report(report: dict, curve: Optional[list[dict]] = None) -> str:
    b = report["baseline"]
    f = lambda x: "n/a" if x is None else f"{x:.3f}"
    out = [f"labels {report['labels']}  limit {report['limit']}",
           f"baseline  MRR {f(b['mrr'])}  recall@1 {f(b['recall_at_1'])}  "
           f"recall@5 {f(b['recall_at_5'])}  recall@10 {f(b['recall_at_10'])}  found {b['found']}",
           "", f"{'knob':<18}{'value':>8}{'MRR':>8}{'dMRR':>9}  {'95% interval':<20}{'moved':>6}"]
    for knob, rows in report["knobs"].items():
        if not any(r["moved"] for r in rows):
            continue
        for r in rows:
            mark = "*" if r["is_default"] else " "
            out.append(f"{knob:<18}{r['value']:>7.2f}{mark}{f(r['mrr']):>8}{r['d_mrr']:>+9.3f}  "
                       f"[{r['ci'][0]:+.3f}, {r['ci'][1]:+.3f}]   {r['moved']:>6}")
    out.append("* current value. An interval that spans 0 is no evidence for a change.")
    inert = [k for k, rows in report["knobs"].items() if not any(r["moved"] for r in rows)]
    if inert:
        out.append("Untested here (no value moved any label, so this store or these labels "
                   "carry no variation in the signal): " + ", ".join(inert))
    if curve:
        out += ["", f"{'gate':>8}{'kept':>8}{'hits/query':>12}"]
        out += [f"{r['threshold']:>8.2f}{r['kept']:>5}/{r['labels']:<3}{r['returned_per_query']:>11.1f}"
                for r in curve]
    return "\n".join(out)
