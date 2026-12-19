"""#294: the Go hook is built for six targets with checksums, installed with the checksum checked, and timed."""
from __future__ import annotations

import hashlib
import http.server
import json
import os
import shutil
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from mcm_engine import hookbin

REPO = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.skipif(shutil.which("go") is None, reason="no Go toolchain")


@pytest.fixture(scope="module")
def dist(tmp_path_factory):
    out = tmp_path_factory.mktemp("dist")
    hookbin.build(REPO / "hook", out, version="9.9.9-test")
    return out


def _host(dist):
    return dist / hookbin.asset_name(*hookbin.host_target())


@pytest.mark.gauntlet("a-closed-table-fronting-an-open-set", site="src/mcm_engine/hookbin.py:_ARCH")
@pytest.mark.parametrize("system,machine", [("Linux", "riscv64"), ("Darwin", "ppc"), ("IRIX", "x86_64"), ("Linux", "")])
def test_a_machine_with_no_binary_is_refused_by_name(monkeypatch, system, machine):
    monkeypatch.setattr(hookbin.platform, "system", lambda: system)
    monkeypatch.setattr(hookbin.platform, "machine", lambda: machine)
    with pytest.raises(hookbin.HookBinaryError, match=f"{system} {machine}".strip()):
        hookbin.host_target()


@pytest.mark.parametrize("system,machine,want", [
    ("Linux", "x86_64", ("linux", "amd64")), ("Linux", "aarch64", ("linux", "arm64")),
    ("Darwin", "arm64", ("darwin", "arm64")), ("Windows", "AMD64", ("windows", "amd64")),
    ("Windows", "ARM64", ("windows", "arm64")), ("Darwin", "x86_64", ("darwin", "amd64"))])
def test_every_release_target_is_reached_from_a_real_machine_name(monkeypatch, system, machine, want):
    monkeypatch.setattr(hookbin.platform, "system", lambda: system)
    monkeypatch.setattr(hookbin.platform, "machine", lambda: machine)
    assert hookbin.host_target() == want and want in hookbin.TARGETS


def test_six_assets_and_a_checksum_file_that_matches_them(dist):
    names = sorted(p.name for p in dist.iterdir())
    assert names == sorted(["SHA256SUMS", *[hookbin.asset_name(o, a) for o, a in hookbin.TARGETS]])
    assert len(hookbin.TARGETS) == 6 and {o for o, _ in hookbin.TARGETS} == {"linux", "darwin", "windows"}
    assert all(n.endswith(".exe") == ("windows" in n) for n in names if n != "SHA256SUMS")
    sums = dict(reversed(l.split("  ", 1)) for l in (dist / "SHA256SUMS").read_text(encoding="utf-8").split("\n") if l)
    assert sorted(sums) == [n for n in names if n != "SHA256SUMS"]
    for name, digest in sums.items():
        assert hashlib.sha256((dist / name).read_bytes()).hexdigest() == digest


def test_the_binary_reports_the_version_it_was_built_with(dist):
    p = subprocess.run([str(_host(dist)), "version"], capture_output=True, text=True, encoding="utf-8")
    assert (p.returncode, p.stdout.strip()) == (0, "mcm-hook 9.9.9-test")


def test_a_second_build_gives_the_same_bytes(dist, tmp_path):
    hookbin.build(REPO / "hook", tmp_path, version="9.9.9-test", targets=[hookbin.host_target()])
    assert (tmp_path / _host(dist).name).read_bytes() == _host(dist).read_bytes()


def test_a_failed_compile_raises_and_names_the_target(tmp_path):
    bad = tmp_path / "src"
    bad.mkdir()
    (bad / "go.mod").write_text("module x\n\ngo 1.22\n", encoding="utf-8", newline="\n")
    (bad / "main.go").write_text("package main\nfunc main() { nope }\n", encoding="utf-8", newline="\n")
    with pytest.raises(hookbin.HookBinaryError, match="linux/amd64"):
        hookbin.build(bad, tmp_path / "out", version="1", targets=[("linux", "amd64")])


def test_install_from_a_directory_checks_the_checksum_and_installs_a_runnable_file(dist, tmp_path):
    path = hookbin.install(tmp_path / "bin", version="9.9.9-test", from_dir=dist)
    assert path.name == ("mcm-hook.exe" if os.name == "nt" else "mcm-hook")
    assert os.access(path, os.X_OK)
    assert subprocess.run([str(path), "version"], capture_output=True, text=True).stdout.strip() == "mcm-hook 9.9.9-test"


