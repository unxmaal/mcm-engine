"""#455: install-hook and the plugin wire `mcm-hook mcp` as a command; the client and the server agree on the setting."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from mcm_engine import hookbin, identity, oldpath

from .identity_support import REPO, Served, cli
from .test_mcp_adapter_439 import GO, Adapter, _scratch_env, binary  # noqa: F401

needs_go = pytest.mark.skipif(GO is None, reason="no Go toolchain; the client is not exercised")


def _hook(binary: Path, home: Path, *argv: str, stdin: str = "", env: dict | None = None):
    home.mkdir(parents=True, exist_ok=True)
    return subprocess.run([str(binary), *argv], input=stdin, capture_output=True, text=True, cwd=str(home),
                          env={**_scratch_env(home), **(env or {})}, timeout=120)


def _files(root: Path) -> set[str]:
    return {str(p.relative_to(root)) for p in root.rglob("*") if p.is_file()}


# ---- the plugin ----

@pytest.mark.parametrize("goos, exe", [("linux", "mcm-hook"), ("darwin", "mcm-hook"), ("windows", "mcm-hook.exe")])
def test_the_plugin_declares_the_adapter_as_a_command_from_its_own_directory(goos, exe):
    manifest = hookbin.plugin_manifest(goos, "amd64", "1.2.3")
    assert manifest["mcpServers"] == {
        "mcm-engine": {"command": "${CLAUDE_PLUGIN_ROOT}/libexec/" + exe, "args": ["plugin", "mcp"]}}
    assert "url" not in json.dumps(manifest["mcpServers"])


@needs_go
def test_the_plugins_server_starts_with_no_pairing_and_offers_no_tool(binary, tmp_path):
    host = Adapter(binary, tmp_path / "home", {}, argv=("plugin", "mcp"))
    try:
        first = host.start()
        assert "not paired" in first["result"]["instructions"]
        assert "mcm-engine pair" in first["result"]["instructions"]
        assert host.ask("tools/list")["result"]["tools"] == []
    finally:
        assert host.close() == 0


# ---- one setting, two programs ----

@needs_go
def test_the_client_and_the_server_have_the_same_default_and_name_the_same_release(binary, tmp_path):
    said = json.loads(_hook(binary, tmp_path / "home", "status", "--json").stdout)
    assert said["paired_only_default"] is oldpath.PAIRED_ONLY_DEFAULT
    assert said["paired_only_from"] == identity.PLAIN_OFF_RELEASE
    assert said["paired_only"] is oldpath.PAIRED_ONLY_DEFAULT


@needs_go
@pytest.mark.parametrize("raw, want", [("1", True), ("0", False)])
def test_the_client_and_the_server_read_the_setting_the_same_way(binary, tmp_path, raw, want):
    said = json.loads(_hook(binary, tmp_path / "home", "status", "--json", env={"MCM_PAIRED_ONLY": raw}).stdout)
    assert said["paired_only"] is want is oldpath.paired_only({"MCM_PAIRED_ONLY": raw})


# ---- install-hook ----

@pytest.fixture(scope="module")
def dist(tmp_path_factory):
    out = tmp_path_factory.mktemp("dist455")
    hookbin.build(REPO / "hook", out, version="9.9.9-test", targets=[hookbin.host_target()])
    return out


def _install(home: Path, dist: Path) -> subprocess.CompletedProcess:
    home.mkdir(parents=True, exist_ok=True)
    return subprocess.run(
        [sys.executable, "-m", "mcm_engine.cli", "install-hook", "--from-dir", str(dist), "--version", "9.9.9-test",
         "--dir", str(home / "bin")], capture_output=True, text=True, cwd=str(home), timeout=120,
        env={**os.environ, **_scratch_env(home), "PATH": os.environ["PATH"]})


@needs_go
def test_install_hook_on_an_unpaired_machine_says_how_to_pair_and_wires_nothing(dist, tmp_path):
    home = tmp_path / "home"
    ran = _install(home, dist)
    assert ran.returncode == 0, ran.stderr
    assert json.loads(ran.stdout[ran.stdout.index("{"):])["hooks"], "stdout is still the hooks block and nothing after"
    exe = (home / "bin" / ("mcm-hook.exe" if os.name == "nt" else "mcm-hook")).as_posix()  # as printed, on Windows too
    assert "not paired" in ran.stderr and "mcm-engine pair" in ran.stderr and f"{exe} pair" in ran.stderr
    assert '"args": ["mcp"]' not in ran.stderr and "mcpServers" not in ran.stderr
    assert not [f for f in _files(home) if f.endswith((".mcp.json", "settings.json", "settings.local.json"))]


@needs_go
def test_install_hook_on_a_paired_machine_prints_the_command_form_and_edits_no_file(dist, tmp_path):
    home = tmp_path / "home"
    (tmp_path / "srv").mkdir()
    with Served(tmp_path / "srv") as up:
        first = _install(home, dist)
        exe = home / "bin" / ("mcm-hook.exe" if os.name == "nt" else "mcm-hook")
        line = cli(up.tmp, "pair", "--name", "laptop", "--url", f"https://127.0.0.1:{up.tls_port}", identity=up.identity)
        paired = _hook(exe, home, "pair", stdin=line.stdout)
        assert paired.returncode == 0, paired.stderr
        (home / ".mcp.json").write_text('{"mcpServers": {"knowledge": {"type": "http", "url": "http://192.0.2.7:8080/mcp"}}}')
        before = {f: (home / f).read_bytes() for f in _files(home)}
        ran = _install(home, dist)
    assert ran.returncode == 0, ran.stderr
    assert first.stdout == ran.stdout, "the hooks block does not depend on pairing"
    block = ran.stderr[ran.stderr.index("{"):ran.stderr.rindex("}") + 1]
    assert json.loads(block) == {"mcpServers": {"mcm-engine": {"command": exe.as_posix(), "args": ["mcp"]}}}
    assert "is paired" in ran.stderr and f"https://127.0.0.1:{up.tls_port}" in ran.stderr
    assert "url" in ran.stderr and "take" in ran.stderr, "says what to do with an entry that names the old address"
    after = {f: (home / f).read_bytes() for f in _files(home)}
    assert {f: v for f, v in after.items() if not f.startswith("bin")} == {
        f: v for f, v in before.items() if not f.startswith("bin")}, "install-hook wrote only the binary"


def test_install_hook_still_installs_when_the_binary_cannot_say_whether_it_is_paired(tmp_path, monkeypatch):
    monkeypatch.setattr(hookbin.subprocess, "run", lambda *a, **k: (_ for _ in ()).throw(OSError("cannot run")))
    assert hookbin.link_state(tmp_path / "mcm-hook") == {"path": "unknown"}
    said = hookbin.link_guidance(tmp_path / "mcm-hook", {"path": "unknown"})
    assert "status" in said and "mcpServers" not in said


def test_the_command_form_the_hook_prints_is_the_one_install_hook_prints():
    import re

    source = (REPO / "hook" / "oldpath.go").read_text(encoding="utf-8")
    form = re.search(r"const commandForm = `([^`]+)`", source).group(1)
    assert json.loads(form) == hookbin.mcp_snippet("mcm-hook")
