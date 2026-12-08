"""Regression guard on kind dispatch sites (issue #178, 4.0 program #176).

The four-way entity split forks the code wherever it branches on kind. The
unified-entries work must MOVE these numbers: each step lowers the pins as it
collapses a fork, and a new fork outside the policy module fails here, the
way test_seam_inventory.py pins SQL sites.

Counted from the syntax tree (#246), so every spelling is seen: `is`, `is
not`, `==`, `!=`, `in`, `not in` against an EntityType member; a dict keyed by
kind; a comparison with a kind string.
"""
from __future__ import annotations

import ast
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src" / "mcm_engine"

# The only module allowed to branch on kind. Not counted.
POLICY_MODULES = frozenset({"policies.py"})

KINDS = frozenset({"knowledge", "negative", "error", "rule"})


def _is_et(n) -> bool:
    return (isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name)
            and n.value.id == "EntityType")


def _has_et(n) -> bool:
    return _is_et(n) or (isinstance(n, (ast.Tuple, ast.Set, ast.List))
                         and any(_is_et(e) for e in n.elts))


def _kind_text(n) -> bool:
    if isinstance(n, ast.Constant):
        return n.value in KINDS
    return (isinstance(n, (ast.Tuple, ast.Set, ast.List)) and bool(n.elts)
            and all(isinstance(e, ast.Constant) and e.value in KINDS for e in n.elts))


def sites(source: str) -> tuple[int, int, int]:
    """(compare, table, text) kind forks in one module:
    compare: any comparison with an EntityType member (is, is not, ==, !=, in, not in);
    table: keys of a dict keyed by kind (an EntityType key, or two or more kind strings);
    text: a comparison with a kind string."""
    compare = table = text = 0
    for n in ast.walk(ast.parse(source)):
        if isinstance(n, ast.Compare):
            ops = [n.left, *n.comparators]
            if any(_has_et(o) for o in ops):
                compare += 1
            elif any(_kind_text(o) for o in ops):
                text += 1
        elif isinstance(n, ast.Dict):
            keys = [k for k in n.keys if k is not None]
            et = sum(_is_et(k) for k in keys)
            words = sum(isinstance(k, ast.Constant) and k.value in KINDS for k in keys)
            if et or words >= 2:
                table += et + words
    return compare, table, text


# file -> (compare, table, text)
EXPECTED: dict[str, tuple[int, int, int]] = {
    "adapters/opensearch/search.py": (0, 4, 0),
    "adapters/postgres/counters.py": (0, 4, 0),
    "adapters/postgres/search.py": (0, 8, 0),
    "adapters/postgres/storage.py": (8, 12, 0),
    "adapters/redis/counters.py": (0, 4, 0),
    "adapters/sqlite/counters.py": (0, 4, 0),
    "adapters/sqlite/search.py": (0, 4, 0),
    "adapters/sqlite/storage.py": (8, 12, 0),
    "admin/service.py": (2, 0, 0),
    "corpus_snapshot.py": (6, 4, 0),
    "entries.py": (0, 16, 1),
    "migrate.py": (0, 4, 0),
    "testing/conformance.py": (3, 0, 0),
    "tools/corpus.py": (0, 18, 3),
    "tools/rules.py": (0, 0, 3),
    "tools/search.py": (6, 3, 0),
}
EXPECTED_TOTAL = (33, 97, 7)


def _all_sites() -> dict[str, tuple[int, int, int]]:
    out: dict[str, tuple[int, int, int]] = {}
    for p in sorted(SRC_DIR.rglob("*.py")):
        if "__pycache__" in p.parts or p.name in POLICY_MODULES:
            continue
        c = sites(p.read_text(encoding="utf-8"))
        if any(c):
            out[str(p.relative_to(SRC_DIR))] = c
    return out


@pytest.mark.parametrize("rel_path,expected", sorted(EXPECTED.items()))
def test_dispatch_sites_per_file(rel_path: str, expected: tuple):
    actual = sites((SRC_DIR / rel_path).read_text(encoding="utf-8"))
    assert actual == expected, (
        f"\n  kind dispatch sites (compare, table, text) drifted in src/mcm_engine/{rel_path}\n"
        f"  Expected (pinned): {expected}\n  Actual: {actual}\n"
        f"  A fork collapsed? lower the pin. A new fork? it belongs in a kind "
        f"policy (POLICY_MODULES), not here."
    )


def test_no_dispatch_in_unpinned_files():
    unexpected = {k: v for k, v in _all_sites().items() if k not in EXPECTED}
    assert not unexpected, (
        f"kind dispatch appeared in files not in the inventory: {unexpected}. "
        f"Branch on kind only inside a policy module."
    )


def test_total_dispatch_sites_pinned():
    found = _all_sites().values()
    total = tuple(sum(v[i] for v in found) for i in range(3))
    assert total == EXPECTED_TOTAL, (
        f"total kind dispatch sites {total} != pinned {EXPECTED_TOTAL}; "
        f"update the per-file pins and this total together."
    )


@pytest.mark.parametrize("code,expected", [
    ("x is EntityType.RULE", (1, 0, 0)),
    ("x is not EntityType.RULE", (1, 0, 0)),
    ("x == EntityType.RULE", (1, 0, 0)),
    ("x != EntityType.RULE", (1, 0, 0)),
    ("x in (EntityType.RULE, EntityType.ERROR)", (1, 0, 0)),
    ("x not in {EntityType.RULE}", (1, 0, 0)),
    ("EntityType.RULE == x", (1, 0, 0)),
    ("d = {EntityType.RULE: 1, EntityType.ERROR: 2}", (0, 2, 0)),
    ("d = {'rule': 1, 'error': 2, 'other': 3}", (0, 2, 0)),
    ("d = {'error': 'one unrelated key'}", (0, 0, 0)),
    ("kind == 'rule'", (0, 0, 1)),
    ("kind != 'negative'", (0, 0, 1)),
    ("kind in ('rule', 'error')", (0, 0, 1)),
    ("kind == 'rules'", (0, 0, 0)),
    ("# x is EntityType.RULE\ns = 'x == EntityType.RULE'", (0, 0, 0)),
])
def test_every_spelling_of_a_kind_fork_is_counted(code, expected):
    assert sites(code) == expected
