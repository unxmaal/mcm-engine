"""Deterministic near-duplicate detection for rules (issue #30, gap 4).

Embedding-free MinHash + LSH banding over rule text, in the spirit of
Graphiti's `dedup_helpers.py`. The pre-#30 KB had only title-string-equality
dedup, so near-identical rules (same content, cosmetic diff; or a re-store with
a minor edit) accumulated silently.

DETERMINISTIC by construction: the MinHash permutations are fixed blake2b hashes
keyed by a constant per-slot seed, so the same corpus yields the same clusters
across runs and machines. That is the whole point versus an embedding/RAG
approach — reproducible, auditable candidate detection with no model and no RNG.

SURFACING ONLY: this module finds candidate clusters; it never mutates a store.
Callers (e.g. the `find_duplicate_rules` tool) decide what, if anything, to
supersede.
"""
from __future__ import annotations

import hashlib
import math
import re
from collections import Counter
from functools import lru_cache
from itertools import combinations
from typing import Iterable, Optional

from .tunables import env_float

_WORD_RE = re.compile(r"[a-z0-9]+")

# Structural algorithm params (NOT env-overridable: NUM_PERM must stay divisible
# by LSH_BANDS, and changing the shingle size invalidates stored signatures).
NUM_PERM = 32          # MinHash signature length
SHINGLE_N = 2          # word n-gram size (bigrams: order-aware but lenient)
LSH_BANDS = 8          # NUM_PERM must be divisible by LSH_BANDS
# Behavior gate (unvalidated default); env-overridable for sweeps (#149).
MIN_ENTROPY = env_float("MCM_DEDUP_MIN_ENTROPY", 1.5)
_MAX_HASH = (1 << 64) - 1


def normalize(text: str) -> str:
    """Lowercase, drop non-alphanumerics to spaces, collapse whitespace."""
    return " ".join(_WORD_RE.findall((text or "").lower()))


def _tokens(text: str) -> list[str]:
    return normalize(text).split()


def shannon_entropy(text: str) -> float:
    """Token-distribution Shannon entropy (bits). Low for trivial/repetitive
    text, so it gates out titles too low-information to dedup reliably."""
    toks = _tokens(text)
    if not toks:
        return 0.0
    total = len(toks)
    counts = Counter(toks)
    return -sum((c / total) * math.log2(c / total) for c in counts.values())


def _shingles(text: str, n: int = SHINGLE_N) -> frozenset[str]:
    toks = _tokens(text)
    if len(toks) < n:
        return frozenset(toks)  # too short for n-grams: fall back to token set
    return frozenset(" ".join(toks[i:i + n]) for i in range(len(toks) - n + 1))


def _perm_hash(shingle: str, seed: int) -> int:
    """Deterministic per-permutation hash: blake2b keyed by a fixed seed."""
    digest = hashlib.blake2b(
        shingle.encode("utf-8"), digest_size=8, salt=seed.to_bytes(2, "big")
    ).digest()
    return int.from_bytes(digest, "big")


def minhash_signature(text: str, num_perm: int = NUM_PERM) -> tuple[int, ...]:
    """Fixed-permutation MinHash signature of the text's shingle set."""
    sh = _shingles(text)
    if not sh:
        return tuple([_MAX_HASH] * num_perm)
    return tuple(min(_perm_hash(s, seed) for s in sh) for seed in range(num_perm))


def _signature_similarity(a: tuple[int, ...], b: tuple[int, ...]) -> float:
    if not a or not b:
        return 0.0
    return sum(1 for x, y in zip(a, b) if x == y) / len(a)


def jaccard_estimate(a_text: str, b_text: str, num_perm: int = NUM_PERM) -> float:
    """MinHash estimate of the Jaccard similarity of two texts' shingle sets."""
    return _signature_similarity(
        minhash_signature(a_text, num_perm), minhash_signature(b_text, num_perm)
    )


