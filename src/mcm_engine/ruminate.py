"""Rumination, the model-free part (#404): what is untied, and which entries may be tied to which."""
from __future__ import annotations

import hashlib
import math
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, fields
from typing import Any, Callable, Iterable, Optional

from .backends import Entry, ErrorRow, KnowledgeRow, NegativeRow, RuleRow
from .cognition import storage_reads
from .hooks.terms import TOOL_NAMES
from .policies import policy_for
from .schema import ENTRY_KINDS as KINDS
from .tunables import env_float, env_int

PAGE = 500
PER_ANCHOR = env_int("MCM_RUMINATE_PER_ANCHOR", 20)
RARE_STRONG = env_int("MCM_RUMINATE_RARE_STRONG", 12)
RARE_STRONG_SHARE = env_float("MCM_RUMINATE_RARE_STRONG_SHARE", 0.01)
RARE_WORD = env_int("MCM_RUMINATE_RARE_WORD", 3)
RARE_WORD_SHARE = env_float("MCM_RUMINATE_RARE_WORD_SHARE", 0.005)
MIN_WORDS = env_int("MCM_RUMINATE_MIN_WORDS", 3)
NOT_TEXT = frozenset({"content_hash", "created_by", "updated_by", "archived_at", "category", "scope", "file_path"})
OWN_WORDS = TOOL_NAMES | {f.name for row in (Entry, KnowledgeRow, NegativeRow, ErrorRow, RuleRow) for f in fields(row)}
WEIGHT = {"path": 2.0, "ident": 1.5, "issue": 1.0, "word": 1.0}

_PATH = re.compile(r"(?<![\w.-])(?:[\w.-]+/)*([\w-]+(?:\.[\w-]+)*\.(?:py|go|sh|json|ya?ml|toml|sql|tsx?|jsx?|tf|rs|c|h|"
                   r"md|txt|cfg|ini|lock|sqlite))(?![\w-])")
_IDENT = re.compile(r"(?<![\w.])(?:[A-Za-z][A-Za-z0-9]*(?:_[A-Za-z0-9]+)+|[a-z]+[0-9]*(?:[A-Z][a-z0-9]+)+)(?![\w])")
_ISSUE = re.compile(r"(?<![\w&])#(\d{1,6})(?!\w)")
_WORD = re.compile(r"[a-z][a-z0-9]{2,}")


@dataclass(frozen=True)
class Tie:
    ref: tuple
    score: float
    reasons: tuple


@dataclass(frozen=True)
class Source:
    page: Callable[[str, int, int], list]
    relations: Callable[[], Iterable]


def reads_of(storage) -> Source:
    """Reads that change no counter: pages of entries, and every relation in one pass."""
    return Source(page=storage_reads(storage).page, relations=storage.iter_relations)


def _live(e: Entry) -> bool:
    return (e.status or "active") == "active" and e.superseded_by is None and not (e.facets or {}).get("archived")


def corpus(reads, *, project: str = "") -> list[Entry]:
    """Every live entry, or one project's and those with no project."""
    page, out = reads.page, []
    for kind in KINDS:
        after = 0
        while True:
            rows = page(kind, after, PAGE)
            out += [e for e in rows if _live(e) and (not project or not e.project or e.project == project)]
            if len(rows) < PAGE:
                break
            after = rows[-1].id
    return out


def text_of(e: Entry) -> str:
    parts = [e.title, e.summary, e.body, e.tags]
    parts += [v for k, v in sorted((e.facets or {}).items()) if isinstance(v, str) and k not in NOT_TEXT]
    return "\n".join(p for p in parts if p)


def signals(text: str) -> set:
    """The (class, token) marks of a text: file names, identifiers, issue numbers and words, each span counted once."""
    out = {("path", m.group(1).lower()) for m in _PATH.finditer(text)}
    rest = _PATH.sub(" ", text)
    out |= {("ident", m.group(0).lower()) for m in _IDENT.finditer(rest)}
    rest = _IDENT.sub(" ", rest)
    out |= {("issue", "#" + m.group(1)) for m in _ISSUE.finditer(rest)}
    return out | {("word", w) for w in _WORD.findall(_ISSUE.sub(" ", rest).lower())}


def _rare(df: int, n: int, cls: str) -> bool:
    if cls == "word":
        return df <= max(RARE_WORD, int(n * RARE_WORD_SHARE))
    return df <= max(RARE_STRONG, int(n * RARE_STRONG_SHARE))


def _admit(reasons: list) -> bool:
    classes = Counter(c for c, _ in reasons)
    return bool(classes["path"] or classes["ident"] or (classes["issue"] and len(reasons) > 1)
                or classes["word"] >= MIN_WORDS)


class Later(Exception):
    """This call is out of time for slow work; what it did is kept, and the same call sent again goes on."""

    def __init__(self, stage: str, done: int = 0, of: int = 0):
        super().__init__(stage)
        self.stage, self.done, self.of = stage, done, of


class Slice:
    """How long one call may go on starting slow pieces of work (#440). No time at all means no limit."""

    def __init__(self, ms: int, now: Callable[[], float]):
        self.seconds, self.now, self.started = ms / 1000, now, None

    def over(self) -> bool:
        """Asked before each piece; never true before the first, so every call gets something done."""
        if self.seconds <= 0:
            return False
        if self.started is None:
            self.started = self.now()
            return False
        return self.now() - self.started >= self.seconds


EVERY = 64


