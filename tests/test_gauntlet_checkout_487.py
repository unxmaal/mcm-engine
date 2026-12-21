"""The gauntlet backlog is compared with its merge base on origin/main, so the checkout must hold that history (#487)."""

import subprocess
from pathlib import Path

import pytest

pytest.importorskip("gauntlet.ratchet", reason="gauntlet needs Python 3.12")

ROOT = Path(__file__).resolve().parent.parent
FIX = ("the gauntlet compares its backlog with its merge base on origin/main: "
       "run `git fetch --unshallow origin` and `git fetch origin main` (CI: actions/checkout with fetch-depth: 0)")


def _git(*args):
    return subprocess.run(["git", "-C", str(ROOT), *args], capture_output=True, text=True)


def test_the_checkout_is_not_shallow():
    shallow = _git("rev-parse", "--is-shallow-repository")
    assert shallow.returncode == 0, f"not a git checkout: {shallow.stderr.strip()}; {FIX}"
    assert shallow.stdout.strip() == "false", f"this checkout is shallow; {FIX}"


def test_the_merge_base_with_origin_main_resolves():
    base = _git("merge-base", "HEAD", "origin/main")
    assert base.returncode == 0, f"no merge base with origin/main; {FIX}"