class _UnionFind:
    def __init__(self) -> None:
        self._parent: dict = {}

    def find(self, x):
        p = self._parent.setdefault(x, x)
        while p != x:
            self._parent[x] = self._parent.setdefault(p, p)
            x, p = p, self._parent[p]
        return x

    def union(self, a, b) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self._parent[ra] = rb


NEAR_DUPLICATE = 0.9


def _weighed(text: str, kept: Optional[dict]) -> tuple:
    """A text's entropy and a digest of its normalized form; worked out once a text when kept is given."""
    key = ("weighed", hashlib.sha256(text.encode("utf-8")).digest())
    if kept is not None and key in kept:
        return kept[key]
    out = (shannon_entropy(text), hashlib.sha256(normalize(text).encode("utf-8")).digest())
    if kept is not None:
        kept[key] = out
    return out


def pair_similarity(a: str, b: str, *, signature=None, min_entropy: Optional[float] = None,
                    kept: Optional[dict] = None) -> Optional[float]:
    """The estimate find_near_duplicates verifies one pair with; None when either text is too thin to compare."""
    (ea, na), (eb, nb) = _weighed(a, kept), _weighed(b, kept)
    if min(ea, eb) < (MIN_ENTROPY if min_entropy is None else min_entropy):
        return None
    if na == nb:
        return 1.0
    signature = signature or minhash_signature
    return _signature_similarity(signature(a), signature(b))


