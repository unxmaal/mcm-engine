"""Composite search rank — scale-free additive-hybrid (issues #25 / #27).

#25 introduced the additive-hybrid weighted sum but normalized the lexical
relevance with a fixed-scale sigmoid whose midpoint was calibrated for SQLite
FTS5 bm25 (magnitudes ~1-20). The Postgres adapter scores with ts_rank_cd on a
much smaller scale (~0.1-1), so that sigmoid collapsed relevance to ~0 there and
counters dominated. #27 replaces the fixed sigmoid with BATCH MIN-MAX relative
normalization applied in the search layer:

    relevance = (raw_rank - batch_min) / (batch_max - batch_min)

which is scale-free — identical behavior for bm25, ts_rank_cd, or any future
adapter, with zero per-scale tuning. `compose_rank` therefore receives a
pre-normalized `relevance` in [0,1]; tools/search.py computes it across each
query's candidate batch.

    composite = W_RELEVANCE     * relevance                    # [0,1], batch min-max
              + W_HIT           * saturate(hit_count)          # x/(x+k), [0,1)
              + W_REINFORCEMENT * saturate(reinforcement_count)
              + W_CORRECTNESS   * tanh(net_outcomes / scale)   # signed, [-1,1]
              + W_RECENCY       * recency_bonus(age_days)      # linear, [0,1]
              + PINNED_WEIGHT   * (1 if pinned else 0)

W_RELEVANCE > the summed other non-pinned weights, so a top-of-batch match is
never out-voted by counter noise. Correctness (issue #21) is signed: a failing
rule is demoted (not banned), an untested / net-zero rule is neutral. Sign
convention unchanged: higher = better.
"""
from __future__ import annotations

import math
from typing import Optional

from .hierarchy import IMPORTANCE_MAX
from .tunables import env_float

# --- weights (on the NORMALIZED [0,1]/[-1,1] terms) -------------------------
# Relevance must exceed the sum of the other non-pinned weights
# (0.1+0.3+0.5+0.3 + importance 0.5 + scope 0.1 = 1.8) so a top-of-batch match
# is never swamped by maxed-out counters or a high hierarchy tier.
# Defaults are hand-chosen (unvalidated); env-overridable for sweeps (#149).
W_RELEVANCE = env_float("MCM_SCORE_W_RELEVANCE", 2.0)
W_HIT = env_float("MCM_SCORE_W_HIT", 0.1)
W_REINFORCEMENT = env_float("MCM_SCORE_W_REINFORCEMENT", 0.3)
W_CORRECTNESS = env_float("MCM_SCORE_W_CORRECTNESS", 0.5)
W_RECENCY = env_float("MCM_SCORE_W_RECENCY", 0.3)
PINNED_WEIGHT = env_float("MCM_SCORE_PINNED_WEIGHT", 2.0)
# Hierarchy (issue #64): importance is the dominant of the two — an invariant
# (importance 2) universal rule gets +0.6, comparable to a strong correctness
# signal, enough to reorder similar-relevance rules but not override a clearly
# better text match. Rules-only: knowledge callers omit both -> zero effect.
W_IMPORTANCE = env_float("MCM_SCORE_W_IMPORTANCE", 0.5)
W_SCOPE = env_float("MCM_SCORE_W_SCOPE", 0.1)

# --- normalization tunables -------------------------------------------------
HIT_SATURATION = env_float("MCM_SCORE_HIT_SATURATION", 10.0)
REINFORCEMENT_SATURATION = env_float("MCM_SCORE_REINFORCEMENT_SATURATION", 3.0)
CORRECTNESS_SCALE = env_float("MCM_SCORE_CORRECTNESS_SCALE", 2.0)
RECENCY_WINDOW_DAYS = env_float("MCM_SCORE_RECENCY_WINDOW_DAYS", 30.0)
RECENCY_MAX_BONUS = env_float("MCM_SCORE_RECENCY_MAX_BONUS", 1.0)


