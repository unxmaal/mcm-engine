"""CI scripts take a first line without a pipe into head, which fails under pipefail with exit 141 (#456)."""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
EARLY = re.compile(r"\|\s*head(\s|$)")


def _sites(text: str) -> list[int]:
    return [n for n, line in enumerate(text.splitlines(), 1) if EARLY.search(line)]


def test_the_scan_sees_a_pipe_into_head_and_not_a_plain_head():
    assert _sites("x=$(printf a | grep a | head -1)\nhead -1 file\n") == [1]


def test_no_ci_file_pipes_into_head():
    found = {}
    for path in sorted((ROOT / ".github").rglob("*")):
        if path.suffix in (".yml", ".yaml", ".sh"):
            lines = _sites(path.read_text(encoding="utf-8"))
            if lines:
                found[str(path.relative_to(ROOT))] = lines
    assert found == {}
