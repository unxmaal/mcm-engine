"""Corpus snapshot + census (issue #177, first artifact of the 4.0 program #176).

`snapshot` walks every entity type through the MCP `scroll_entries` tool over
HTTP (never a direct DB read, DECISION #1) and writes the rows into a local
SQLite in the core schema, so `migrate.py` can copy them into a rehearsal
Postgres. `census` reads such a store and reports what the corpus actually
contains, per table and column, so the unified model is designed from data.

The snapshot carries the TEXT fields `scroll_entries` renders (corpus._TEXT_FIELDS)
plus status/source_classification from the meta line, each entry checked
against the hash the server prints for it. It does not carry
project, kind, severity, importance, counters or timestamps, which the render
omits; the full-fidelity round-trip check lives inside the real migration (#179).
"""
from __future__ import annotations

import json
import re
import statistics
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable, Optional

from .backends import EntityType, ErrorRow, KnowledgeRow, NegativeRow, RuleRow
from .sanitize import is_polluted
from .tools.corpus import _TEXT_FIELDS, _content_hash

_HEAD_RE = re.compile(r"^#(\d+) \[(knowledge|negative|error|rule)\] (.*)$")
_META_RE = re.compile(r"^  hash=([0-9a-f]+)(.*)$")
_FOOT_RE = re.compile(
    r"^--- page: (\d+) (knowledge|negative|error|rule) entr(?:y|ies) \(cap \d+\)\. "
    r"next: scroll_entries\('(?:knowledge|negative|error|rule)', after_id=(\d+)\)[^\n]*$"
)
_MAX_LABELLINGS = 20000


class SnapshotError(RuntimeError):
    """The server's pages could not be turned back into the rows it holds."""


@dataclass
class ParsedEntry:
    etype: EntityType
    id: int
    fields: dict[str, str] = field(default_factory=dict)
    status: Optional[str] = None
    classification: Optional[str] = None
    verified: bool = False


def _split_footer(text: str) -> Optional[tuple[list[str], str, int, int]]:
    """(body lines, entity type, entry count, last id) from the page's LAST
    line, or None when the text is not a page."""
    i = text.rfind("\n--- page: ")
    if i < 0:
        return None
    m = _FOOT_RE.match(text[i + 1:].rstrip("\n"))
    if m is None:
        return None
    return text[:i].split("\n"), m.group(2), int(m.group(1)), int(m.group(3))


def _hash_of(etype: EntityType, fields: dict[str, str]) -> str:
    from types import SimpleNamespace
    names = _TEXT_FIELDS[etype]
    return _content_hash(SimpleNamespace(**{n: fields.get(n) for n in names}), names)


def _labellings(names: tuple[str, ...], cands: dict[str, list[int]], after: int = -1):
    """Every way to pick at most one label line per field, in field order."""
    if not names:
        yield {}
        return
    head, rest = names[0], names[1:]
    for pos in [p for p in cands.get(head, []) if p > after]:
        for tail in _labellings(rest, cands, pos):
            yield {head: pos, **tail}
    yield from _labellings(rest, cands, after)


def _parse_block(etype: EntityType, lines: list[str]) -> ParsedEntry:
    """One entry block (its separator line already removed). The body is text,
    so a body line can look like a field label; the entry's own hash picks the
    reading that reproduces the stored fields."""
    m = _HEAD_RE.match(lines[0])
    entry = ParsedEntry(etype=etype, id=int(m.group(1)))
    names = _TEXT_FIELDS[etype]
    metas = [k for k in range(1, len(lines)) if _META_RE.match(lines[k])]
    tried = 0
    for meta in metas:
        mm = _META_RE.match(lines[meta])
        want = mm.group(1)
        headline = "\n".join([m.group(3)] + lines[1:meta])
        rest = lines[meta + 1:]
        cands = {n: [k for k, line in enumerate(rest) if line.startswith(f"  {n}: ")]
                 for n in names[1:]}
        for pick in _labellings(names[1:], cands):
            tried += 1
            if tried > _MAX_LABELLINGS:
                break
            order = sorted(pick.items(), key=lambda kv: kv[1])
            if order and order[0][1] != 0:
                continue  # text before the first label belongs to no field
            if not order and rest:
                continue
            fields = {names[0]: headline} if headline else {}
            for n_i, (name, pos) in enumerate(order):
                end = order[n_i + 1][1] if n_i + 1 < len(order) else len(rest)
                fields[name] = "\n".join([rest[pos][len(f"  {name}: "):]] + rest[pos + 1:end])
            if _hash_of(etype, fields) == want:
                entry.fields, entry.verified = fields, True
                for part in mm.group(2).split(" | "):
                    part = part.strip()
                    if part.startswith("status="):
                        entry.status = part[len("status="):]
                    elif part.startswith("class="):
                        entry.classification = part[len("class="):]
                return entry
    return entry


