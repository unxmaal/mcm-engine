"""#285 / #166: the opencode adapter loads as a v2 plugin, passes the hook what
opencode really sends, and acts on what the hook really answers."""
from __future__ import annotations

import io
import json
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from mcm_engine.hooks import mcp_enforcement
from mcm_engine.hooks.clients import normalize_event
from mcm_engine.hooks.lessons import action_terms
from mcm_engine.hooks.mcp_enforcement import _consequential_op, _normalize_builtin_tool

from .test_hook_prepared_297 import _run, binary, needs_go  # noqa: F401

ADAPTER = Path(__file__).resolve().parents[1] / "examples" / "opencode" / "mcp-enforcement.js"

# Shapes recorded from opencode 2.2.5 with a probe plugin.
V2_WRITE = {"tool": "write", "input": {"path": "/w/src/serving_lease.py", "content": "x"}}
V2_EDIT = {"tool": "edit", "input": {"path": "/w/src/serving_lease.py", "oldString": "a",
                                     "newString": "b"}}
V2_SHELL = {"tool": "shell", "input": {"command": "git add -A"}}


def _event(tmp_path, shape):
    (tmp_path / ".git").mkdir(exist_ok=True)
    return {"tool_name": shape["tool"], "session_id": "ses_1", "cwd": str(tmp_path),
            "tool_input": dict(shape["input"])}


def _run_main(event):
    out, err = io.StringIO(), io.StringIO()
    with patch.object(sys, "stdin", io.StringIO(json.dumps(event))), \
            patch.object(sys, "stdout", out), patch.object(sys, "stderr", err):
        rc = mcp_enforcement.main()
    return rc, out.getvalue(), err.getvalue()


@pytest.mark.parametrize("name, want", [("shell", "bash"), ("Shell", "bash"),
                                        ("patch", "apply_patch"), ("write", "write")])
def test_opencode_tool_names_are_known(name, want):
    assert _normalize_builtin_tool(name) == want


def test_normalize_event_maps_names_and_keys():
    ev = normalize_event({"tool_name": "shell", "tool_input": {"command": "ls"}})
    assert ev["tool_name"] == "bash"
    ev = normalize_event({"tool_name": "edit", "tool_input": {"filePath": "/w/a.py"}})
    assert ev["tool_input"]["file_path"] == "/w/a.py"
    ev = normalize_event({"tool_name": "Edit", "tool_input": {"file_path": "/w/a.py"}})
    assert ev == {"tool_name": "Edit", "tool_input": {"file_path": "/w/a.py"}}
    assert normalize_event({"tool_name": "x", "tool_input": "junk"})["tool_input"] == "junk"


@pytest.mark.parametrize("shape", [V2_WRITE, V2_EDIT])
def test_a_v2_file_write_is_consequential_with_its_stem(tmp_path, shape):
    ev = normalize_event(_event(tmp_path, shape))
    assert _consequential_op(ev["tool_name"], ev) == (True, "serving_lease")


def test_a_v1_file_path_key_is_read(tmp_path):
    ev = normalize_event({"tool_name": "edit", "tool_input": {"filePath": "/w/tracker.py"}})
    assert _consequential_op(ev["tool_name"], ev) == (True, "tracker")


def test_a_v2_shell_command_is_classified(tmp_path):
    ev = normalize_event({"tool_name": "shell", "tool_input": {"command": "kubectl delete pod x"}})
    assert _consequential_op(ev["tool_name"], ev)[0] is True
    assert action_terms(ev["tool_name"], ev["tool_input"]).query


def test_the_python_hook_ships_no_deny_and_lets_an_opencode_shell_command_through(tmp_path, monkeypatch):
    monkeypatch.setenv("MCM_COVERAGE_GATE", "0")
    rc, out, _ = _run_main(_event(tmp_path, V2_SHELL))
    assert (rc, out) == (0, "")


