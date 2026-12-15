"""#301 part C: `cognition status` says how a project is set up without changing it or showing a secret."""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

import pytest

from mcm_engine import cognition_ops as ops
from mcm_engine import hookbin

from .test_cognition_report_301 import EVENTS, T, opp, said, write
from .test_hook_prepared_297 import _run, binary, needs_go  # noqa: F401

REPO = Path(__file__).resolve().parents[1]
SECRET = "SENTINEL-s3cr3t-9f2c"
LEDGER = ".claude/mcm-cognition.json"
SCAN = ".claude/mcm-picture/cognition.json"


def tree(root: Path) -> str:
    h = hashlib.sha256()
    for p in sorted(root.rglob("*")):
        st = p.lstat()
        h.update(f"{p.relative_to(root).as_posix()}|{st.st_mode}|{st.st_mtime_ns}|".encode("utf-8"))
        h.update(p.read_bytes() if p.is_file() else b"/")
    return h.hexdigest()


def run(root: Path, *args, **env):
    base = {k: v for k, v in os.environ.items() if not k.startswith(("MCM_", "CLAUDE"))}
    return subprocess.run([sys.executable, "-m", "mcm_engine.cli", "cognition", "status", "--cwd", str(root), *args],
                          capture_output=True, text=True, encoding="utf-8", cwd=str(REPO),
                          env={**base, "HOME": str(root.parent), "USERPROFILE": str(root.parent), **env})


def status(root: Path, **env) -> dict:
    p = run(root, "--json", **env)
    assert p.returncode == 0, p.stderr
    return json.loads(p.stdout)


@pytest.fixture
def proj(tmp_path):
    root = (tmp_path / "home" / "synthetic-proj").resolve()
    (root / ".git").mkdir(parents=True)
    return root


def wire(root: Path, binary: Path, **kw) -> None:
    (root / ".claude").mkdir(exist_ok=True)
    (root / ".claude" / "settings.json").write_text(json.dumps(hookbin.settings_snippet(binary, **kw)), encoding="utf-8")


def fake_binary(root: Path) -> Path:
    path = root.parent / "bin" / "mcm-hook"
    path.parent.mkdir(exist_ok=True)
    path.write_bytes(b"#!/bin/sh\n")
    path.chmod(0o755)
    return path


def test_off_is_the_default_and_live_is_only_the_word_live(proj):
    assert status(proj)["mode"] == {"effective": "off", "valid": True, "set": False}
    assert status(proj, MCM_COGNITION="off")["mode"] == {"effective": "off", "valid": True, "set": True}
    assert status(proj, MCM_COGNITION=" Live ")["mode"] == {"effective": "live", "valid": True, "set": True}
    assert "mode: live" in run(proj, MCM_COGNITION="live").stdout
    assert "mode: off" in run(proj).stdout


def test_an_invalid_mode_is_off_and_said_to_be_invalid_without_echoing_it(proj):
    assert status(proj, MCM_COGNITION="on")["mode"] == {"effective": "off", "valid": False, "set": True}
    p = run(proj, MCM_COGNITION=SECRET)
    assert p.returncode == 0 and "not valid" in p.stdout and SECRET not in p.stdout


def test_the_project_name_is_the_setting_or_the_folder_cut_as_the_hook_cuts_it(proj):
    assert status(proj)["project"] == {"name": "synthetic-proj", "source": "folder"}
    assert status(proj, MCM_COGNITION_PROJECT=" kb-name ")["project"] == {"name": "kb-name", "source": "MCM_COGNITION_PROJECT"}
    assert status(proj, MCM_COGNITION_PROJECT="é" * 100)["project"]["name"] == "é" * 64
    (proj / "src").mkdir()
    deep = json.loads(run(proj / "src", "--json").stdout)
    assert deep["root"] == str(proj) and deep["project"]["name"] == "synthetic-proj"


def test_an_unwired_project_says_so(proj):
    wiring = status(proj)["wiring"]
    assert wiring == {"settings_file": str(proj / ".claude" / "settings.json"), "found": False, "prompt_hook": False,
                      "prepare": False, "wake": False, "binary": "", "binary_exists": None, "checked": [],
                      "unreadable": []}
    assert "not wired" in run(proj).stdout
    wire(proj, fake_binary(proj))
    plain = status(proj)["wiring"]
    assert (plain["found"], plain["prompt_hook"], plain["prepare"], plain["wake"]) == (True, False, False, False)
    (proj / ".claude" / "settings.json").write_text("{broken", encoding="utf-8")
    broken = status(proj)["wiring"]
    assert broken["prompt_hook"] is False and broken["found"] is True and broken["checked"] == []
    assert broken["unreadable"] == [str(proj / ".claude" / "settings.json")]
    text = run(proj).stdout
    assert "is not JSON this can read" in text and "not wired" in text


