"""#306: a wrapper or runner in front of a denied command does not hide it."""
from __future__ import annotations

from pathlib import Path

import pytest

from mcm_engine.hooks.deny_table import Context, find_denial

CTX = Context(cwd=Path("."))

DENIED = {
    "git-add-all": [
        "timeout -k 5 10 git add .", "timeout --kill-after=5 10 git add .",
        "timeout -s KILL 10 git add -A", "timeout --signal TERM 10 git add -A",
        "sudo -u root git add -A", "sudo -u root -E git add -A", "env -u FOO git add -A",
        "nice -n 5 git add -A", "xargs -n 1 git add -A", "caffeinate -t 60 git add -A",
        "exec -a name git add -A", "uv run git add -A", "uv run -q --extra dev git add .",
        "stdbuf -oL git add -A", "ionice -c 3 git add -A", "doas git add -A",
        "arch -arm64 git add -A", "sudo -u root env X=1 nice -n 5 git add -A",
        "sudo -u root /usr/bin/git -C repo add --all",
    ],
    "gh-pr-merge": ["sudo -u root gh pr merge 3", "timeout -s INT 30 gh pr merge 3 --squash",
                    "uv run gh pr merge 3"],
    "launchctl-localharness": [
        "sudo -u root launchctl bootout gui/501/com.unxmaal.localharness.gateway"],
    "pytest-n-auto": [
        "PYTEST_ADDOPTS='-n auto' make test", "PYTEST_ADDOPTS=-nauto pytest",
        "export PYTEST_ADDOPTS='-n auto'; pytest", "env PYTEST_ADDOPTS='--numprocesses=auto' pytest",
        "PYTEST_ADDOPTS=\"-q -n auto\" uv run pytest tests", "sudo -u ci pytest -n auto",
    ],
    "pgrep-wait-loop": ["while sudo -u root pgrep -f worker; do sleep 1; done"],
    "piped-test-then-commit": ["timeout -k 5 600 pytest -q | tail -3 && git commit -m x",
                               "pytest -q | tail -3 && sudo -u root git commit -m x"],
}
ALLOWED = [
    "echo git add .", "man git add", "sudo -u git ls -la", "sudo -u root ls .", "timeout 5 ls -A",
    "uv run python -c 'print(1)'", "uv add gitpython", "env -u FOO ls", "nice -n 5 make build",
    "xargs -n 1 echo git", "PYTEST_ADDOPTS='-n 6' make test", "PYTEST_ADDOPTS=-q pytest",
    "ADDOPTS='-n auto' make test", "echo \"PYTEST_ADDOPTS='-n auto'\"",
    "sudo -u root git add src/a.py", "timeout -k 5 10 git status", "uv run gh pr merge 3 --auto --squash",
    "sudo -u root gh pr view 3", "stdbuf -oL make build", "doas ls", "sudo", "timeout", "uv run",
]


@pytest.mark.parametrize("pid,cmd", [(k, c) for k, v in DENIED.items() for c in v])
def test_a_wrapped_command_is_denied_by_its_pattern(pid, cmd):
    hit = find_denial(cmd, CTX)
    assert hit is not None and hit.id == pid, f"{cmd!r} -> {hit.id if hit else None}"


@pytest.mark.parametrize("cmd", ALLOWED)
def test_a_near_miss_is_allowed(cmd):
    hit = find_denial(cmd, CTX)
    assert hit is None, f"{cmd!r} -> {hit.id}"