def test_install_refuses_an_asset_whose_checksum_is_wrong_and_leaves_what_was_there(dist, tmp_path):
    bad = tmp_path / "bad"
    shutil.copytree(dist, bad)
    with open(bad / _host(dist).name, "ab") as f:
        f.write(b"tampered")
    dest = tmp_path / "bin"
    dest.mkdir()
    name = "mcm-hook.exe" if os.name == "nt" else "mcm-hook"
    (dest / name).write_bytes(b"old")
    with pytest.raises(hookbin.HookBinaryError, match="checksum"):
        hookbin.install(dest, version="9.9.9-test", from_dir=bad)
    assert (dest / name).read_bytes() == b"old"
    assert [p.name for p in dest.iterdir()] == [name]


def test_install_refuses_an_asset_the_checksum_file_does_not_list(dist, tmp_path):
    bad = tmp_path / "bad"
    shutil.copytree(dist, bad)
    (bad / "SHA256SUMS").write_text("", encoding="utf-8")
    with pytest.raises(hookbin.HookBinaryError, match="checksum"):
        hookbin.install(tmp_path / "bin", version="9.9.9-test", from_dir=bad)


def test_install_downloads_from_the_release_url_for_the_version(dist, tmp_path):
    seen = []

    class Handler(http.server.SimpleHTTPRequestHandler):
        def __init__(self, *a, **kw):
            super().__init__(*a, directory=str(tmp_path / "www"), **kw)

        def log_message(self, *a):
            seen.append(self.path)

    shutil.copytree(dist, tmp_path / "www" / "download" / "v9.9.9-test")
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        base = f"http://127.0.0.1:{server.server_port}/download"
        path = hookbin.install(tmp_path / "bin", version="9.9.9-test", base_url=base)
        assert path.read_bytes() == _host(dist).read_bytes()
        with pytest.raises(hookbin.HookBinaryError, match="download"):
            hookbin.install(tmp_path / "bin2", version="0.0.1", base_url=base, timeout=5)
    finally:
        server.shutdown()
    assert sorted(x for x in seen if "v9.9.9" in x) == ["/download/v9.9.9-test/SHA256SUMS", f"/download/v9.9.9-test/{_host(dist).name}"]
    assert hookbin.RELEASE_URL.startswith("https://github.com/") and hookbin.RELEASE_URL.endswith("/releases/download")


def test_install_for_another_target_takes_that_asset(dist, tmp_path):
    path = hookbin.install(tmp_path / "bin", version="9.9.9-test", from_dir=dist, target=("windows", "arm64"))
    assert path.name == "mcm-hook.exe"
    assert path.read_bytes() == (dist / "mcm-hook-windows-arm64.exe").read_bytes()


def test_the_settings_snippet_wires_all_six_commands_to_the_binary():
    snippet = hookbin.settings_snippet(Path("/opt/x y/mcm-hook"))
    want = {"PreToolUse": "hook", "SessionStart": "session-start", "SessionEnd": "session-end",
            "PreCompact": "pre-compact", "UserPromptSubmit": "user-prompt-submit",
            "PostToolUseFailure": "post-tool-use-failure"}
    assert set(snippet["hooks"]) == set(want)
    for event, command in want.items():
        (group,) = snippet["hooks"][event]
        (hook,) = group["hooks"]
        assert hook == {"type": "command", "command": f'"/opt/x y/mcm-hook" {command}', "timeout": 5}
    from pathlib import PureWindowsPath
    win = hookbin.settings_snippet(PureWindowsPath(r"C:\Users\a b\.local\bin\mcm-hook.exe"))
    assert win["hooks"]["PreToolUse"][0]["hooks"][0]["command"] == '"C:/Users/a b/.local/bin/mcm-hook.exe" hook'


def test_bench_times_every_command_and_reports_the_start_cost(dist):
    rep = hookbin.bench([str(_host(dist))], runs=25, warmup=3)
    assert set(rep) == set(hookbin.BENCH_EVENTS) and len(rep) == 13
    for name, r in rep.items():
        assert r["runs"] == 25 and 0 < r["p50_ms"] <= r["p95_ms"] <= r["max_ms"], (name, r)
    start = hookbin.start_ms([str(_host(dist))], runs=25)
    text = hookbin.format_bench(rep, budget_ms=20.0, start=start)
    assert all(name in text for name in rep) and "p95" in text and "(start only)" in text
    assert "(start only)" not in hookbin.format_bench(rep)
    assert start > 0


def test_bench_counts_a_run_only_when_the_hook_did_its_work(tmp_path):
    nothing = [sys.executable, "-c", "import sys; sys.stdin.read()"]
    with pytest.raises(hookbin.HookBinaryError, match="did not"):
        hookbin.bench(nothing, runs=2, warmup=0)


def _cli(*args):
    return subprocess.run([sys.executable, "-m", "mcm_engine.cli", *args], capture_output=True, text=True,
                          encoding="utf-8", cwd=str(REPO))