@needs_go
def test_a_stored_deny_row_stops_an_opencode_shell_command_in_the_go_hook(binary, tmp_path):
    from mcm_engine.eval.hook_contract import stored_rules_document

    rows = tmp_path / "rows.json"
    rows.write_text(json.dumps(stored_rules_document(ADAPTER.parents[1] / "hook-rules" / "stored-house-rules.json")),
                    encoding="utf-8")
    p = _run(binary, ["hook"], _event(tmp_path, V2_SHELL), {"MCM_RULES_FILE": str(rows), "MCM_COVERAGE_GATE": "0",
                                                           "MCM_LESSONS": "0"})
    assert p.returncode == 0
    hso = json.loads(p.stdout)["hookSpecificOutput"]
    assert hso["permissionDecision"] == "deny" and "git-add-all" in hso["permissionDecisionReason"]


# --- the adapter itself, under node ---------------------------------------

node = shutil.which("node")
needs_node = pytest.mark.skipif(node is None, reason="node not installed")

DRIVER = r"""
import plugin, * as mod from %(adapter)s;
const calls = [];
const ctx = {
  location: { directory: %(cwd)s },
  tool: { hook: async (name, fn) => { calls.push(["hook", name]); if (name === "execute.before") ctx._fn = fn; } },
  session: { instructions: { entry: {
    put: async (a) => calls.push(["put", a]),
    remove: async (a) => calls.push(["remove", a]),
  } } },
  permission: { assert: async (a) => { calls.push(["assert", a.action]); if (%(refuse)s) throw new Error("user said no"); } },
};
const out = { id: plugin.id, hasSetup: typeof plugin.setup, hasServer: typeof plugin.server, results: [] };
await plugin.setup(ctx);
for (const ev of %(events)s) {
  try { await ctx._fn(ev); out.results.push("ran"); }
  catch (e) { out.results.push("blocked: " + e.message); }
}
const v1 = await plugin.server({ directory: %(cwd)s });
try { await v1["tool.execute.before"]({ tool: "edit", sessionID: "s" }, { args: { filePath: "/w/v1.py" } }); out.v1 = "ran"; }
catch (e) { out.v1 = "blocked: " + e.message; }
out.calls = calls;
console.log(JSON.stringify(out));
"""

FAKE_HOOK = """#!%(py)s
import json, os, sys
ev = json.load(sys.stdin)
with open(os.environ["FAKE_SEEN"], "a") as f:
    f.write(json.dumps({"argv": sys.argv[1:], "event": ev}) + "\\n")
answers = json.load(open(os.environ["FAKE_ANSWERS"]))
ans = answers.get(ev["tool_name"])
if ans is not None:
    print(json.dumps({"hookSpecificOutput": dict(ans, hookEventName="PreToolUse")}))
"""


def _drive(tmp_path, answers, events, refuse=False):
    adapter = tmp_path / "adapter.mjs"
    adapter.write_text(ADAPTER.read_text())
    hook = tmp_path / "fake-hook"
    hook.write_text(FAKE_HOOK % {"py": sys.executable})
    hook.chmod(hook.stat().st_mode | stat.S_IXUSR)
    (tmp_path / "answers.json").write_text(json.dumps(answers))
    seen = tmp_path / "seen.jsonl"
    driver = tmp_path / "driver.mjs"
    driver.write_text(DRIVER % {
        "adapter": json.dumps(str(adapter)), "cwd": json.dumps(str(tmp_path)),
        "events": json.dumps(events), "refuse": "true" if refuse else "false"})
    env = dict(os.environ, MCM_HOOK_BIN=str(hook), FAKE_SEEN=str(seen),
               FAKE_ANSWERS=str(tmp_path / "answers.json"))
    p = subprocess.run([node, str(driver)], capture_output=True, text=True, env=env, timeout=60)
    assert p.returncode == 0, p.stderr
    sent = [json.loads(l) for l in seen.read_text().splitlines()] if seen.exists() else []
    return json.loads(p.stdout.strip().splitlines()[-1]), sent


def _ev(shape, sid="ses_1"):
    return {"tool": shape["tool"], "sessionID": sid, "agent": "build", "messageID": "m",
            "id": "c", "input": shape["input"]}