def _blocks(etype: EntityType, lines: list[str], after: int) -> list[list[str]]:
    """Split page lines into entry blocks at head lines of this type with a
    rising id. Each block ends with the one blank separator line; drop it."""
    starts: list[int] = []
    last = after
    for k, line in enumerate(lines):
        m = _HEAD_RE.match(line)
        if m and m.group(2) == etype.value and int(m.group(1)) > last:
            starts.append(k)
            last = int(m.group(1))
    out = []
    for n_i, k in enumerate(starts):
        block = lines[k: starts[n_i + 1] if n_i + 1 < len(starts) else len(lines)]
        if block and block[-1] == "":
            block = block[:-1]
        out.append(block)
    return out


def parse_scroll_page(text: str, etype: Optional[EntityType] = None,
                      after: int = 0) -> list[ParsedEntry]:
    """Parse the text `scroll_entries` renders back into entries. An entry is
    ``verified`` when its fields reproduce the hash on its meta line."""
    page = _split_footer(text)
    if page is None:
        return []
    lines, kind, _n, _last = page
    et = etype or EntityType(kind)
    return [_parse_block(et, b) for b in _blocks(et, lines, after)]


def _page(call_tool, et: EntityType, after: int, limit: int):
    text = call_tool("scroll_entries", {
        "entity_type": et.value, "after_id": after, "limit": limit})
    if text.startswith(f"No {et.value} entries with id > "):
        return None
    page = _split_footer(text)
    if page is None or page[1] != et.value:
        raise SnapshotError(
            f"scroll_entries({et.value!r}, after_id={after}) did not return a page: "
            f"{text[:300]!r}")
    return page


def _one_by_one(call_tool, et: EntityType, after: int, last_id: int) -> list[ParsedEntry]:
    """Re-read a page one entry at a time: with one entry per page the first
    line is the only head line, so nothing in a body can be taken for one."""
    out: list[ParsedEntry] = []
    cur = after
    while cur < last_id:
        page = _page(call_tool, et, cur, 1)
        if page is None:
            break
        lines, _kind, n, page_last = page
        if lines and lines[-1] == "":
            lines = lines[:-1]
        head = _HEAD_RE.match(lines[0]) if lines else None
        if n != 1 or head is None or int(head.group(1)) != page_last:
            raise SnapshotError(f"{et.value} after id {cur}: a one-entry page did not parse")
        entry = _parse_block(et, lines)
        if not entry.verified:
            raise SnapshotError(
                f"{et.value} #{entry.id}: no reading of the page reproduces its hash")
        out.append(entry)
        cur = entry.id
    return out


def _row_from_parsed(e: ParsedEntry):
    f = e.fields
    if e.etype is EntityType.KNOWLEDGE:
        return KnowledgeRow(
            id=e.id, topic=f.get("topic", ""), summary=f.get("summary", ""),
            detail=f.get("detail") or None, tags=f.get("tags") or None,
            rationale=f.get("rationale") or None,
            alternatives=f.get("alternatives") or None,
            status=e.status or "active",
            source_classification=e.classification,
        )
    if e.etype is EntityType.NEGATIVE:
        return NegativeRow(
            id=e.id, category=f.get("category", ""),
            what_failed=f.get("what_failed", ""),
            why_failed=f.get("why_failed") or None,
            correct_approach=f.get("correct_approach") or None,
            source_classification=e.classification,
        )
    if e.etype is EntityType.ERROR:
        return ErrorRow(
            id=e.id, pattern=f.get("pattern", ""), context=f.get("context") or None,
            root_cause=f.get("root_cause") or None, fix=f.get("fix") or None,
            tags=f.get("tags") or None, source_classification=e.classification,
        )
    return RuleRow(
        id=e.id, title=f.get("title", ""), keywords=f.get("keywords", "") or "",
        description=f.get("description") or None, content=f.get("content") or None,
        category=f.get("category") or None, status=e.status or "active",
        source_classification=e.classification,
    )


@dataclass
class SnapshotReport:
    counts: dict[str, int] = field(default_factory=dict)
    pages: int = 0

    def as_dict(self) -> dict:
        return {"counts": self.counts, "pages": self.pages,
                "not_carried": ["project", "kind", "severity", "importance", "scope",
                                "pinned", "hit_count", "created_at", "refs_json",
                                "file_path", "archived", "superseded_by", "valid_until"]}


