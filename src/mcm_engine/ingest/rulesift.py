"""Mechanical rule-sift funnel — turn a raw candidate stream into a small
set of net-new, rule-shaped candidates WITHOUT a model (Slice 1).

The engine is model-free by design (see ``dedup.py``/``sanitize.py``). This
module keeps it that way for the cheap stages: every filter here is
deterministic regex + the existing MinHash machinery. Only what survives
this funnel is ever worth spending a cheap model on (Slice 2+).

Funnel:
  A. ``extract_spans``   pull rule-shaped spans (comment blocks, docstrings)
                         from raw code; treat already-curated prose (markdown,
                         extracted docstrings) as a single span.
  B. ``is_rule_like``    normative-language gate — a span has to read like a
                         rule (must/never/gotcha/...), not like plain code or
                         API boilerplate.
  C. ``classify_novelty`` band each surviving span against the existing rule
                         corpus via MinHash: KNOWN (drop), REFINE (same
                         subject, escalate later), NOVEL (genuinely new).
  D. ``sift``            run A->C over a candidate stream, then collapse
                         intra-run near-duplicates so the same gotcha copied
                         across files yields one survivor.

``sift`` is pure: it takes the ingester rows and the existing-rule corpus and
returns ``RuleCandidate`` objects. Reading the corpus from storage is
``load_existing_rules`` (thin, so the funnel stays unit-testable).
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from enum import Enum
from typing import Iterable, Optional

from ..backends import KnowledgeRow
from .. import dedup
from ..tunables import env_float, env_int
from .. import reads


# --- Novelty bands ----------------------------------------------------------

class Band(str, Enum):
    KNOWN = "known"     # near-identical to an existing rule — drop / reinforce
    REFINE = "refine"   # same subject, body diverges — a refinement candidate
    NOVEL = "novel"     # no close existing rule — genuinely new


# Thresholds mirror dedup.py's semantics: >=0.9 is the near-duplicate line it
# already uses for rule merges; 0.5 is its "same subject" topic threshold.
# Unvalidated defaults; env-overridable for sweeps (#149).
KNOWN_THRESHOLD = env_float("MCM_RULESIFT_KNOWN_THRESHOLD", 0.9)
NOVEL_THRESHOLD = env_float("MCM_RULESIFT_NOVEL_THRESHOLD", 0.5)

# A span has to carry at least this many normalized tokens to be worth judging
# (drops "# TODO", "# fixme", bare markers).
MIN_TOKENS = env_int("MCM_RULESIFT_MIN_TOKENS", 3)


def band_for(sim: float) -> Band:
    """Map a similarity score to a novelty band (boundaries inclusive upward)."""
    if sim >= KNOWN_THRESHOLD:
        return Band.KNOWN
    if sim >= NOVEL_THRESHOLD:
        return Band.REFINE
    return Band.NOVEL


# --- A. span extraction -----------------------------------------------------

# Prose ingesters hand us curated text already; only raw code needs scanning.
_LINE_COMMENT_RE = re.compile(r"^\s*(?:#|//|--)\s?(.*)$")
_BLOCK_COMMENT_RE = re.compile(r"/\*(.*?)\*/", re.DOTALL)
_TRIPLE_RE = re.compile(r"(?:\"\"\"|''')(.*?)(?:\"\"\"|''')", re.DOTALL)


def extract_spans(text: str, *, raw_code: bool) -> list[str]:
    """Pull candidate rule spans from ``text``.

    ``raw_code=False``: the text is already curated prose (a markdown note, an
    extracted docstring) — return it as a single span (empty -> nothing).

    ``raw_code=True``: scan source for the places rules actually live — block
    comments, triple-quoted docstrings, and runs of consecutive line comments
    (merged into one span so a multi-line warning stays whole). Code bodies are
    dropped entirely. Line comments must start the line (after whitespace) so a
    mid-line ``//`` inside a URL or string isn't mistaken for a comment.
    """
    if not text.strip():
        return []
    if not raw_code:
        return [text.strip()]

    spans: list[str] = []

    for m in _BLOCK_COMMENT_RE.finditer(text):
        s = _clean_block_comment(m.group(1))
        if s:
            spans.append(s)
    for m in _TRIPLE_RE.finditer(text):
        s = m.group(1).strip()
        if s:
            spans.append(s)

    # Runs of consecutive line comments merge into one span.
    run: list[str] = []
    for line in text.split("\n"):
        m = _LINE_COMMENT_RE.match(line)
        if m:
            run.append(m.group(1).rstrip())
        elif run:
            spans.append(" ".join(run).strip())
            run = []
    if run:
        spans.append(" ".join(run).strip())

    return [s for s in spans if s]


def _clean_block_comment(body: str) -> str:
    """Strip the leading ``*`` decoration common in ``/* ... */`` blocks."""
    lines = [re.sub(r"^\s*\*\s?", "", ln).strip() for ln in body.split("\n")]
    return " ".join(ln for ln in lines if ln).strip()


# --- B. rule-likeness gate --------------------------------------------------

# High-signal normative / warning language. Deliberately excludes weak words
# like "should"/"only" that pepper ordinary prose — over-admitting here just
# means more spans reach the (future) model stage, but for Slice 1 the agent
# eyeballs survivors, so we keep the gate tight.
_NORMATIVE_RE = re.compile(
    r"\b("
    r"must|never|always|avoid|ensure|require[sd]?|"
    r"do ?n['’]?t|does ?n['’]?t|won['’]?t|cannot|can['’]?t|"
    r"note|warning|caution|gotcha|hacks?|workarounds?|fixme|"
    r"careful|important|remember|make sure|be sure|watch out|"
    r"needs? to|has to|have to"
    r")\b",
    re.IGNORECASE,
)


def is_rule_like(text: str) -> bool:
    """True if ``text`` reads like a rule: enough content AND at least one
    normative/warning marker. Plain code descriptions and API-doc boilerplate
    ("Args:/Returns:") carry no marker and are dropped."""
    if len(dedup.normalize(text).split()) < MIN_TOKENS:
        return False
    return _NORMATIVE_RE.search(text) is not None


# A loose span needs more substance than the strict floor: the strict gate leans
# on the normative marker for precision, so 3 tokens is fine there; the loose
# gate has no marker to lean on, so it wants enough prose to be a real fact.
MIN_SUBSTANCE_TOKENS = env_int("MCM_RULESIFT_MIN_SUBSTANCE_TOKENS", 6)  # unvalidated; sweep via #149

# Pure API-doc / navigation boilerplate — lines that are ONLY a section header
# ("Args:", "Returns:", "See also"). A span made of nothing but these carries no
# knowledge; drop it even in loose mode.
_BOILERPLATE_LINE_RE = re.compile(
    r"^\s*(args|arguments|returns?|raises?|yields?|parameters|params|"
    r"attributes|examples?|see also|todo|fixme|note)\s*:?\s*$",
    re.IGNORECASE,
)


def is_substantive(text: str) -> bool:
    """Loose rule-likeness gate (issue #80): admit descriptive-but-substantive
    spans — architecture facts, module/contract descriptions, "X does Y" prose —
    that carry no normative marker, while still dropping trivially short spans and
    pure API-doc boilerplate. Precision moves downstream to the adjudicator
    (LLM/human); this gate only keeps the obvious noise out."""
    if len(dedup.normalize(text).split()) < MIN_SUBSTANCE_TOKENS:
        return False
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if lines and all(_BOILERPLATE_LINE_RE.match(ln) for ln in lines):
        return False
    return True


def passes_gate(text: str, *, strict: bool) -> bool:
    """The rule-likeness gate, selectable by mode (issue #80).

    ``strict=True`` (default everywhere): the tight normative-marker gate
    (``is_rule_like``) — precision here, for curated rule ingest.

    ``strict=False``: loose mode — anything the strict gate admits PLUS
    descriptive-but-substantive spans (``is_substantive``), so a downstream
    adjudicator, not this gate, becomes the precision stage. Loose is a strict
    superset, so switching modes never drops a span strict would have kept."""
    if strict:
        return is_rule_like(text)
    return is_rule_like(text) or is_substantive(text)


# --- C. novelty banding -----------------------------------------------------


def classify_novelty(
    text: str, existing: Iterable[tuple[int, str]]
) -> tuple[Band, Optional[int]]:
    """Band ``text`` against the existing rule corpus.

    ``existing`` is ``(rule_id, rule_text)`` pairs. Returns ``(band, rule_id)``
    where ``rule_id`` is the best match for KNOWN/REFINE (what to reinforce or
    refine) and ``None`` for NOVEL (nothing close enough to name).
    """
    best_id: Optional[int] = None
    best_sim = 0.0
    for rid, rtext in existing:
        sim = dedup.jaccard_estimate(text, rtext)
        if sim > best_sim:
            best_sim, best_id = sim, rid
    band = band_for(best_sim)
    return band, (best_id if band is not Band.NOVEL else None)


# --- D. the funnel ----------------------------------------------------------


@dataclass
class RuleCandidate:
    """A net-new (or refining) rule-shaped span that survived the funnel."""

    text: str
    source_topic: str            # ingester topic it came from (file / func)
    band: Band
    matched_rule_id: Optional[int] = None   # set for REFINE (the rule to refine)


def sift(
    rows: Iterable[KnowledgeRow],
    existing_rules: Iterable[tuple[int, str]],
    *,
    raw_code: bool,
) -> list[RuleCandidate]:
    """Run the mechanical funnel over an ingester's candidate rows.

    ``raw_code`` selects extraction mode (True for the text-dir catch-all which
    yields whole source files; False for curated ingesters like markdown-dir /
    python-ast). Returns rule-shaped, non-KNOWN survivors with intra-run
    near-duplicates collapsed.
    """
    existing = list(existing_rules)
    survivors: list[RuleCandidate] = []
    for row in rows:
        detail = getattr(row, "detail", "") or ""
        for span in extract_spans(detail, raw_code=raw_code):
            if not is_rule_like(span):
                continue
            band, matched = classify_novelty(span, existing)
            if band is Band.KNOWN:
                continue
            survivors.append(RuleCandidate(
                text=span,
                source_topic=getattr(row, "topic", ""),
                band=band,
                matched_rule_id=matched,
            ))
    return _collapse_duplicates(survivors)


def sift_groups(
    groups: Iterable[tuple[Iterable[KnowledgeRow], bool]],
    existing_rules: Iterable[tuple[int, str]],
) -> list[RuleCandidate]:
    """Sift several ingester outputs together (union ingestion, #53).

    ``groups`` is an iterable of ``(rows, raw_code)`` — one entry per ingester,
    each carrying its own extraction mode (text-dir yields whole source files
    -> ``raw_code=True``; curated ingesters -> ``False``). Each group is sifted
    in its own mode, then near-duplicates are collapsed across the COMBINED
    survivor set so a rule that shows up via two ingesters isn't emitted twice.
    """
    existing = list(existing_rules)
    combined: list[RuleCandidate] = []
    for rows, raw_code in groups:
        combined.extend(sift(rows, existing, raw_code=raw_code))
    return _collapse_duplicates(combined)


def sift_spans(
    spans: Iterable[tuple[str, str]],
    existing_rules: Iterable[tuple[int, str]],
    *,
    strict: bool = True,
) -> list[RuleCandidate]:
    """Sift already-extracted spans against the corpus (remote ingestion, #72).

    The file-walking + span extraction ran client-side (`extract_spans`); this is
    the corpus-dependent tail — the rule-like gate, MinHash novelty banding, and
    intra-run dedup — so it runs server-side where the rule corpus lives. ``spans``
    is an iterable of ``(text, source_topic)``. Returns the non-KNOWN survivors
    (NOVEL + REFINE), REFINE carrying the id of the existing rule to compare.

    ``strict`` selects the rule-likeness gate (issue #80): ``True`` (default)
    keeps the tight normative-marker gate; ``False`` also admits descriptive-but-
    substantive spans and leaves precision to a downstream adjudicator. Novelty
    banding and intra-run dedup are unchanged in either mode.
    """
    existing = list(existing_rules)
    survivors: list[RuleCandidate] = []
    for text, source_topic in spans:
        span = (text or "").strip()
        if not span or not passes_gate(span, strict=strict):
            continue
        band, matched = classify_novelty(span, existing)
        if band is Band.KNOWN:
            continue
        survivors.append(RuleCandidate(
            text=span,
            source_topic=source_topic or "",
            band=band,
            matched_rule_id=matched,
        ))
    return _collapse_duplicates(survivors)


def _collapse_duplicates(survivors: list[RuleCandidate]) -> list[RuleCandidate]:
    """Drop intra-run near-duplicate spans, keeping the first of each cluster
    (order preserved). Reuses dedup's deterministic MinHash clustering."""
    if len(survivors) < 2:
        return survivors
    clusters = dedup.find_near_duplicates(
        [(i, c.text) for i, c in enumerate(survivors)], threshold=KNOWN_THRESHOLD
    )
    drop: set[int] = set()
    for cluster in clusters:
        drop.update(cluster[1:])
    return [c for i, c in enumerate(survivors) if i not in drop]


def load_existing_rules(storage) -> list[tuple[int, str]]:
    """Read the ACTIVE rule corpus from storage as ``(id, text)`` pairs, where
    text is ``title + keywords + content`` — the same projection consolidate.py
    dedups over. Archived/superseded rules are excluded."""
    from ..backends import EntityType

    out: list[tuple[int, str]] = []
    for r in reads.iter_rows(storage, EntityType.RULE):
        if getattr(r, "archived", False):
            continue
        if getattr(r, "status", "active") == "superseded":
            continue
        text = " ".join(part for part in (
            getattr(r, "title", "") or "",
            getattr(r, "keywords", "") or "",
            getattr(r, "content", "") or "",
        ) if part).strip()
        out.append((r.id, text))
    return out
