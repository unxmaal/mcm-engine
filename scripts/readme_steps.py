#!/usr/bin/env python3
"""Print the commands the README gives under a step name, so they can be run as they are written (#455).

    python scripts/readme_steps.py quickstart-server quickstart-pair | sh -eu
    python scripts/readme_steps.py --list
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

README = Path(__file__).resolve().parents[1] / "README.md"
BLOCK = re.compile(r"<!-- steps: ([a-z0-9-]+) -->\n```([a-z]*)\n(.*?)\n```\n", re.S)


def blocks(text: str | None = None) -> dict[str, tuple[str, str]]:
    """Every named block: its language and its text. A name used twice is an error, not a merge."""
    found: dict[str, tuple[str, str]] = {}
    for name, lang, body in BLOCK.findall(README.read_text(encoding="utf-8") if text is None else text):
        if name in found:
            raise ValueError(f"the step {name} is in the README twice")
        found[name] = (lang, body)
    return found


def steps(*names: str) -> str:
    have = blocks()
    missing = [n for n in names if n not in have]
    if missing:
        raise KeyError(f"no step named {missing[0]} in the README; there are: {', '.join(sorted(have))}")
    return "\n".join(have[n][1] for n in names) + "\n"


def main(argv: list[str]) -> int:
    if argv == ["--list"] or not argv:
        print("\n".join(sorted(blocks())))
        return 0
    try:
        sys.stdout.write(steps(*argv))
    except (KeyError, ValueError) as e:
        print(f"readme_steps: {e.args[0]}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
