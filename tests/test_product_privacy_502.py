"""#502: product code under hook/ and src/ names no private project, owner label, entry number in a rule row, or "owner rule"."""
from __future__ import annotations

import re
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
ROOTS = ("hook", "src")
SKIP_DIRS = {"__pycache__", "testdata", ".git"}
LABEL = re.compile(r"\bcom\.unxmaal\.\w+")
ENTRY = re.compile(r"\b(?:RULE|NEGATIVE|KNOWLEDGE) #\d+")
PHRASE = re.compile(r"owner[ -]rule", re.I)
ROW_FILES = (".json",)


def private_names(root: Path) -> list[str]:
    """Names in an untracked .privacy-names file at the root or the main checkout, one a line."""
    out: list[str] = []
    places = [root]
    try:
        common = subprocess.run(["git", "-C", str(root), "rev-parse", "--git-common-dir"], capture_output=True,
                                text=True, timeout=30).stdout.strip()
        if common:
            places.append((root / common).resolve().parent)
    except (OSError, subprocess.SubprocessError):
        pass
    for place in places:
        f = place / ".privacy-names"
        if f.is_file():
            out += [ln.strip() for ln in f.read_text(encoding="utf-8").splitlines()
                    if ln.strip() and not ln.startswith("#")]
    return sorted(set(out))


def product_files(root: Path):
    for top in ROOTS:
        base = root / top
        if not base.is_dir():
            continue
        for p in sorted(base.rglob("*")):
            rel = p.relative_to(root).parts
            if (not p.is_file() or SKIP_DIRS & set(rel) or p.name.endswith("_test.go")
                    or p.suffix in {".pyc", ".exe", ".so", ".bin"}):
                continue
            yield p


def scan(root: Path, names=()) -> list[str]:
    found: list[str] = []
    name_re = re.compile(r"\b(?:%s)\b" % "|".join(map(re.escape, names)), re.I) if names else None
    for p in product_files(root):
        try:
            text = p.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        rel = p.relative_to(root).as_posix()
        for n, line in enumerate(text.splitlines(), 1):
            if LABEL.search(line):
                found.append(f"{rel}:{n}: a reverse-DNS label of the owner's")
            if PHRASE.search(line):
                found.append(f"{rel}:{n}: the phrase 'owner rule'")
            if p.suffix in ROW_FILES and ENTRY.search(line):
                found.append(f"{rel}:{n}: a knowledge-base entry reference in a rule row")
            if name_re and name_re.search(line):
                found.append(f"{rel}:{n}: a private project name")
    return found


def test_the_product_tree_is_clean():
    assert scan(REPO, private_names(REPO)) == []


def test_a_planted_tree_trips_every_check(tmp_path):
    (tmp_path / "hook").mkdir()
    (tmp_path / "src").mkdir()
    (tmp_path / "hook" / "rules.json").write_text(
        '{"rules": [{"id": "a", "kb": "RULE #906"},\n {"id": "b", "kb": "owner rule"},\n'
        ' {"id": "c", "reason": "a com.' + 'unxmaal.localharness unit"}]}\n', encoding="utf-8")
    (tmp_path / "src" / "table.py").write_text("# the Frobnitz project keeps this\n", encoding="utf-8")
    got = scan(tmp_path, ["frobnitz"])
    kinds = {g.split(": ", 1)[1] for g in got}
    assert kinds == {"a knowledge-base entry reference in a rule row", "the phrase 'owner rule'",
                     "a reverse-DNS label of the owner's", "a private project name"}, got
    assert len(got) == 4


def test_an_innocent_tree_passes_and_a_test_file_or_a_prose_entry_mention_is_not_product_code(tmp_path):
    (tmp_path / "hook").mkdir()
    (tmp_path / "src").mkdir()
    (tmp_path / "hook" / "rules.json").write_text('{"rules": [{"id": "a", "reason": "stage the files by name"}]}\n',
                                                  encoding="utf-8")
    (tmp_path / "hook" / "x_test.go").write_text('// RULE #1 com.' + 'unxmaal.x owner rule\n', encoding="utf-8")
    (tmp_path / "hook" / "lessons.go").write_text("// lessons look like [RULE #12] title\n", encoding="utf-8")
    (tmp_path / "src" / "ok.py").write_text("x = 'git add -A'\n", encoding="utf-8")
    assert scan(tmp_path, ["frobnitz"]) == []


def test_the_names_file_is_read_from_the_root_and_comments_are_skipped(tmp_path):
    (tmp_path / ".privacy-names").write_text("# names\nfrobnitz\n\nquux\n", encoding="utf-8")
    assert private_names(tmp_path) == ["frobnitz", "quux"]