def minmax_normalize(value: float, lo: float, hi: float) -> float:
    """Scale a raw lexical rank to [0,1] relative to the candidate batch.

    Scale-free: works identically for bm25 (~1-20) or ts_rank_cd (~0.1-1) since
    it uses the batch's own min/max. A degenerate batch (hi <= lo: a single hit,
    or all-equal scores) returns 1.0 — uniform, so the other signals break the
    tie. Clamped to [0,1] for safety.
    """
    if hi <= lo:
        return 1.0
    v = (float(value) - lo) / (hi - lo)
    if v < 0.0:
        return 0.0
    if v > 1.0:
        return 1.0
    return v


def _saturate(count: Optional[int], k: float) -> float:
    """Unbounded non-negative counter -> [0,1) with diminishing returns."""
    x = max(0.0, float(count or 0))
    return x / (x + k)


def _correctness_term(correct_count: Optional[int], incorrect_count: Optional[int]) -> float:
    """Signed correctness in [-1,1]: 0 for no data or net-zero, positive when
    outcomes net-pass, negative when they net-fail."""
    net = float(correct_count or 0) - float(incorrect_count or 0)
    if net == 0.0:
        return 0.0
    return math.tanh(net / CORRECTNESS_SCALE)


def _importance_term(importance: Optional[int]) -> float:
    """Ordinal importance (0..IMPORTANCE_MAX) -> [0,1]. None/absent -> 0."""
    if not IMPORTANCE_MAX:
        return 0.0
    i = max(0, min(IMPORTANCE_MAX, int(importance or 0)))
    return i / IMPORTANCE_MAX


def _scope_term(scope: Optional[str]) -> float:
    """Universal rules are always-live; give them a small lift over
    situational (conditional) ones. None/anything-else -> 0."""
    return 1.0 if scope == "universal" else 0.0


def recency_bonus(age_days: Optional[float]) -> float:
    """Linear decay over RECENCY_WINDOW_DAYS, clamped at 0. Unchanged from v1."""
    if age_days is None:
        return 0.0
    if age_days >= RECENCY_WINDOW_DAYS:
        return 0.0
    if age_days <= 0:
        return RECENCY_MAX_BONUS
    return (RECENCY_WINDOW_DAYS - age_days) / RECENCY_WINDOW_DAYS


def compose_rank(
    *,
    relevance: float,
    hit_count: Optional[int],
    reinforcement_count: Optional[int],
    pinned: bool,
    age_days: Optional[float],
    correct_count: Optional[int] = None,
    incorrect_count: Optional[int] = None,
    importance: Optional[int] = None,
    scope: Optional[str] = None,
) -> float:
    """Additive-hybrid composite for knowledge + rules entities.

    `relevance` is a pre-normalized [0,1] lexical score (batch min-max, computed
    by the search layer — see `minmax_normalize`). `correct_count`/
    `incorrect_count` (issue #21) and `importance`/`scope` (issue #64) default
    to None so non-rule callers are unchanged.
    """
    base = (
        W_RELEVANCE * float(relevance)
        + W_HIT * _saturate(hit_count, HIT_SATURATION)
        + W_REINFORCEMENT * _saturate(reinforcement_count, REINFORCEMENT_SATURATION)
        + W_CORRECTNESS * _correctness_term(correct_count, incorrect_count)
        + W_RECENCY * recency_bonus(age_days)
        + W_IMPORTANCE * _importance_term(importance)
        + W_SCOPE * _scope_term(scope)
    )
    return base + (PINNED_WEIGHT if pinned else 0.0)


def compose_rank_pinned_only(
    *,
    relevance: float,
    pinned: bool,
    correct_count: Optional[float] = None,
    incorrect_count: Optional[float] = None,
) -> float:
    """Reduced composite for negative + errors entities, which track `pinned`
    and outcomes (#232) but no hit counters. `relevance` is the same
    batch-min-max [0,1] value."""
    return (W_RELEVANCE * float(relevance)
            + W_CORRECTNESS * _correctness_term(correct_count, incorrect_count)
            + (PINNED_WEIGHT if pinned else 0.0))
