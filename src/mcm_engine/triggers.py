"""Hook rows carried in a rule's text as fenced ``mcm-trigger`` blocks (#300)."""
from __future__ import annotations

import json
import re
from typing import Iterable, Optional

FENCE_NAME = "mcm-trigger"
VERSION = 1
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")


def _blocks(text: str) -> list[str]:
    """The body of each mcm-trigger block that is not inside another fence."""
    out: list[str] = []
    mark, info, body = "", "", []
    for line in text.split("\n"):  # not splitlines: U+2028 inside a JSON string is not a line end
        line = line.rstrip("\r")
        m = _FENCE.match(line)
        if not mark:
            if m and not (m.group(1)[0] == "`" and "`" in m.group(2)):
                mark, info, body = m.group(1), m.group(2).strip(), []
        elif m and m.group(1)[0] == mark[0] and len(m.group(1)) >= len(mark) and not m.group(2).strip():
            if info.split(" ")[0] == FENCE_NAME:
                out.append("\n".join(body))
            mark = ""
        else:
            body.append(line)
    return out


def _tables(obj: dict) -> Optional[dict]:
    """The programs and define tables of a block that holds only those."""
    found = {k: obj[k] for k in ("programs", "define") if k in obj}
    if "action" in obj or not found or not all(isinstance(v, dict) for v in found.values()):
        return None
    return found


def extract(content: Optional[str], rule_id: int) -> dict:
    """The rows, programs and named conditions in one rule's text; only their shape is checked."""
    rows: list[dict] = []
    out: dict = {"rows": rows, "programs": {}, "define": {}}
    for raw in _blocks(content or ""):
        try:
            obj = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(obj, dict):
            continue
        if isinstance(obj.get("action"), str) and isinstance(obj.get("when"), dict):
            rows.append(obj)
            continue
        for key, table in (_tables(obj) or {}).items():
            out[key].update(table)
    for n, row in enumerate(rows, 1):
        if not (isinstance(row.get("id"), str) and row["id"]):
            row["id"] = f"kb-{rule_id}" if len(rows) == 1 else f"kb-{rule_id}-{n}"
        row["kb"] = f"RULE #{rule_id}"
    return out


def document(rules: Iterable[tuple[int, Optional[str]]]) -> dict:
    """What the hook fetches: every rule's rows, lowest rule id first; a later rule wins a table key."""
    doc: dict = {"version": VERSION, "rows": [], "programs": {}, "define": {}}
    for rule_id, content in sorted(rules, key=lambda r: r[0]):
        got = extract(content, rule_id)
        doc["rows"].extend(got["rows"])
        doc["programs"].update(got["programs"])
        doc["define"].update(got["define"])
    return doc