def test_prepared_wiring_is_recognised_with_and_without_the_wake_hook(proj):
    binary = fake_binary(proj)
    wire(proj, binary, prepared=True)
    wiring = status(proj)["wiring"]
    assert wiring == {"settings_file": str(proj / ".claude" / "settings.json"), "found": True, "prompt_hook": True,
                      "prepare": True, "wake": False, "binary": binary.as_posix(), "binary_exists": True,
                      "checked": [str(proj / ".claude" / "settings.json")], "unreadable": []}
    wire(proj, binary, prepared=True, wake=True)
    wiring = status(proj)["wiring"]
    assert (wiring["prompt_hook"], wiring["prepare"], wiring["wake"]) == (True, True, True)


@pytest.mark.parametrize("where", ["local", "user"])
def test_wiring_in_the_local_or_the_user_settings_counts_and_is_named(proj, where):
    binary = fake_binary(proj)
    path = proj / ".claude" / "settings.local.json" if where == "local" else proj.parent / ".claude" / "settings.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(hookbin.settings_snippet(binary, prepared=True, wake=True)), encoding="utf-8")
    (proj / ".claude").mkdir(exist_ok=True)
    (proj / ".claude" / "settings.json").write_text(json.dumps({"permissions": {}}), encoding="utf-8")
    wiring = status(proj)["wiring"]
    assert (wiring["prompt_hook"], wiring["prepare"], wiring["wake"], wiring["binary_exists"]) == (True, True, True, True)
    assert wiring["settings_file"] == str(path) and wiring["found"] is True
    assert set(wiring["checked"]) == {str(proj / ".claude" / "settings.json"), str(path)} and len(wiring["checked"]) == 2
    assert str(path) in run(proj).stdout


def test_a_hook_binary_that_is_not_there_is_reported(proj):
    wire(proj, proj.parent / "bin" / "gone" / "mcm-hook", prepared=True)
    wiring = status(proj)["wiring"]
    assert wiring["prompt_hook"] is True and wiring["binary_exists"] is False and wiring["binary"].endswith("gone/mcm-hook")
    assert "missing" in run(proj).stdout


def test_the_endpoint_is_a_host_and_no_secret_is_ever_printed(proj):
    binary = fake_binary(proj)
    wire(proj, binary, prepared=True)
    settings = proj / ".claude" / "settings.json"
    settings.write_text(settings.read_text(encoding="utf-8").replace(
        f'\\"{binary.as_posix()}\\" prepared user-prompt-submit',
        f'MCM_MCP_TOKEN={SECRET} \\"{binary.as_posix()}\\" prepared user-prompt-submit'), encoding="utf-8")
    assert SECRET in settings.read_text(encoding="utf-8")
    (proj / ".mcp.json").write_text(json.dumps({"mcpServers": {"kb": {
        "type": "http", "url": f"https://user:{SECRET}@kb.example.test:8443/mcp/{SECRET}?token={SECRET}",
        "headers": {"Authorization": f"Bearer {SECRET}", "X-Key": SECRET}}}}), encoding="utf-8")
    write(proj, [opp("c1", 0, "skipped", SECRET), said("c2", 5, "AAAA", "changed_basis", "basis_replaced", 100)])
    env = {"MCM_MCP_TOKEN": SECRET, "MCM_COGNITION": "live"}
    doc = status(proj, **env)
    assert doc["endpoint"] == {"host": "kb.example.test:8443", "scheme": "https", "source": ".mcp.json", "authorization": True}
    assert doc["wiring"]["binary"] == binary.as_posix() and doc["wiring"]["prompt_hook"] is True
    for p in (run(proj, **env), run(proj, "--json", **env)):
        assert p.returncode == 0 and "kb.example.test" in p.stdout
        assert SECRET not in p.stdout and SECRET not in p.stderr and "s3cr3t" not in p.stdout


def test_the_endpoint_from_the_environment_wins_and_none_is_said_plainly(proj):
    assert status(proj)["endpoint"] == {"host": None, "scheme": None, "source": None, "authorization": False}
    assert "no HTTP endpoint" in run(proj).stdout
    doc = status(proj, MCM_MCP_URL="http://127.0.0.1:8765/mcp", MCM_MCP_TOKEN=SECRET)
    assert doc["endpoint"] == {"host": "127.0.0.1:8765", "scheme": "http", "source": "MCM_MCP_URL", "authorization": True}


