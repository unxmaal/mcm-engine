"""#294: the Go hook is held to the contract cases it has reached, and to no fewer."""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from mcm_engine.eval import hook_contract as hc

REPO = Path(__file__).resolve().parents[1]
HOOK = REPO / "hook"
CASES = REPO / "tests" / "hook_contract" / "cases"
PASSING = HOOK / "PASSING.txt"

GO = shutil.which("go")


def test_ci_has_a_go_toolchain():
    if os.environ.get("CI"):
        assert GO, "CI must build the Go hook; these tests would otherwise skip unseen"


pytestmark = pytest.mark.skipif(GO is None, reason="no Go toolchain")


def _go(*args, **kw):
    return subprocess.run([GO, *args], cwd=str(HOOK), capture_output=True, text=True,
                          encoding="utf-8", **kw)


@pytest.fixture(scope="module")
def binary(tmp_path_factory):
    out = tmp_path_factory.mktemp("gohook") / ("mcm-hook.exe" if os.name == "nt" else "mcm-hook")
    p = _go("build", "-o", str(out), ".", env={**os.environ, "CGO_ENABLED": "0"})
    assert p.returncode == 0, p.stderr
    return out


def test_it_builds_without_cgo_and_with_only_the_standard_library(binary):
    assert binary.stat().st_size > 0
    assert "require" not in (HOOK / "go.mod").read_text(encoding="utf-8")
    assert not (HOOK / "go.sum").exists()


def test_go_vet_fmt_and_unit_tests_are_clean():
    assert _go("vet", "./...").returncode == 0
    fmt = subprocess.run([shutil.which("gofmt") or "gofmt", "-l", "."], cwd=str(HOOK),
                         capture_output=True, text=True, encoding="utf-8")
    assert fmt.stdout.strip() == "", f"gofmt would change: {fmt.stdout}"
    p = _go("test", "./...")
    assert p.returncode == 0, p.stdout + p.stderr


def test_it_builds_for_every_release_target(tmp_path):
    for goos, goarch in (("linux", "amd64"), ("linux", "arm64"), ("darwin", "amd64"),
                         ("darwin", "arm64"), ("windows", "amd64"), ("windows", "arm64")):
        p = _go("build", "-o", str(tmp_path / f"h-{goos}-{goarch}"), ".",
                env={**os.environ, "CGO_ENABLED": "0", "GOOS": goos, "GOARCH": goarch})
        assert p.returncode == 0, f"{goos}/{goarch}: {p.stderr}"


def test_the_go_hook_passes_exactly_the_cases_it_is_listed_for(binary):
    listed = set(PASSING.read_text(encoding="utf-8").split())
    known = {c["name"] for c in hc.load_cases(CASES)}
    assert listed <= known, f"listed but not a case: {sorted(listed - known)}"
    results = hc.run(CASES, [str(binary)])
    passed = {r.name for r in results if r.ok}
    regressed = {r.name: r.diffs[:3] for r in results if r.name in listed and not r.ok}
    assert not regressed, f"listed in hook/PASSING.txt but failing: {regressed}"
    assert passed == listed, f"now passing, add to hook/PASSING.txt: {sorted(passed - listed)}"


def test_the_passing_list_is_sorted_and_has_no_repeats():
    lines = PASSING.read_text(encoding="utf-8").split()
    assert lines == sorted(set(lines))


def test_a_fault_or_an_unknown_command_exits_0_and_says_nothing(binary):
    for args, stdin in ((["hook"], "\x00\xff not json"), (["no-such-command"], "{}"), ([], "{}"),
                        (["hook"], '{"tool_name": 5}'), (["hook"], '{"tool_name": "Bash", "cwd": 7}')):
        p = subprocess.run([str(binary), *args], input=stdin.encode("utf-8", "surrogateescape"),
                           capture_output=True)
        assert (p.returncode, p.stdout, p.stderr) == (0, b"", b""), (args, stdin, p)


def test_the_runner_and_the_go_sources_never_take_the_platform_line_ending():
    import ast
    tree = ast.parse((REPO / "src/mcm_engine/eval/hook_contract.py").read_text(encoding="utf-8"))
    loose = [n.lineno for n in ast.walk(tree)
             if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
             and n.func.attr == "write_text" and "newline" not in {k.arg for k in n.keywords}]
    assert not loose, f"write_text without newline= at lines {loose}: CRLF on Windows"
    attrs = (REPO / ".gitattributes").read_text(encoding="utf-8").split("\n")
    assert "hook/** text eol=lf" in attrs
    assert "tests/hook_contract/cases/*.json text eol=lf" in attrs