@needs_node
def test_the_adapter_is_a_v2_plugin_and_keeps_the_v1_form(tmp_path):
    out, _ = _drive(tmp_path, {}, [])
    assert out["id"] == "mcm-engine.enforcement"
    assert out["hasSetup"] == "function" and out["hasServer"] == "function"
    assert ["hook", "execute.before"] in out["calls"]


@needs_node
def test_the_hook_gets_the_tool_its_arguments_session_and_directory(tmp_path):
    _, sent = _drive(tmp_path, {}, [_ev(V2_SHELL), _ev(V2_WRITE)])
    assert sent[0]["argv"] == ["hook"]
    assert sent[0]["event"] == {"tool_name": "shell", "session_id": "ses_1",
                                "cwd": str(tmp_path), "tool_input": {"command": "git add -A"}}
    assert sent[1]["event"]["tool_input"]["path"] == "/w/src/serving_lease.py"
    # the v1 form reads arguments from the second parameter
    assert sent[-1]["event"]["tool_input"] == {"filePath": "/w/v1.py"}


@needs_node
def test_a_deny_stops_the_tool_with_the_hooks_reason(tmp_path):
    answers = {"shell": {"permissionDecision": "deny",
                         "permissionDecisionReason": "stage the named files"}}
    out, _ = _drive(tmp_path, answers, [_ev(V2_SHELL), _ev(V2_WRITE)])
    assert out["results"] == ["blocked: stage the named files", "ran"]


@needs_node
def test_context_reaches_the_session_and_is_cleared_when_the_hook_goes_quiet(tmp_path):
    answers = {"write": {"additionalContext": "Lessons matching this action: X"}}
    out, _ = _drive(tmp_path, answers, [_ev(V2_WRITE), _ev(V2_SHELL), _ev(V2_SHELL)])
    assert out["results"] == ["ran", "ran", "ran"]
    puts = [c for c in out["calls"] if c[0] == "put"]
    assert puts == [["put", {"sessionID": "ses_1", "key": "mcm-engine",
                             "value": "Lessons matching this action: X"}]]
    assert [c for c in out["calls"] if c[0] == "remove"] == [
        ["remove", {"sessionID": "ses_1", "key": "mcm-engine"}]]


@needs_node
def test_an_ask_goes_to_the_permission_rules_and_a_refusal_stops_the_tool(tmp_path):
    answers = {"edit": {"permissionDecision": "ask", "permissionDecisionReason": "STOP. Search."}}
    out, _ = _drive(tmp_path, answers, [_ev(V2_EDIT)])
    assert out["results"] == ["ran"]
    assert ["assert", "mcm_consult"] in out["calls"]
    assert any(c[0] == "put" and c[1]["value"] == "STOP. Search." for c in out["calls"])
    out, _ = _drive(tmp_path, answers, [_ev(V2_EDIT)], refuse=True)
    assert out["results"] == ["blocked: user said no"]


@needs_node
def test_a_missing_hook_binary_lets_the_tool_run(tmp_path):
    adapter = tmp_path / "adapter.mjs"
    adapter.write_text(ADAPTER.read_text())
    driver = tmp_path / "d.mjs"
    driver.write_text(
        f"import p from {json.dumps(str(adapter))};\n"
        "const ctx={location:{directory:'/'},tool:{hook:async(n,f)=>{if(n==='execute.before')ctx.f=f}},"
        "session:{instructions:{entry:{put:async()=>{},remove:async()=>{}}}},"
        "permission:{assert:async()=>{}}};\n"
        "await p.setup(ctx); await ctx.f({tool:'shell',sessionID:'s',input:{command:'ls'}});"
        "console.log('ran');\n")
    p = subprocess.run([node, str(driver)], capture_output=True, text=True, timeout=60,
                       env=dict(os.environ, MCM_HOOK_BIN=str(tmp_path / "nope")))
    assert p.returncode == 0 and p.stdout.strip() == "ran", p.stderr
