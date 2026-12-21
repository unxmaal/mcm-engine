"""Admin plane service logic (issue #64, Phase 3) — pure, no HTTP.

Request-independent functions over a ``StorageBackend`` so the logic is
unit-testable without a socket. The HTTP layer in ``app.py`` is a thin shell
over these.
"""
from __future__ import annotations

import ipaddress
import re
from datetime import datetime
from typing import Any, Iterable, Optional

from .. import hierarchy
from ..backends import EntityType, RuleRow
from ..identity import LOCAL_NAMES


#: The header a write must carry. A page on another site cannot add it without a preflight, which is never answered.
MARK = "x-mcm-admin"
MAX_BODY = 65536
READ_TIMEOUT = 10.0
_HOST_NAME = re.compile(r"([a-z0-9](?:[a-z0-9._-]*[a-z0-9])?)(?::([0-9]{1,5}))?", re.I)
_HOST_V6 = re.compile(r"\[([0-9a-f:]+)\](?::([0-9]{1,5}))?", re.I)
PAGE_HEADERS = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff", "X-Frame-Options": "DENY",
                "Content-Security-Policy": "frame-ancestors 'none'", "Referrer-Policy": "no-referrer"}


def truthy(v: str) -> bool:
    return v.strip().lower() in ("1", "true", "yes", "on")


def importance_of(body: dict) -> Any:
    """A numeric string from a form field becomes a number; anything else is left for the storage layer to refuse."""
    importance = body.get("importance")
    if isinstance(importance, str):
        try:
            return parse_number("importance", importance.strip(), default=importance)
        except BadParam:
            pass
    return importance


def parse_host(value: str) -> Optional[tuple]:
    """(name, port or None) from exactly `host`, `host:port`, `[v6]` or `[v6]:port`; None for anything else."""
    value = value or ""
    if not value.isascii() or not value.isprintable() or " " in value:
        return None
    m = _HOST_V6.fullmatch(value) or _HOST_NAME.fullmatch(value)
    if not m:
        return None
    name, port = m.group(1).lower(), m.group(2)
    if port is not None and not 0 < int(port) < 65536:
        return None
    if value.startswith("["):
        try:
            name = str(ipaddress.IPv6Address(name))
        except ValueError:
            return None
    return name, (int(port) if port is not None else None)


def allowed_names(hosts: Iterable[str]) -> frozenset:
    """(name, port or None) for each name an operator listed; an entry without a port matches any port."""
    out = set()
    for h in hosts:
        text = (h or "").strip().lower()
        try:
            out.add((str(ipaddress.ip_address(text)), None))
            continue
        except ValueError:
            pass
        got = parse_host(text)
        if got:
            out.add(got)
    return frozenset(out)


def host_refusal(headers: Any, allowed: Iterable[str] = LOCAL_NAMES) -> str:
    """Why a request is refused for its Host (DNS rebinding): not a name in ``allowed``, or not the port an entry names."""
    got = parse_host(headers.get("host", ""))
    names = allowed_names(allowed)
    if got and ((got[0], None) in names or (got in names and got[1] is not None)):
        return ""
    return "this admin UI is served for the names its operator gave it only; open it by one of them"


def write_refusal(headers: Any) -> str:
    """Why a state-changing request is refused, or nothing (#482). ``headers`` has lower-case names."""
    if headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
        return "a change is sent as application/json"
    if headers.get(MARK) != "1":
        return "a change carries the X-Mcm-Admin header, which the admin page sets"
    origin, host = headers.get("origin"), headers.get("host", "")
    if origin is not None and (not host or origin.lower() not in (f"http://{host.lower()}", f"https://{host.lower()}")):
        return "a change comes from the admin page itself, not from another site"
    return ""


class BadParam(ValueError):
    """A request number that is not one; the message names it."""


NUMBER_DIGITS = 9


def parse_number(name: str, raw: Optional[str], *, low: int = 0, high: int = 10**9, default: Any = None) -> Any:
    """A number from a request: ASCII digits only, at most NUMBER_DIGITS of them, clamped to low..high; empty is ``default``."""
    if raw is None or raw == "":
        return default
    if not (raw.isascii() and raw.isdigit()) or len(raw) > NUMBER_DIGITS:
        raise BadParam(f"{name} is a whole number of at most {NUMBER_DIGITS} digits")
    return max(low, min(high, int(raw)))


