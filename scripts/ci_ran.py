#!/usr/bin/env python3
"""Fail unless each named Go test passed in a `go test -json` log. A skip is not a pass (#404).

    python scripts/ci_ran.py go.json TestOne TestTwo
"""
from __future__ import annotations

import json
import sys


def main(argv: list[str]) -> int:
    if len(argv) < 3:
        print(__doc__, file=sys.stderr)
        return 2
    last: dict[str, str] = {}
    said: dict[str, list[str]] = {}
    other: list[str] = []
    with open(argv[1], encoding="utf-8", errors="replace") as log:
        for line in log:
            try:
                event = json.loads(line)
                test, action = event.get("Test"), event["Action"]
            except (ValueError, KeyError, AttributeError, TypeError):
                other.append(line.rstrip("\n"))
                continue
            if test is None:
                if action == "output":
                    other.append(str(event.get("Output", "")).rstrip("\n"))
            elif action == "output":
                said.setdefault(test, []).append(str(event.get("Output", "")).rstrip("\n"))
            elif action in ("pass", "fail", "skip"):
                last[test] = action
    bad = 0
    for name in argv[2:]:
        print("\n".join(said.get(name, [])))
        if last.get(name) != "pass":
            bad += 1
            print(f"{name} did not pass here: {last.get(name, 'it never ran')}", file=sys.stderr)
    if bad or any(v == "fail" for v in last.values()):
        print("\n".join(other))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