def test_the_last_scan_the_last_notice_and_what_is_left_of_the_budgets(proj):
    now = time.time()
    (proj / SCAN).parent.mkdir(parents=True)
    (proj / SCAN).write_text(json.dumps({"version": 1, "at": now - 600, "tried": now - 120, "fails": 1, "scans": 9,
                                         "scan": "synthetic", "status": "timeout", "cursor": "1:knowledge:9:0",
                                         "candidates": [{"fingerprint": "a" * 16}, {"fingerprint": "b" * 16}]}), encoding="utf-8")
    (proj / LEDGER).write_text(json.dumps({
        "version": 1, "at": now - 100, "prompts": 12, "last_notice_at": now - 600, "last_notice_prompt": 10,
        "day": [now - 90000, now - 4000, now - 600], "emitted": {}, "dismissed": {},
        "sessions": {"old": {"n": 2, "prompt_at": now - 5000}, "new": {"n": 1, "prompt_at": now - 100}}}), encoding="utf-8")
    doc = status(proj)
    scan, ledger = doc["scan"], doc["ledger"]
    assert (scan["state"], scan["status"], scan["candidates"], scan["fails"]) == ("ok", "timeout", 2, 1)
    assert abs(scan["last_ok_at"] - (now - 600)) < 1 and abs(scan["last_tried_at"] - (now - 120)) < 1
    assert ledger["state"] == "ok" and abs(ledger["last_notice_at"] - (now - 600)) < 1
    assert (ledger["day_left"], ledger["session_left"], ledger["session"]) == (2, 1, "the most recent session")
    assert 1190 <= ledger["cooldown_seconds"] <= 1200 and ledger["cooldown_prompts"] == 2
    text = run(proj).stdout
    assert "timeout" in text and "2 candidates" in text and "2 of 4" in text and "1 of 2" in text


def test_missing_and_broken_state_is_reported_not_raised(proj):
    doc = status(proj)
    assert doc["scan"] == {"file": str(proj / SCAN), "state": "none", "last_ok_at": None, "last_tried_at": None,
                           "status": None, "candidates": None, "fails": None}
    assert doc["ledger"]["state"] == "none" and doc["ledger"]["day_left"] == 4 and doc["ledger"]["session_left"] is None
    assert doc["ledger"]["last_notice_at"] is None and doc["silence"] == {"reason": None, "at": None, "last_decision": None}
    (proj / SCAN).parent.mkdir(parents=True)
    (proj / SCAN).write_text("{broken", encoding="utf-8")
    (proj / LEDGER).write_text(json.dumps({"version": 7}), encoding="utf-8")
    doc = status(proj)
    assert doc["scan"]["state"] == "unreadable" and doc["ledger"]["state"] == "unreadable" and doc["ledger"]["day_left"] is None
    assert run(proj).returncode == 0


def test_the_latest_reason_for_silence_comes_from_the_events(proj):
    write(proj, [opp("c1", 0, "skipped", "no_scan"), opp("c2", 10, "eligible"),
                 said("c2", 10, "AAAA", "changed_basis", "basis_replaced", 100),
                 opp("c3", 20, "skipped", "cooldown_time"), {**opp("c4", 30, "skipped", "later"), "v": 2},
                 opp("c5", 25, "skipped", "subagent")])
    doc = status(proj)
    assert doc["silence"] == {"reason": "cooldown_time", "at": T + 20, "last_decision": "skipped"}
    assert doc["ledger"]["last_notice_at"] == T + 10
    assert "cooldown_time" in run(proj).stdout
    write(proj, [opp("c1", 0, "skipped", "no_scan"), opp("c2", 10, "eligible")])
    assert status(proj)["silence"] == {"reason": "no_scan", "at": T, "last_decision": "eligible"}


@pytest.mark.skipif(os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0), reason="needs file modes")
def test_files_that_cannot_be_written_are_reported(proj):
    assert status(proj)["writable"] == {"state": True, "events": True}
    path = write(proj, [opp("c1", 0, "skipped", "no_scan")])
    path.chmod(0o444)
    assert status(proj)["writable"] == {"state": True, "events": False}
    path.chmod(0o644)
    (proj / ".claude").chmod(0o555)
    try:
        assert status(proj)["writable"] == {"state": False, "events": True}
        assert "cannot be written" in run(proj).stdout
    finally:
        (proj / ".claude").chmod(0o755)


