"""Relevance labels from transcripts (#168): a `search` followed by `get_entry`
on a hit that search listed says the hit was worth opening for that query."""
from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Iterable, TextIO
from ..jsonl import lines as jsonl_lines

_HEADLINE = re.compile(r"^\[(RULE|ERROR|NEGATIVE|KNOWLEDGE)(?:/\w+)? #(\d+)\]", re.M)
LOOKBACK = 5


@dataclass(frozen=True)
class Label:
    query: str
    scope: str
    clicked: tuple[tuple[str, int], ...]
    session: str
    ts: str


def _text(content) -> str:
    if isinstance(content, list):
        return " ".join(b.get("text", "") for b in content if isinstance(b, dict))
    return content if isinstance(content, str) else ""


def _unwrap(text: str) -> str:
    """The server answers `{"result": "..."}`; the hits are inside."""
    if text.lstrip().startswith("{"):
        try:
            inner = json.loads(text).get("result")
            return inner if isinstance(inner, str) else text
        except (json.JSONDecodeError, AttributeError):
            pass
    return text


def _key(inp: dict):
    kind = inp.get("entity_type") or inp.get("entry_type") or inp.get("type")
    eid = inp.get("entry_id") or inp.get("entity_id") or inp.get("id")
    try:
        return str(kind).lower(), int(eid)
    except (TypeError, ValueError):
        return None


def _session(path: Path) -> list[Label]:
    uses: dict[str, tuple[str, dict, str, str]] = {}
    results: dict[str, str] = {}
    with open(path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            if "tool_use" not in line and "tool_result" not in line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            msg = rec.get("message") if isinstance(rec, dict) else None
            content = msg.get("content") if isinstance(msg, dict) else None
            if not isinstance(content, list):
                continue
            for b in content:
                if not isinstance(b, dict):
                    continue
                name = str(b.get("name") or "")
                tool = re.split(r"__|_", name)[-1] if "mcm" in name else ""
                if b.get("type") == "tool_use" and name.endswith(("search", "get_entry")) and tool:
                    inp = b.get("input") if isinstance(b.get("input"), dict) else {}
                    uses[b.get("id")] = (name, inp, str(rec.get("sessionId") or path.stem),
                                         str(rec.get("timestamp") or ""))
                elif b.get("type") == "tool_result" and b.get("tool_use_id") in uses:
                    results[b["tool_use_id"]] = _unwrap(_text(b.get("content")))
    recent: list[dict] = []
    for tid, (name, inp, session, ts) in uses.items():
        if name.endswith("search"):
            shown = {(k.lower(), int(i)) for k, i in _HEADLINE.findall(results.get(tid, ""))}
            recent.append({"query": str(inp.get("query") or ""), "scope": str(inp.get("scope") or "all"),
                           "shown": shown, "clicked": [], "session": session, "ts": ts})
            continue
        key = _key(inp)
        for s in reversed(recent[-LOOKBACK:]):
            if key in s["shown"]:
                if key not in s["clicked"]:
                    s["clicked"].append(key)
                break
    return [Label(s["query"], s["scope"], tuple(s["clicked"]), s["session"], s["ts"])
            for s in recent if s["clicked"] and s["query"]]


def mine(paths: Iterable[str | Path]) -> list[Label]:
    """Labels from transcript files, in file order. A label repeated across
    files (a resumed session) counts once; an unreadable file is skipped."""
    out: list[Label] = []
    seen: set = set()
    for p in paths:
        try:
            labels = _session(Path(p))
        except OSError:
            continue
        for lab in labels:
            k = (lab.query, lab.scope, lab.clicked, lab.session)
            if k not in seen:
                seen.add(k)
                out.append(lab)
    return out


def dump(labels: Iterable[Label], fh: TextIO) -> None:
    for lab in labels:
        fh.write(json.dumps(asdict(lab)) + "\n")


def load(path: str | Path) -> list[Label]:
    out = []
    for line in jsonl_lines(Path(path).read_text(encoding="utf-8")):
        if line.strip():
            d = json.loads(line)
            out.append(Label(d["query"], d["scope"], tuple((k, int(i)) for k, i in d["clicked"]),
                             d.get("session", ""), d.get("ts", "")))
    return out