def find_near_duplicates(
    items: Iterable[tuple],
    *,
    threshold: float = NEAR_DUPLICATE,
    num_perm: int = NUM_PERM,
    min_entropy: float = MIN_ENTROPY,
) -> list[list]:
    """Cluster near-duplicate items.

    ``items`` is an iterable of ``(id, text)``. Returns a deterministically
    ordered list of clusters (each a list of >=2 ids) whose members are
    estimated to share Jaccard similarity >= ``threshold``. Items whose text is
    below ``min_entropy`` are gated out (too low-information to dedup reliably).

    LSH banding generates candidate pairs (items sharing any band block); each
    candidate is then verified against the full signature so bands only prune,
    never decide.
    """
    rows = [
        (rid, text) for rid, text in items
        if shannon_entropy(text) >= min_entropy
    ]
    sigs = {rid: minhash_signature(text, num_perm) for rid, text in rows}

    # Exact fast path: identical normalized text is always a duplicate.
    uf = _UnionFind()
    exact: dict[str, list] = {}
    for rid, text in rows:
        exact.setdefault(normalize(text), []).append(rid)
    for group in exact.values():
        for other in group[1:]:
            uf.union(group[0], other)

    # LSH banding -> candidate pairs -> verify with the full signature.
    band_size = max(1, num_perm // LSH_BANDS)
    buckets: dict[tuple, list] = {}
    for rid in sigs:
        sig = sigs[rid]
        for b in range(0, num_perm, band_size):
            key = (b,) + sig[b:b + band_size]
            buckets.setdefault(key, []).append(rid)
    seen_pairs: set = set()
    for members in buckets.values():
        if len(members) < 2:
            continue
        for i in range(len(members)):
            for j in range(i + 1, len(members)):
                pair = (members[i], members[j])
                if pair in seen_pairs:
                    continue
                seen_pairs.add(pair)
                if _signature_similarity(sigs[pair[0]], sigs[pair[1]]) >= threshold:
                    uf.union(pair[0], pair[1])

    clusters: dict = {}
    for rid in sigs:
        clusters.setdefault(uf.find(rid), []).append(rid)
    result = [sorted(members) for members in clusters.values() if len(members) >= 2]
    result.sort(key=lambda c: (c[0], c))
    return result


# --- Conflict detection (issue #32): topic-similar but body-divergent -------

# Unvalidated defaults (FINDING #5 measured these produce false positives / miss
# semantic conflicts); env-overridable for sweeps (#149).
TOPIC_THRESHOLD = env_float("MCM_DEDUP_TOPIC_THRESHOLD", 0.5)
BODY_THRESHOLD = env_float("MCM_DEDUP_BODY_THRESHOLD", 0.4)
SUBSUME_THRESHOLD = env_float("MCM_DEDUP_SUBSUME_THRESHOLD", 0.8)


def classify_conflict(body_a: str, body_b: str) -> str:
    """Label a conflict pair (issue #33) by body-shingle CONTAINMENT asymmetry:
    ``subsumes`` (a contains ~all of b and is larger), ``subsumed`` (a is
    contained in b), else ``contradictory`` (neither contains the other —
    genuinely divergent). Deterministic; no LLM."""
    sa, sb = _shingles(body_a), _shingles(body_b)
    if not sa or not sb:
        return "contradictory"
    inter = len(sa & sb)
    if inter / len(sb) >= SUBSUME_THRESHOLD and len(sa) > len(sb):
        return "subsumes"
    if inter / len(sa) >= SUBSUME_THRESHOLD and len(sb) > len(sa):
        return "subsumed"
    return "contradictory"


def find_conflicts(
    items: Iterable[tuple],
    *,
    topic_threshold: float = TOPIC_THRESHOLD,
    body_threshold: float = BODY_THRESHOLD,
    min_entropy: float = MIN_ENTROPY,
    only=None,
) -> list[tuple]:
    """Surface CONFLICT candidates: pairs that are topically similar but whose
    bodies diverge ("same subject, opposite story").

    ``items`` is an iterable of ``(id, topic_text, body_text)``. A pair is a
    candidate iff topic similarity >= ``topic_threshold`` AND body similarity
    <= ``body_threshold``. This is the INVERSE of ``find_near_duplicates`` (high
    similarity on the WHOLE text): a near-duplicate has HIGH body similarity and
    is therefore excluded. Rows whose topic is below ``min_entropy``, or whose
    body has no shingles (can't assess divergence), are skipped.

    Deterministic; returns sorted ``(id_a, id_b, label)`` triples (id_a < id_b),
    label in {contradictory, subsumes, subsumed} (issue #33, see classify_conflict).

    ``only``: an id; return just the pairs it is in, without comparing the rest (#505).
    """
    text = {
        rid: (topic, body) for rid, topic, body in items
        if shannon_entropy(topic) >= min_entropy and _WORD_RE.search((body or "").lower())
    }
    topic_sig = lru_cache(maxsize=None)(lambda rid: minhash_signature(text[rid][0]))
    body_sig = lru_cache(maxsize=None)(lambda rid: minhash_signature(text[rid][1]))
    pairs: list[tuple] = []
    for a, b in _topic_pairs(text, topic_threshold, only):
        if _signature_similarity(topic_sig(a), topic_sig(b)) < topic_threshold:
            continue
        if _signature_similarity(body_sig(a), body_sig(b)) <= body_threshold:
            lo, hi = (a, b) if a <= b else (b, a)
            pairs.append((lo, hi, classify_conflict(text[lo][1], text[hi][1])))
    pairs.sort()
    return pairs


def _topic_pairs(text: dict, topic_threshold: float, only) -> Iterable[tuple]:
    """Pairs whose topics can reach the threshold: two signatures agree in a slot only when a shingle is shared."""
    if only is not None and only not in text:
        return
    if topic_threshold <= 0:
        yield from combinations(text, 2) if only is None else ((only, r) for r in text if r != only)
        return
    shingles = {rid: _shingles(topic) or {""} for rid, (topic, _) in text.items()}
    if only is not None:
        mine = shingles[only]
        yield from ((only, r) for r, theirs in shingles.items() if r != only and not mine.isdisjoint(theirs))
        return
    holders: dict[str, list] = {}
    for rid, theirs in shingles.items():
        near = {r for s in theirs for r in holders.get(s, ())}
        yield from ((r, rid) for r in near)
        for s in theirs:
            holders.setdefault(s, []).append(rid)