def test_cli_hook_build_bench_and_install(dist, tmp_path):
    out = tmp_path / "d"
    p = _cli("hook-build", "--out", str(out), "--version", "1.2.3", "--host-only")
    assert p.returncode == 0, p.stderr
    assert sorted(x.name for x in out.iterdir()) == sorted(["SHA256SUMS", hookbin.asset_name(*hookbin.host_target())])
    p = _cli("hook-bench", "--dist", str(out), "--runs", "8", "--json")
    assert p.returncode == 0, p.stderr
    assert set(json.loads(p.stdout)) == set(hookbin.BENCH_EVENTS)
    assert _cli("hook-bench", "--dist", str(out), "--runs", "8", "--budget-ms", "0.001").returncode == 1
    assert _cli("hook-bench", "--dist", str(out), "--runs", "8", "--budget-ms", "60000").returncode == 0
    p = _cli("install-hook", "--from-dir", str(out), "--version", "1.2.3", "--dir", str(tmp_path / "bin"))
    assert p.returncode == 0, p.stderr
    snippet = json.loads(p.stdout[p.stdout.index("{"):])
    assert (tmp_path / "bin").as_posix() in snippet["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
    assert "prepared hook" in snippet["hooks"]["PreToolUse"][0]["hooks"][0]["command"], "prepared is the default"
    assert any(h.get("async") and h["command"].endswith(" prepare") for group in snippet["hooks"]["PostToolUse"] for h in group["hooks"])
    base = ("install-hook", "--from-dir", str(out), "--version", "1.2.3", "--dir", str(tmp_path / "bin"))
    said = _cli(*base, "--prepared")
    assert said.returncode == 0 and json.loads(said.stdout[said.stdout.index("{"):]) == snippet
    plain = _cli(*base, "--plain")
    assert plain.returncode == 0, plain.stderr
    assert "prepare" not in plain.stdout[plain.stdout.index("{"):]
    for both in (("--plain", "--prepared"), ("--plain", "--wake")):
        refused = _cli(*base, *both)
        assert refused.returncode == 2 and "Traceback" not in refused.stderr and "--plain" in refused.stderr
    p = _cli("install-hook", "--from-dir", str(tmp_path / "missing"), "--version", "1.2.3", "--dir", str(tmp_path / "b2"))
    assert p.returncode == 1 and "Traceback" not in p.stderr and p.stderr.strip()


def _ci():
    import yaml
    return yaml.safe_load((REPO / ".github/workflows/ci.yml").read_text(encoding="utf-8"))["jobs"]


def _steps(job):
    return [s.get("run", "") + " " + str(s.get("uses", "")) for s in job["steps"]]


def test_ci_builds_the_six_binaries_and_attaches_them_only_on_a_tag():
    job = _ci()["hook-binaries"]
    assert set(job["needs"]) >= {"go-hook", "embedded"}
    assert job["permissions"] == {"contents": "write"}
    build = next(s for s in job["steps"] if "hook-build" in s.get("run", ""))
    assert "--host-only" not in build["run"] and "--out dist" in build["run"]
    upload = next(s for s in job["steps"] if "gh release upload" in s.get("run", ""))
    assert upload["if"] == "github.ref_type == 'tag'"
    assert "dist/*" in upload["run"] and "$GITHUB_REF_NAME" in upload["run"]
    assert any("upload-artifact" in s for s in _steps(job))
    assert [s for s in job["steps"] if "gh release" in s.get("run", "")] == [upload]


def test_ci_uses_the_stable_go_and_times_the_hook_on_every_system():
    jobs = _ci()
    for name in ("go-hook", "hook-binaries"):
        (setup,) = [s for s in jobs[name]["steps"] if "setup-go" in str(s.get("uses", ""))]
        assert setup["with"]["go-version"] == "stable", name
    assert set(jobs["go-hook"]["strategy"]["matrix"]["os"]) == {"ubuntu-latest", "macos-latest", "windows-latest"}
    bench = next(s for s in jobs["go-hook"]["steps"] if "hook-bench" in s.get("run", ""))
    assert "--budget-ms" in bench["run"] and "hook-build" in bench["run"]


def test_the_readme_and_the_opencode_plugin_name_the_binary():
    readme = (REPO / "README.md").read_text(encoding="utf-8")
    for command in ("mcm-engine hook-build", "mcm-engine hook-bench", "mcm-engine install-hook"):
        assert f"| `{command}" in readme, command
    assert "MCM_HOOK_BIN" in readme and "mcm-hook" in readme
    assert "MCM_HOOK_BIN" in (REPO / "examples/opencode/mcp-enforcement.js").read_text(encoding="utf-8")
