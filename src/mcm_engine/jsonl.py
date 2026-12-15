"""Split JSON-lines text into records (#311)."""
from __future__ import annotations


def lines(text: str) -> list[str]:
    """Non-blank records split on \\n only; str.splitlines() also cuts inside strings."""
    return [s for s in (part.strip(" \t\r") for part in text.split("\n")) if s]