_EXTRA_COMMANDS = [
    "git add -A", "git add .", "git add --all", "git add -- .", "git add -uA", "git -C /x add .", "git add src/a.py",
    "/usr/bin/git add -A", "echo 'git add -A'", "echo \"git add -A\"", "echo git add -A", "git commit -m 'git add -A'",
    "bash -c 'git add -A'", "sh -c \"bash -c 'git add .'\"", "zsh -lc 'git add --all'", "bash -c 'echo hi'",
    "bash -c \"sh -c \\\"zsh -c 'dash -c \\\\\\\"git add -A\\\\\\\"'\\\"\"",
    "cat <<EOF\ngit add -A\nEOF", "cat <<'EOF'\ngit add -A\nEOF\ngit add .", "cat <<-EOF\n\tgit add -A\n\tEOF\nls",
    "pytest -q | tail -5 && git commit -m x", "pytest -q 2>&1 | tail && git commit -m x", "pytest -q && git commit -m x",
    "set -o pipefail; pytest -q | tail && git commit -m x", "make test | tee log && git commit -am x", "make build | tee log && git commit -am x",
    "uv run pytest | tail -3 && git add a && git commit -m x", "npm test | cat && git commit -m x", "go test ./... | tail && git commit",
    "cargo test |& tail && git commit -m x", "pytest | tail; git commit -m x", "pytest | tail || git commit -m x",
    "while pgrep -f 'soh run' >/dev/null; do sleep 5; done", "until ! pgrep -f x; do sleep 1; done", "while pgrep x; do sleep 1; done",
    "for i in 1 2; do pgrep -lf foo; done", "pgrep -f foo", "while true; do sleep 1; done; pgrep -f x", "while pgrep -af x; do :; done",
    "launchctl bootout gui/501/com.unxmaal.localharness.worker", "launchctl disable system/com.other", "launchctl list",
    "sudo launchctl unload ~/Library/LaunchAgents/com.unxmaal.localharness.plist", "launchctl kickstart com.unxmaal.localharness.x",
    "pytest -n auto", "pytest -nauto", "pytest --numprocesses=auto", "pytest --numprocesses auto", "pytest -n 6", "uv run pytest tests -n auto -q",
    "PYTEST_ADDOPTS='-n auto' make test", "PYTEST_ADDOPTS=-nauto pytest", "make test ARGS='-n auto'", "echo -n auto", "tox -- -n auto",
    "gh pr merge 3", "gh pr merge 3 --squash", "gh pr merge 3 --auto --squash", "gh pr merge --disable-auto 3", "gh pr view 3", "gh pr list",
    "sudo -u root gh pr merge 3", "timeout 30 gh pr merge 5 --squash", "env GH_TOKEN=x gh pr merge 9", "rtk gh pr merge 1", "(gh pr merge 2)",
    "git checkout -- a.py", "git restore a.py", "git restore --staged a.py", "git checkout main", "git checkout .", "cd sub && git checkout -- x",
    "timeout -k 5 10 git add .", "nice -n 5 git add -A", "xargs -n 1 git add -A", "uv run git add -A", "env -u FOO git add -A", "FOO=1 BAR=2 git add .",
    "time git add -A", "nohup git add -A &", "command git add -A", "exec git add .", "! git add -A", "doas git add -A", "stdbuf -oL git add .",
    "echo 'unterminated && git add -A", "echo \"unterminated ; git add .", "a\\\ngit add -A", "ls;git add -A", "ls&&git add .", "ls|git add -A",
    "git add -A 2>&1", "git add . &> log", "git add -A >&2", "true 2>&1 | tail && git add .", "", " ", ";", "&&", "git", "git add", "é ü 'git add -A'",
]


def _command_bank():
    import ast
    bank = set()
    for name in ("test_deny_wrappers_306.py", "test_hook_deny_table.py"):
        tree = ast.parse((REPO / "tests" / name).read_text(encoding="utf-8"))
        bank |= {n.value for n in ast.walk(tree) if isinstance(n, ast.Constant)
                 and isinstance(n.value, str) and " " in n.value.strip() and len(n.value) < 400}
    return sorted(bank | set(_EXTRA_COMMANDS))


def test_go_and_python_deny_the_same_commands(binary, tmp_path):
    import json
    from mcm_engine.hooks.deny_table import Context, deny_message, find_denial
    (tmp_path / ".git").mkdir()
    bank = _command_bank()
    assert len(bank) > 150, len(bank)
    env = {k: v for k, v in os.environ.items() if not k.startswith(("MCM_", "CLAUDE"))}
    env.update(HOME=str(tmp_path), USERPROFILE=str(tmp_path), MCM_LESSONS="0", MCM_COVERAGE_GATE="0")
    differ, denied = [], 0
    for i, cmd in enumerate(bank):
        want = find_denial(cmd, Context(cwd=tmp_path))
        event = {"session_id": f"d{i}", "cwd": str(tmp_path), "tool_name": "Bash",
                 "tool_input": {"command": cmd}}
        p = subprocess.run([str(binary), "hook"], input=json.dumps(event).encode("utf-8"),
                           capture_output=True, env=env)
        out = json.loads(p.stdout)["hookSpecificOutput"] if p.stdout.strip() else {}
        got = out.get("permissionDecisionReason", "") if out.get("permissionDecision") == "deny" else ""
        expect = deny_message(want) if want else ""
        denied += bool(want)
        if got != expect:
            differ.append((cmd, expect[:60], got[:60]))
    assert not differ, f"{len(differ)} of {len(bank)} differ: {differ[:5]}"
    assert denied > 60, denied