def shortlisting(entries: Iterable[Entry], *, per_anchor: Optional[int] = None, kept: Optional[dict] = None):
    """shortlists, a piece at a time: gives (stage, done, of) after each piece and returns the lists. kept holds
    the marks of each text it has seen."""
    cap = PER_ANCHOR if per_anchor is None else per_anchor
    entries, marks = list(entries), {}
    for i, e in enumerate(entries):
        text = text_of(e)
        key = hashlib.sha256(text.encode("utf-8")).digest()
        found = None if kept is None else kept.get(key)
        if found is None:
            found = signals(text)
            if kept is not None:
                kept[key] = found
            yield "marks", i + 1, len(entries)
        marks[(e.kind, e.id)] = found
    n, posting = len(marks), defaultdict(list)
    for ref in sorted(marks):
        for mark in marks[ref]:
            if mark[1] not in OWN_WORDS:
                posting[mark].append(ref)
    shared: dict = defaultdict(lambda: defaultdict(list))
    for i, (mark, refs) in enumerate(posting.items()):
        if i % (EVERY * 16) == 0:
            yield "shared marks", i, len(posting)
        if len(refs) < 2 or not _rare(len(refs), n, mark[0]):
            continue
        for a in refs:
            for b in refs:
                if a != b:
                    shared[a][b].append(mark)
    out = {}
    for i, a in enumerate(sorted(shared)):
        if i % EVERY == 0:
            yield "ties", i, len(shared)
        ties = []
        for b, reasons in shared[a].items():
            if _admit(reasons):
                score = sum(WEIGHT[c] * math.log(1 + n / len(posting[(c, t)])) for c, t in reasons)
                ties.append(Tie(b, round(score, 4), tuple(sorted(reasons))))
        ties.sort(key=lambda t: (-t.score, t.ref))
        if ties:
            out[a] = ties[:cap]
    return out


def shortlists(entries: Iterable[Entry], *, per_anchor: Optional[int] = None, kept: Optional[dict] = None) -> dict:
    """Per entry, the entries it shares rare marks with, strongest first. No pair is read that shares none,
    and the store's own field and tool names are not marks."""
    work = shortlisting(entries, per_anchor=per_anchor, kept=kept)
    while True:
        try:
            next(work)
        except StopIteration as end:
            return end.value


def _stamp(e: Entry) -> Any:
    return e.created_at.isoformat() if hasattr(e.created_at, "isoformat") else str(e.created_at or "")


def survey(reads, *, project: str = "") -> dict:
    """Counts only: entries, relations, what has no tie, and which problems (errors, negatives) have no answer."""
    entries = corpus(reads, project=project)
    by_ref = {(e.kind, e.id): e for e in entries}
    tied, fixed, relations = set(), set(), 0
    for rel in reads.relations():
        a = (getattr(rel.source_type, "value", rel.source_type), rel.source_id)
        b = (getattr(rel.target_type, "value", rel.target_type), rel.target_id)
        if a in by_ref and b in by_ref:
            relations += 1
            tied |= {a, b}
            if rel.relation == "fixes":
                fixed.add(b)
    lists = shortlists(entries)
    facet = {k: policy_for(k).answer_facet for k in KINDS}
    problems = [e for e in entries if facet[e.kind]]
    own = {(e.kind, e.id) for e in problems if ((e.facets or {}).get(facet[e.kind]) or "").strip()}
    open_ = [e for e in problems if (e.kind, e.id) not in own and (e.kind, e.id) not in fixed]
    later = sum(1 for e in open_ if any(
        not facet[t.ref[0]] and _stamp(by_ref[t.ref]) >= _stamp(e) for t in lists.get((e.kind, e.id), [])))
    reasons = Counter(c for ties in lists.values() for t in ties for c in {c for c, _ in t.reasons})
    return {
        "project": project,
        "entries": {k: sum(1 for e in entries if e.kind == k) for k in KINDS},
        "relations": relations,
        "untied": {k: sum(1 for e in entries if e.kind == k and (e.kind, e.id) not in tied) for k in KINDS},
        "problems": {"total": len(problems), "own_answer": len(own), "fixes_link": len(fixed - own),
                   "open": len(open_), "open_with_later_candidate": later},
        "shortlist": {"per_anchor": PER_ANCHOR, "anchors_with_candidates": len(lists),
                      "pairs": sum(len(v) for v in lists.values()),
                      "by_reason": {c: reasons[c] for c in WEIGHT}},
    }


def format_survey(doc: dict) -> str:
    total = sum(doc["entries"].values())
    untied = sum(doc["untied"].values())
    err, short = doc["problems"], doc["shortlist"]
    lines = [f"Rumination survey{' for ' + doc['project'] if doc['project'] else ''}: "
             f"{total} live entries, {doc['relations']} relations",
             f"  with no tie: {untied} of {total} ("
             + ", ".join(f"{k} {doc['untied'][k]}/{doc['entries'][k]}" for k in KINDS) + ")",
             f"  problems with no answer: {err['open']} of {err['total']} "
             f"(own answer text {err['own_answer']}, fixes link {err['fixes_link']})",
             f"  of those, with a later entry on the shortlist: {err['open_with_later_candidate']}",
             f"  shortlist: {short['anchors_with_candidates']} entries have candidates, {short['pairs']} pairs "
             f"at {short['per_anchor']} per entry ("
             + ", ".join(f"{c} {short['by_reason'][c]}" for c in WEIGHT) + ")"]
    return "\n".join(lines)
