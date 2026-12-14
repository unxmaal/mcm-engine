"""One event shape for every client. opencode names its shell tool `shell`
and its file path `path` (2.x) or `filePath` (1.x); the hooks read Claude
Code's names."""
from __future__ import annotations

from typing import Any

TOOL_ALIASES = {"shell": "bash", "patch": "apply_patch"}
INPUT_KEY_ALIASES = {"filePath": "file_path"}


def canonical_tool(tool_name: str) -> str:
    return TOOL_ALIASES.get((tool_name or "").lower(), tool_name)


def normalize_event(event: dict[str, Any]) -> dict[str, Any]:
    """Rename an aliased tool and its argument keys in place; return the event."""
    name = event.get("tool_name")
    if isinstance(name, str):
        event["tool_name"] = canonical_tool(name)
    ti = event.get("tool_input")
    if isinstance(ti, dict):
        for theirs, ours in INPUT_KEY_ALIASES.items():
            if theirs in ti and ours not in ti:
                ti[ours] = ti[theirs]
    return event