def snapshot(
    call_tool: Callable[[str, dict], str],
    out_path: str | Path,
    *,
    page: int = 100,
) -> SnapshotReport:
    """Walk scroll_entries for every entity type via `call_tool(name, args)`
    and write the rows (ids preserved) into a fresh SQLite at `out_path`."""
    from .adapters.sqlite.storage import SqliteStorage

    out = Path(out_path)
    if out.exists():
        raise FileExistsError(f"{out} exists; refusing to overwrite a snapshot")
    storage = SqliteStorage(db_path=str(out))
    storage.ensure_schema()
    report = SnapshotReport()
    page_size = page
    inserters = {
        EntityType.KNOWLEDGE: storage.insert_knowledge,
        EntityType.NEGATIVE: storage.insert_negative,
        EntityType.ERROR: storage.insert_error,
        EntityType.RULE: storage.insert_rule,
    }
    for et in (EntityType.KNOWLEDGE, EntityType.NEGATIVE, EntityType.ERROR, EntityType.RULE):
        after = 0
        n = 0
        while True:
            page = _page(call_tool, et, after, page_size)
            report.pages += 1
            if page is None:
                break
            lines, _kind, count, last_id = page
            entries = [_parse_block(et, b) for b in _blocks(et, lines, after)]
            if (len(entries) != count or entries[-1].id != last_id
                    or not all(e.verified for e in entries)):
                entries = _one_by_one(call_tool, et, after, last_id)
            for e in entries:
                inserters[et](_row_from_parsed(e))
                n += 1
            after = last_id
        report.counts[et.value] = n
    try:
        storage.bump_sequences()
    except Exception:
        pass
    return report


# --- census -----------------------------------------------------------------

def _pct(values: list[int], p: float) -> int:
    if not values:
        return 0
    s = sorted(values)
    k = max(0, min(len(s) - 1, int(round(p * (len(s) - 1)))))
    return s[k]


def _polluted(et: EntityType, row) -> bool:
    if et is EntityType.KNOWLEDGE:
        return is_polluted(row.summary) or is_polluted(getattr(row, "detail", None))
    if et is EntityType.NEGATIVE:
        return is_polluted(row.what_failed)
    if et is EntityType.ERROR:
        return is_polluted(row.pattern)
    return is_polluted(getattr(row, "content", None))


def _fits(et: EntityType, row) -> bool:
    """Lossless-fit against the 4.0 projection: a non-empty title and at least
    one of summary/body non-empty, and no serialized blob trapped in the
    headline (a trapped blob means sibling data lives in the wrong column)."""
    fields = _TEXT_FIELDS[et]
    title = getattr(row, fields[0], None)
    rest = [getattr(row, f, None) for f in fields[1:]]
    return bool(title and str(title).strip()) and any(rest) and not _polluted(et, row)


def census(storage, etypes: Iterable[EntityType] = tuple(EntityType)) -> dict:
    """Per table: row count, per-column null rate and length percentiles,
    pollution rate, and the ids that fail the lossless-fit check."""
    report: dict = {"tables": {}}
    for et in etypes:
        fields = _TEXT_FIELDS[et]
        rows = list(storage.iter_entries(et))
        cols: dict[str, dict] = {}
        for f in fields:
            vals = [getattr(r, f, None) for r in rows]
            lens = [len(str(v)) for v in vals if v]
            cols[f] = {
                "null_rate": round(sum(1 for v in vals if not v) / len(vals), 3) if vals else 0.0,
                "len_p50": _pct(lens, 0.5),
                "len_p90": _pct(lens, 0.9),
                "len_max": max(lens) if lens else 0,
                "len_mean": round(statistics.fmean(lens), 1) if lens else 0.0,
            }
        polluted = [r.id for r in rows if _polluted(et, r)]
        unfit = [r.id for r in rows if not _fits(et, r)]
        report["tables"][et.value] = {
            "rows": len(rows),
            "columns": cols,
            "polluted": {"count": len(polluted), "ids": polluted[:100]},
            "unfit": {"count": len(unfit), "ids": unfit[:100]},
        }
    report["total_rows"] = sum(t["rows"] for t in report["tables"].values())
    report["total_unfit"] = sum(t["unfit"]["count"] for t in report["tables"].values())
    return report


def format_census(report: dict) -> str:
    return json.dumps(report, indent=2, sort_keys=True)