def _vocab() -> dict:
    return {
        "scopes": list(hierarchy.SCOPES),
        "kinds": list(hierarchy.KINDS),
        "importance_min": hierarchy.IMPORTANCE_MIN,
        "importance_max": hierarchy.IMPORTANCE_MAX,
    }


def _iso(v: Any) -> Optional[str]:
    if isinstance(v, datetime):
        return v.isoformat()
    if isinstance(v, str):
        return v
    return None


def serialize_rule(r: RuleRow) -> dict:
    """A JSON-safe view of a rule: the hierarchy axes the admin tunes plus the
    derived signals (hits/reinforcement/correctness) that inform the tuning."""
    return {
        "id": r.id,
        "title": r.title,
        "category": r.category,
        "importance": r.importance,
        "scope": r.scope,
        "kind": r.kind,
        "status": r.status,
        "hit_count": r.hit_count,
        "reinforcement_count": r.reinforcement_count,
        "correct_count": r.correct_count,
        "incorrect_count": r.incorrect_count,
        "pinned": bool(r.pinned),
        "archived": bool(r.archived),
        "file_path": r.file_path,
        "updated_by": r.updated_by,
        "updated_at": _iso(r.updated_at),
    }


def rules_payload(
    storage, *, include_archived: bool = False, min_importance: int = 0,
    limit: Optional[int] = None,
) -> dict:
    """Full rules listing for the grid, importance-first, plus the vocab so the
    frontend builds its dropdowns from the server (one source of allowed
    values) and the ``store`` identity so the admin can see which KB is live."""
    rows = storage.list_rules(
        include_archived=include_archived,
        min_importance=min_importance,
        limit=limit,
    )
    return {
        "store": str(getattr(storage, "identity", "") or ""),
        "count": len(rows),
        "vocab": _vocab(),
        "rules": [serialize_rule(r) for r in rows],
    }


def _node(r: RuleRow) -> dict:
    return {
        "id": r.id,
        "title": r.title,
        "category": r.category,
        "importance": r.importance,
        "scope": r.scope,
        "kind": r.kind,
        "status": r.status,
        "hit_count": r.hit_count,
        "reinforcement_count": r.reinforcement_count,
        "archived": bool(r.archived),
    }


def graph_payload(storage, *, include_archived: bool = False) -> dict:
    """Structure view (issue #64, Phase 3 Display 2): rules as nodes, and the
    rule<->rule rows of the relations table as edges. Only edges whose BOTH
    endpoints are rules present in the node set are included, so no edge dangles
    to a knowledge/error entity or an excluded (archived) rule."""
    rows = storage.list_rules(include_archived=include_archived)
    ids = {r.id for r in rows}
    edges: list[dict] = []
    for rel in storage.iter_relations():
        if (
            rel.source_type == EntityType.RULE
            and rel.target_type == EntityType.RULE
            and rel.source_id in ids
            and rel.target_id in ids
        ):
            edges.append({
                "source": rel.source_id,
                "target": rel.target_id,
                "relation": rel.relation,
                "note": rel.note,
            })
    return {
        "store": str(getattr(storage, "identity", "") or ""),
        "count": len(rows),
        "vocab": _vocab(),
        "nodes": [_node(r) for r in rows],
        "edges": edges,
    }


def apply_metadata(
    storage, rule_id: int, *,
    importance: Optional[int] = None,
    scope: Optional[str] = None,
    kind: Optional[str] = None,
    category: Optional[str] = None,
    actor: str = "admin-ui",
) -> tuple[int, dict]:
    """Apply a tuning edit through the shared write path. Returns an
    ``(http_status, body)`` pair: 200 with the updated rule, 400 with the
    validation error, or 404 if the rule is absent. Never raises on bad input —
    the vocab rejection becomes a 400 the UI can surface inline."""
    try:
        updated = storage.set_rule_metadata(
            rule_id,
            importance=importance,
            scope=scope,
            kind=kind,
            category=category,
            actor=actor,
        )
    except ValueError as e:
        return 400, {"error": str(e)}
    if updated is None:
        return 404, {"error": f"rule not found: #{rule_id}"}
    return 200, {"rule": serialize_rule(updated)}
