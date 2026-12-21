"""CI scripts end no pipe in a reader that stops early: under pipefail the writer dies with exit 141 (#456)."""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
EARLY = re.compile(r"\|\s*(head(\s|$)|grep\s+(-\w+\s+)*-\w*[qm]|sed\s+(-n\s+)?'?\d*q)")


def _sites(text: str) -> list[int]:
    return [n for n, line in enumerate(text.splitlines(), 1) if EARLY.search(line)]


def test_the_scan_sees_a_pipe_into_head_and_not_a_plain_head():
    assert _sites("x=$(printf a | grep a | head -1)\nhead -1 file\n") == [1]


def test_the_scan_sees_each_early_reader_and_not_one_that_reads_to_the_end():
    early = ["a | grep -q x", "a | grep -qi x", "a | grep -E -q x", "a | grep -m1 x", "a | grep -m 1 x", "a | sed q", "a | sed -n '3q'"]
    whole = ["a | grep -c x >/dev/null", "a | grep -ci x", "grep -q x file", "a | sed 's/q/r/'", "a | awk '!seen'"]
    assert _sites("\n".join(early)) == list(range(1, len(early) + 1))
    assert _sites("\n".join(whole)) == []


def test_no_ci_file_pipes_into_head():
    found = {}
    for path in sorted((ROOT / ".github").rglob("*")):
        if path.suffix in (".yml", ".yaml", ".sh"):
            lines = _sites(path.read_text(encoding="utf-8"))
            if lines:
                found[str(path.relative_to(ROOT))] = lines
    assert found == {}
