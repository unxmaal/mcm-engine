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