@pytest.mark.parametrize("full", [False, True])
def test_status_changes_nothing_on_disk(proj, full):
    if full:
        wire(proj, fake_binary(proj), prepared=True, wake=True)
        write(proj, [opp("c1", 0, "skipped", "no_scan")])
        (proj / SCAN).parent.mkdir(parents=True)
        (proj / SCAN).write_text(json.dumps({"version": 1, "at": T, "tried": T, "status": "ok", "candidates": []}), encoding="utf-8")
        (proj / LEDGER).write_text(json.dumps({"version": 1, "prompts": 3, "last_notice_at": T, "last_notice_prompt": 2,
                                               "day": [T], "sessions": {"s": {"n": 1, "prompt_at": T}}}), encoding="utf-8")
        (proj / ".mcp.json").write_text(json.dumps({"mcpServers": {"kb": {"type": "http", "url": "http://127.0.0.1:1/mcp"}}}),
                                        encoding="utf-8")
    before = tree(proj.parent)
    for args in ((), ("--json",)):
        assert run(proj, *args, MCM_COGNITION="live").returncode == 0
    assert tree(proj.parent) == before
    if not full:
        assert not (proj / ".claude").exists()


def test_the_budgets_status_reads_are_the_ones_the_hook_enforces():
    src = (REPO / "hook" / "cognition.go").read_text(encoding="utf-8")

    def const(name: str) -> float:
        expr = re.search(rf"^\s*{name}\s*=\s*([0-9.* ]+)$", src, re.M).group(1)
        out = 1.0
        for part in expr.split("*"):
            out *= float(part)
        return out

    assert (ops.PER_SESSION, ops.PER_DAY, ops.GAP_SECONDS, ops.GAP_PROMPTS, ops.DAY_SECONDS, ops.PROJECT_MAX) == (
        const("cogPerSession"), const("cogPerDay"), const("cogGapSeconds"), const("cogGapPrompts"), const("cogDay"),
        const("cogProjectMax"))
    assert ops.LEDGER_VERSION == const("cogVersion")


SEAM = "each-half-verified-against-its-own-spec-the-seam-against-nothing"


def _hook_events(root: Path) -> list[dict]:
    return [e for e in ops.read_events(root / EVENTS) if str(e.get("action", "")).startswith("cognition_")]


@needs_go
@pytest.mark.gauntlet(SEAM, site="env:MCM_COGNITION")
@pytest.mark.parametrize("value", [None, "", "off", "OFF", "live", " Live ", "LIVE\n", "\tlive", "\u00a0live\u2003",
                                   "on", "1", "true", "liv e", "live!"])
def test_status_and_the_go_hook_read_the_mode_the_same_way(binary, proj, value):
    env = {} if value is None else {"MCM_COGNITION": value}
    mode = status(proj, **env)["mode"]
    p = _run(binary, ["prepared", "user-prompt-submit"],
             {"session_id": "s", "cwd": str(proj), "hook_event_name": "UserPromptSubmit", "prompt": "tidy the changelog"},
             {**env, "MCM_KB_RULES": "0", "MCM_LESSONS": "0", "MCM_MCP_URL": "http://127.0.0.1:1/mcp", "HOME": str(proj.parent)})
    assert p.returncode == 0
    logged = _hook_events(proj)
    hook = ("off" if not logged else "invalid" if logged[0].get("reason") == "invalid_mode" else "live")
    assert hook == ("live" if mode["effective"] == "live" else "off" if mode["valid"] else "invalid"), (value, mode, logged)


@needs_go
@pytest.mark.gauntlet(SEAM, site="env:MCM_COGNITION_PROJECT")
@pytest.mark.parametrize("value", [None, "", "   ", " kb-name ", "\u00e9" * 100, "x" * 200, "a b/c"])
def test_status_names_the_project_the_go_hook_sends(binary, proj, value):
    env = {} if value is None else {"MCM_COGNITION_PROJECT": value}
    name = status(proj, **env)["project"]["name"]
    _run(binary, ["prepare"], {"session_id": "s", "cwd": str(proj), "hook_event_name": "UserPromptSubmit", "prompt": "x"},
         {**env, "MCM_COGNITION": "live", "MCM_KB_RULES": "0", "MCM_LESSONS": "0", "MCM_MCP_URL": "http://127.0.0.1:1/mcp",
          "HOME": str(proj.parent)})
    (scan,) = [e for e in _hook_events(proj) if e["action"] == "cognition_scan"]
    assert scan["project"] == name and len(name.encode("utf-8")) <= 128, (value, name, scan)


@pytest.mark.skipif(os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0), reason="needs file modes")
def test_an_events_file_that_cannot_be_read_is_said_to_be_unreadable(proj):
    assert status(proj)["events"] == {"file": str(proj / EVENTS), "state": "none"}
    path = write(proj, [opp("c1", 0, "skipped", "no_scan")])
    assert status(proj)["events"]["state"] == "ok"
    path.chmod(0o000)
    try:
        doc = status(proj)
        assert doc["events"]["state"] == "unreadable" and doc["silence"]["reason"] is None
        assert "cannot be read" in run(proj).stdout
    finally:
        path.chmod(0o644)
