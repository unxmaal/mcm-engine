"""The Go hook packaged as one Claude Code plugin per platform, generated (#304)."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

from mcm_engine import hookbin

REPO = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.skipif(shutil.which("go") is None, reason="no Go toolchain")
BASE = "https://example.invalid/releases/download/v9.9.9"
ROOT = "${CLAUDE_PLUGIN_ROOT}"
SETTINGS_TODAY = {
    "plain": "bd01cdb2cc3ea3387629024ec2c2a17f00ff7f0a1b6170514ee591a35b7321cf",
    "prepared": "9f68029bc4b5745b7e60769ed0d6d55c3cbd029ff0f9ece80ae90f940636dd39",
    "wake": "26075926908b841b01a7b46e907fdcff9301466ed583155f1ba40671cdde47a3",
}


@pytest.fixture(scope="module")
def dist(tmp_path_factory):
    out = tmp_path_factory.mktemp("dist")
    hookbin.build(REPO / "hook", out, version="9.9.9-test")
    return out


@pytest.fixture(scope="module")
def plugins(dist, tmp_path_factory):
    out = tmp_path_factory.mktemp("plugins")
    hookbin.plugin_build(REPO / "hook", out, version="9.9.9-test", dist=dist)
    return out


@pytest.fixture(scope="module")
def released(dist, tmp_path_factory):
    out = tmp_path_factory.mktemp("released")
    hookbin.plugin_build(REPO / "hook", out, version="9.9.9-test", dist=dist, base_url=BASE)
    return out


def _name(goos, goarch):
    return f"mcm-hook-{goos}-{goarch}"


def _exe(goos):
    return "mcm-hook.exe" if goos == "windows" else "mcm-hook"


def _handlers(hooks):
    return {event: [h for group in groups for h in group["hooks"]] for event, groups in hooks.items()}


def _sums(out):
    lines = (out / hookbin.PLUGIN_SUMS).read_text(encoding="utf-8").splitlines()
    return {name: digest for digest, name in (line.split("  ", 1) for line in lines)}


def test_install_hook_settings_are_what_they_were_before_the_plugin():
    binary = Path("/opt/x y/mcm-hook")
    got = {"plain": hookbin.settings_snippet(binary), "prepared": hookbin.settings_snippet(binary, prepared=True),
           "wake": hookbin.settings_snippet(binary, prepared=True, wake=True)}
    assert {k: hashlib.sha256(json.dumps(v, indent=2).encode()).hexdigest() for k, v in got.items()} == SETTINGS_TODAY


def test_one_directory_and_one_zip_per_target_each_with_its_own_binary(plugins, dist):
    for goos, goarch in hookbin.TARGETS:
        root = plugins / _name(goos, goarch)
        files = sorted(p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file())
        assert files == [".claude-plugin/plugin.json", "hooks/hooks.json", f"libexec/{_exe(goos)}"], root.name
        assert (root / "libexec" / _exe(goos)).read_bytes() == (dist / hookbin.asset_name(goos, goarch)).read_bytes()
        with zipfile.ZipFile(plugins / f"{root.name}.zip") as z:
            assert z.namelist() == files
            for info in z.infolist():
                assert info.date_time == (1980, 1, 1, 0, 0, 0)
                assert info.external_attr >> 16 == (0o100755 if info.filename.startswith("libexec/") else 0o100644)
                assert z.read(info) == (root / info.filename).read_bytes()
    assert sorted(p.name for p in plugins.iterdir() if p.suffix == ".zip") == sorted(
        _name(*t) + ".zip" for t in hookbin.TARGETS)


def test_the_manifest_names_the_plugin_and_the_version(plugins):
    for goos, goarch in hookbin.TARGETS:
        manifest = json.loads((plugins / _name(goos, goarch) / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))
        assert manifest["name"] == _name(goos, goarch)
        assert manifest["version"] == "9.9.9-test"
        assert manifest["description"] and manifest["author"]["name"]


def test_the_hooks_file_wires_what_the_prepared_settings_wire_in_exec_form(plugins):
    settings = _handlers(hookbin.settings_snippet(Path("/opt/mcm-hook"), prepared=True)["hooks"])
    for goos, goarch in hookbin.TARGETS:
        doc = json.loads((plugins / _name(goos, goarch) / "hooks" / "hooks.json").read_text(encoding="utf-8"))
        assert set(doc) >= {"hooks"} and set(doc) <= {"hooks", "description"}
        plugin = _handlers(doc["hooks"])
        assert list(plugin) == list(settings)
        binary = f"{ROOT}/libexec/{_exe(goos)}"
        for event, handlers in plugin.items():
            assert len(handlers) == len(settings[event]), event
            for mine, theirs in zip(handlers, settings[event]):
                assert mine["command"] == binary and isinstance(mine["args"], list) and mine["args"]
                assert "shell" not in mine
                assert mine["args"][0] == "plugin" and "prepared" not in mine["args"]
                assert [a for a in theirs["command"].split()[1:] if a != "prepared"] == mine["args"][1:]
                rest = {k: v for k, v in mine.items() if k not in ("command", "args")}
                assert rest == {k: v for k, v in theirs.items() if k != "command"}
        assert any(h.get("async") for h in plugin["PostToolUse"])
        assert not any("cognition-wake" in h["args"] or h.get("asyncRewake") for hs in plugin.values() for h in hs)
        assert not (plugins / _name(goos, goarch) / "bin").exists()


def test_the_settings_and_the_plugin_are_two_renderings_of_one_plan():
    plan = hookbin.hook_plan(prepared=True)
    assert hookbin.settings_snippet(Path("/opt/mcm-hook"), prepared=True) == hookbin.render_shell(plan, Path("/opt/mcm-hook"))
    assert hookbin.plugin_hooks("linux")["hooks"] == hookbin.render_exec(hookbin.plugin_plan(plan), f"{ROOT}/libexec/mcm-hook")["hooks"]
    assert hookbin.plugin_plan({"E": [{"type": "command", "args": ["prepared", "noscan", "x"], "timeout": 5}]}) == {
        "E": [{"type": "command", "args": ["plugin", "noscan", "x"], "timeout": 5}]}
    assert set(plan) == {"PreToolUse", "SessionStart", "SessionEnd", "PreCompact", "UserPromptSubmit",
                         "PostToolUseFailure", "PostToolUse", "Stop", "SubagentStart", "SubagentStop"}


def test_the_wake_hook_is_added_only_when_asked(dist, tmp_path):
    hookbin.plugin_build(REPO / "hook", tmp_path, version="9.9.9-test", dist=dist, wake=True,
                         targets=[("linux", "amd64")])
    doc = json.loads((tmp_path / "mcm-hook-linux-amd64" / "hooks" / "hooks.json").read_text(encoding="utf-8"))
    on_prompt = _handlers(doc["hooks"])["UserPromptSubmit"]
    assert [h["args"] for h in on_prompt] == [["plugin", "user-prompt-submit"], ["plugin", "noscan", "prepare"],
                                              ["plugin", "cognition-wake"]]
    assert on_prompt[2]["asyncRewake"] is True
    assert sorted(p.name for p in tmp_path.iterdir() if p.suffix == ".zip") == ["mcm-hook-linux-amd64.zip"]


def test_nothing_in_the_output_names_the_machine_that_built_it(plugins, released, dist):
    places = [str(REPO), str(Path.home()), str(plugins), str(released), str(dist)]
    needles = {s.encode() for p in places for s in (p, p.replace("\\", "/"), p.replace("\\", "\\\\"))}
    for out in (plugins, released):
        for path in out.rglob("*"):
            if path.is_file() and path.suffix != ".zip":
                data = path.read_bytes()
                assert not [n for n in needles if n in data], path


def test_two_builds_give_the_same_checksums(plugins, dist, tmp_path):
    hookbin.plugin_build(REPO / "hook", tmp_path, version="9.9.9-test", dist=dist)
    assert (tmp_path / hookbin.PLUGIN_SUMS).read_bytes() == (plugins / hookbin.PLUGIN_SUMS).read_bytes()
    sums = _sums(plugins)
    assert sorted(sums) == sorted(_name(*t) + ".zip" for t in hookbin.TARGETS)
    for name, digest in sums.items():
        assert hashlib.sha256((plugins / name).read_bytes()).hexdigest() == digest


def test_a_build_without_a_dist_compiles_the_binaries_itself(dist, tmp_path):
    hookbin.plugin_build(REPO / "hook", tmp_path, version="9.9.9-test", targets=[hookbin.host_target()])
    name = _name(*hookbin.host_target())
    binary = tmp_path / name / "libexec" / _exe(hookbin.host_target()[0])
    assert binary.read_bytes() == (dist / hookbin.asset_name(*hookbin.host_target())).read_bytes()
    p = subprocess.run([str(binary), "version"], input=b"", capture_output=True)
    assert p.stdout.decode().strip() == "mcm-hook 9.9.9-test"


def test_a_local_marketplace_lists_the_six_by_relative_path(plugins):
    assert not (plugins / "marketplace.json").exists()
    market = json.loads((plugins / ".claude-plugin" / "marketplace.json").read_text(encoding="utf-8"))
    assert market["name"] == "mcm-engine" and market["owner"]["name"] and market["description"]
    assert [(e["name"], e["source"]) for e in market["plugins"]] == [
        (_name(*t), "./" + _name(*t)) for t in hookbin.TARGETS]
    assert all(e["version"] == "9.9.9-test" and e["description"] for e in market["plugins"])


def test_a_release_marketplace_pins_each_zip_by_its_checksum(released):
    assert not (released / ".claude-plugin").exists()
    market = json.loads((released / "marketplace.json").read_text(encoding="utf-8"))
    sums = _sums(released)
    assert len(market["plugins"]) == len(hookbin.TARGETS)
    for entry in market["plugins"]:
        zipname = entry["name"] + ".zip"
        assert entry["source"] == {"source": "archive", "url": f"{BASE}/{zipname}", "sha256": sums[zipname]}
        assert hashlib.sha256((released / zipname).read_bytes()).hexdigest() == sums[zipname]


def test_a_missing_binary_in_the_dist_is_refused_by_name(tmp_path):
    with pytest.raises(hookbin.HookBinaryError, match="mcm-hook-linux-amd64"):
        hookbin.plugin_build(REPO / "hook", tmp_path / "out", version="1", dist=tmp_path, targets=[("linux", "amd64")])


def _cli(*args):
    return subprocess.run([sys.executable, "-m", "mcm_engine.cli", *args], capture_output=True, text=True,
                          encoding="utf-8", cwd=str(REPO))


def test_cli_hook_plugin_builds_the_named_targets(dist, tmp_path):
    out = tmp_path / "o"
    p = _cli("hook-plugin", "--out", str(out), "--dist", str(dist), "--version", "1.2.3",
             "--targets", "linux/arm64,windows/amd64", "--base-url", BASE + "/", "--wake")
    assert p.returncode == 0, p.stderr
    assert sorted(x.name for x in out.iterdir()) == sorted([
        hookbin.PLUGIN_SUMS, "marketplace.json", "mcm-hook-linux-arm64", "mcm-hook-linux-arm64.zip",
        "mcm-hook-windows-amd64", "mcm-hook-windows-amd64.zip"])
    market = json.loads((out / "marketplace.json").read_text(encoding="utf-8"))
    assert market["plugins"][0]["source"]["url"] == f"{BASE}/mcm-hook-linux-arm64.zip"
    assert "cognition-wake" in (out / "mcm-hook-linux-arm64" / "hooks" / "hooks.json").read_text(encoding="utf-8")
    p = _cli("hook-plugin", "--out", str(tmp_path / "bad"), "--dist", str(dist), "--targets", "plan9/mips")
    assert p.returncode == 1 and "Traceback" not in p.stderr and "plan9/mips" in p.stderr


def _switches():
    return json.loads((REPO / "hook" / "switches.json").read_text(encoding="utf-8"))


def test_the_binary_and_the_cli_print_the_one_switch_list(dist):
    host = dist / hookbin.asset_name(*hookbin.host_target())
    p = subprocess.run([str(host), "x-switches"], input=b"", capture_output=True)
    assert p.returncode == 0 and json.loads(p.stdout) == _switches()
    p = _cli("hook-switches", "--json")
    assert p.returncode == 0, p.stderr
    assert json.loads(p.stdout) == _switches()["stages"]


def test_the_switch_table_has_a_line_per_stage_with_its_acceptance():
    p = _cli("hook-switches")
    assert p.returncode == 0, p.stderr
    lines = p.stdout.splitlines()
    assert lines[0].split() == ["stage", "issue", "switch", "default", "acceptance", "values"]
    stages = _switches()["stages"]
    assert [s["stage"] for s in stages] == [*(str(n) for n in range(1, 10)), "work"]
    for row in stages:
        (line,) = [l for l in lines if l.split()[:2] == [row["stage"], f"#{row['issue']}"]]
        assert f"MCM_{row['switch']}" in line and row["acceptance"] in line and row["default"] in line
        assert any(row["evidence"] in l for l in lines)
    p = _cli("hook-switches", "--src", "no-such-dir")
    assert p.returncode == 1 and "Traceback" not in p.stderr and p.stderr.strip()


def test_the_manifest_asks_for_exactly_the_listed_options(plugins):
    options = _switches()["options"]
    for goos, goarch in hookbin.TARGETS:
        manifest = json.loads((plugins / _name(goos, goarch) / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))
        config = manifest["userConfig"]
        assert list(config) == [o["name"].lower() for o in options]
        for o in options:
            want = {"type": "string", "title": o["title"], "description": o["description"]}
            if o.get("sensitive"):
                want["sensitive"] = True
            assert config[o["name"].lower()] == want
        assert [k for k, v in config.items() if v.get("sensitive")] == ["mcp_token"]


def _job():
    import yaml
    return yaml.safe_load((REPO / ".github/workflows/ci.yml").read_text(encoding="utf-8"))["jobs"]["hook-binaries"]


def _run_job_steps(tmp_path, ref_type):
    """The job's build steps as written, run here with the tag's environment."""
    steps = _job()["steps"]
    build = next(s for s in steps if "hook-build" in s.get("run", ""))
    package = next(s for s in steps if "hook-plugin" in s.get("run", ""))
    assert steps.index(build) < steps.index(package) and "if" not in build and "if" not in package
    (tmp_path / "hook").symlink_to(REPO / "hook", target_is_directory=True)
    shutil.copy(REPO / "pyproject.toml", tmp_path / "pyproject.toml")
    script = "set -eo pipefail\n" + build["run"] + '\nset -a; . "$GITHUB_ENV"; set +a\n' + package["run"]
    script = script.replace("uv run mcm-engine", f'"{sys.executable}" -m mcm_engine.cli')
    env = {**os.environ, "GITHUB_REF_TYPE": ref_type, "GITHUB_REF_NAME": "v9.9.9", "GITHUB_SHA": "0123456789abcdef",
           "GITHUB_REPOSITORY": "unxmaal/mcm-engine", "GITHUB_ENV": str(tmp_path / "github.env"),
           "PYTHONPATH": str(REPO / "src")}
    (tmp_path / "github.env").write_text("", encoding="utf-8")
    p = subprocess.run(["bash", "-c", script], cwd=str(tmp_path), env=env, capture_output=True, text=True)
    assert p.returncode == 0, p.stdout[-2000:] + p.stderr[-2000:]
    return steps


@pytest.mark.skipif(sys.platform == "win32" or shutil.which("bash") is None, reason="the job runs on ubuntu under bash")
def test_the_tag_build_attaches_six_zips_and_a_marketplace_that_points_at_the_release(tmp_path):
    steps = _run_job_steps(tmp_path, "tag")
    base = "https://github.com/unxmaal/mcm-engine/releases/download/v9.9.9"
    market = json.loads((tmp_path / "plugins" / "marketplace.json").read_text(encoding="utf-8"))
    version = (REPO / "pyproject.toml").read_text(encoding="utf-8").split('version = "', 1)[1].split('"', 1)[0]
    assert [e["version"] for e in market["plugins"]] == [version] * 6
    for entry, target in zip(market["plugins"], hookbin.TARGETS):
        zipname = _name(*target) + ".zip"
        digest = hashlib.sha256((tmp_path / "plugins" / zipname).read_bytes()).hexdigest()
        assert entry["source"] == {"source": "archive", "url": f"{base}/{zipname}", "sha256": digest}
        with zipfile.ZipFile(tmp_path / "plugins" / zipname) as z:
            assert z.read(f"libexec/{_exe(target[0])}") == (tmp_path / "dist" / hookbin.asset_name(*target)).read_bytes()
    upload = next(s for s in steps if "gh release upload" in s.get("run", ""))
    assert upload["if"] == "github.ref_type == 'tag'"
    (line,) = [l for l in upload["run"].splitlines() if "gh release upload" in l]
    globs = line.split('"$GITHUB_REF_NAME"', 1)[1].replace("--clobber", "")
    p = subprocess.run(["bash", "-c", f"printf '%s\\n' {globs}"], cwd=str(tmp_path), capture_output=True, text=True)
    sent = sorted(p.stdout.split())
    assert sent == sorted(
        [f"dist/{hookbin.asset_name(*t)}" for t in hookbin.TARGETS] + ["dist/SHA256SUMS"]
        + [f"plugins/{_name(*t)}.zip" for t in hookbin.TARGETS]
        + [f"plugins/{hookbin.PLUGIN_SUMS}", "plugins/marketplace.json"])
    assert len({Path(s).name for s in sent}) == len(sent)
    assert all((tmp_path / s).is_file() for s in sent)


@pytest.mark.skipif(sys.platform == "win32" or shutil.which("bash") is None, reason="the job runs on ubuntu under bash")
def test_a_pull_request_build_packages_twice_and_compares(tmp_path):
    steps = _run_job_steps(tmp_path, "branch")
    package = next(s for s in steps if "hook-plugin" in s.get("run", ""))
    assert package["run"].count("hook-plugin") == 2 and "cmp " in package["run"]
    assert (tmp_path / "plugins" / ".claude-plugin" / "marketplace.json").is_file()
    assert not (tmp_path / "plugins" / "marketplace.json").exists()
    manifest = json.loads((tmp_path / "plugins" / "mcm-hook-linux-amd64" / ".claude-plugin" / "plugin.json").read_text())
    assert manifest["version"].endswith("+0123456")
    artifact = next(s for s in steps if "upload-artifact" in str(s.get("uses", "")))
    assert "dist/" in artifact["with"]["path"] and "plugins/" in artifact["with"]["path"]


PLAIN_ONLY = {"hook", "session-start", "session-end", "pre-compact", "user-prompt-submit", "post-tool-use-failure"}


class _Counter:
    """A local server that counts what reaches it and answers nothing useful."""

    def __enter__(self):
        import http.server
        import threading
        hits = self.hits = []

        class H(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                hits.append(self.path)
                self.send_response(500)
                self.end_headers()

            def log_message(self, *a):
                pass

        self.server = http.server.HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/mcp"
        return self

    def __exit__(self, *a):
        self.server.shutdown()
        self.server.server_close()


def _events(cwd):
    bench = hookbin._bench_events(cwd)
    events = {name: bench[name][0] for name in PLAIN_ONLY | {"prepare"}}
    events["stop"] = bench["prepared stop"][0]
    events["subagent-start"] = bench["prepared subagent-start"][0]
    events["subagent-stop"] = bench["prepared subagent-stop"][0]
    events["cognition-wake"] = {"session_id": "bench", "cwd": str(cwd), "hook_event_name": "UserPromptSubmit", "prompt": "tidy"}
    return events


def _run_in_fresh_project(host, root, args, extra):
    """One hook call in a project seeded the same way every time: stdout and the files it left."""
    if root.exists():
        shutil.rmtree(root)
    (root / ".git").mkdir(parents=True)
    env = {k: v for k, v in os.environ.items() if not k.startswith(("MCM_", "CLAUDE"))}
    env.update(HOME=str(root), USERPROFILE=str(root))
    (root / "transcript.jsonl").write_text(json.dumps({"type": "user", "message": {"content": "Write a Dockerfile"}}) + "\n",
                                           encoding="utf-8", newline="\n")
    hookbin._full_candidates(root)
    hookbin._parent_session(root, [str(host)], env)
    before = {p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file()}
    event = _events(root)[args[-1]]
    p = subprocess.run([str(host), *args], input=json.dumps(event).encode("utf-8"), capture_output=True, env={**env, **extra})
    assert p.returncode == 0 and p.stderr == b""
    after = {p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file() and not p.name.endswith(".lock")}
    return p.stdout, after - before


def _plugin_calls(wake):
    plan = hookbin.hook_plan(True, wake)
    return [(mine["args"], theirs["args"]) for event in plan
            for mine, theirs in zip(hookbin.plugin_plan(plan)[event], plan[event])]


@pytest.mark.parametrize("wake", [False, True])
def test_with_the_switch_off_the_plugin_form_is_the_plain_hook_and_the_rest_do_nothing(dist, tmp_path, wake):
    host = dist / hookbin.asset_name(*hookbin.host_target())
    said = wrote = 0
    with _Counter() as server:
        for mine, theirs in _plugin_calls(wake):
            off = {"MCM_MCP_URL": server.url, "MCM_PREPARED": "0"}
            server.hits.clear()
            out, files = _run_in_fresh_project(host, tmp_path / "p", mine, off)
            if mine[-1] in PLAIN_ONLY:
                asked = len(server.hits)
                server.hits.clear()
                want = _run_in_fresh_project(host, tmp_path / "p", [mine[-1]], off)
                assert (out, files, asked) == (*want, len(server.hits)), mine
                said += bool(out)
                wrote += bool(files)
            else:
                assert (out, files, server.hits) == (b"", set(), []), mine
            for word in ("off", "no", "false", "maybe"):
                assert _run_in_fresh_project(host, tmp_path / "p", mine, {**off, "MCM_PREPARED": word}) == (out, files), (mine, word)
            option = {"MCM_MCP_URL": server.url, "CLAUDE_PLUGIN_OPTION_PREPARED": "0"}
            assert _run_in_fresh_project(host, tmp_path / "p", mine, option) == (out, files), mine
    assert said >= 1 and wrote >= 3


@pytest.mark.parametrize("wake", [False, True])
@pytest.mark.parametrize("env", [{}, {"MCM_PREPARED": ""}, {"CLAUDE_PLUGIN_OPTION_PREPARED": ""}, {"MCM_PREPARED": "1"},
                                 {"CLAUDE_PLUGIN_OPTION_PREPARED": "1"}])
def test_the_plugin_form_is_the_prepared_hook_unless_switched_off(dist, tmp_path, wake, env):
    host = dist / hookbin.asset_name(*hookbin.host_target())
    differs = 0
    for mine, theirs in _plugin_calls(wake):
        got = _run_in_fresh_project(host, tmp_path / "p", mine, env)
        assert got == _run_in_fresh_project(host, tmp_path / "p", theirs, {}), (mine, theirs)
        differs += got != _run_in_fresh_project(host, tmp_path / "p", mine, {"MCM_PREPARED": "0"})
    assert differs >= 4


def test_a_hook_wired_the_plain_way_stays_plain_with_no_switch(dist, tmp_path):
    host = dist / hookbin.asset_name(*hookbin.host_target())
    for name in ("hook", "stop", "subagent-start", "session-start"):
        assert _run_in_fresh_project(host, tmp_path / "p", [name], {}) == \
            _run_in_fresh_project(host, tmp_path / "p", [name], {"MCM_PREPARED": "0"}), name


def test_the_prepared_option_says_what_it_turns_on():
    doc = _switches()
    (option,) = [o for o in doc["options"] if o["name"] == "PREPARED"]
    assert "already" not in option["description"] and "0 turns" in option["description"]
    assert all(s["on_by_default"] for s in doc["stages"] if s["switch"] == "PREPARED")
    assert not any(s["on_by_default"] for s in doc["stages"] if s["switch"] in ("COGNITION", "FEEDBACK"))
    assert all("plugin" in s["values"] for s in doc["stages"] if s["switch"] == "PREPARED")
