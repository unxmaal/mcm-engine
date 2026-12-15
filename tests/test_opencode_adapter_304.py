"""The opencode adapter drives the Go hook and passes the prepared-mode events opencode has (#304)."""
from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

ADAPTER = Path(__file__).resolve().parents[1] / "examples" / "opencode" / "mcp-enforcement.js"
node = shutil.which("node")
pytestmark = pytest.mark.skipif(node is None or sys.platform == "win32", reason="needs node and a #! script")

DRIVER = r"""
import plugin from %(adapter)s;
const calls = [];
const hooks = {};
const ctx = {
  location: { directory: %(cwd)s },
  tool: { hook: async (name, fn) => { hooks["tool." + name] = fn; } },
  session: {
    hook: async (name, fn) => { hooks["session." + name] = fn; },
    instructions: { entry: {
      put: async (a) => calls.push(["put", a]),
      remove: async (a) => calls.push(["remove", a]),
    } },
  },
  permission: { assert: async () => {} },
};
await plugin.setup(ctx);
const out = { registered: Object.keys(hooks).sort(), results: [] };
for (const [name, ev] of %(events)s) {
  try { await hooks[name](ev); out.results.push("ran"); }
  catch (e) { out.results.push("blocked: " + e.message); }
}
out.calls = calls;
console.log(JSON.stringify(out));
"""

FAKE_GO = """#!%(py)s
import json, os, sys
if sys.argv[1:] == ["version"]:
    print("mcm-hook 9.9.9-fake")
    sys.exit(0)
ev = json.load(sys.stdin)
with open(os.environ["FAKE_SEEN"], "a") as f:
    f.write(json.dumps({"argv": sys.argv[1:], "event": ev}) + "\\n")
ans = json.load(open(os.environ["FAKE_ANSWERS"])).get(" ".join(sys.argv[1:]))
if ans is not None:
    print(json.dumps({"hookSpecificOutput": ans}))
"""

FAKE_PYTHON = """#!%(py)s
import json, os, sys
ev = json.load(sys.stdin)
with open(os.environ["FAKE_SEEN"], "a") as f:
    f.write(json.dumps({"argv": sys.argv[1:], "event": ev}) + "\\n")
"""

PROMPT = {"sessionID": "ses_1", "messageID": "m1", "prompt": {"text": "Write a Dockerfile", "files": []}, "delivery": "steer"}
BEFORE = {"tool": "shell", "sessionID": "ses_1", "agent": "build", "messageID": "m", "id": "c", "input": {"command": "ls"}}
AFTER_OK = {**BEFORE, "status": "completed", "result": {
    "output": {"exit": 0, "output": "a\n"}, "content": [{"type": "text", "text": "a\n"}], "metadata": {"exit": 0}}}
AFTER_BAD = {**BEFORE, "input": {"command": "frob"}, "status": "completed", "result": {
    "output": {"exit": 127, "output": "sh: frob: command not found\n"},
    "content": [{"type": "text", "text": "sh: frob: command not found\n"}, {"type": "text", "text": "Exited with code 127"}],
    "metadata": {"exit": 127}}}


def _drive(tmp_path, events, answers=None, script=FAKE_GO, env=None):
    adapter = tmp_path / "adapter.mjs"
    adapter.write_text(ADAPTER.read_text())
    hook = tmp_path / "bin" / "mcm-hook"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text(script % {"py": sys.executable})
    hook.chmod(hook.stat().st_mode | stat.S_IXUSR)
    (tmp_path / "answers.json").write_text(json.dumps(answers or {}))
    seen = tmp_path / "seen.jsonl"
    driver = tmp_path / "driver.mjs"
    driver.write_text(DRIVER % {"adapter": json.dumps(str(adapter)), "cwd": json.dumps(str(tmp_path)),
                                "events": json.dumps(events)})
    base = {k: v for k, v in os.environ.items() if k != "MCM_HOOK_BIN"}
    full = dict(base, FAKE_SEEN=str(seen), FAKE_ANSWERS=str(tmp_path / "answers.json"),
                **(env if env is not None else {"MCM_HOOK_BIN": str(hook)}))
    p = subprocess.run([node, str(driver)], capture_output=True, text=True, env=full, timeout=60)
    assert p.returncode == 0, p.stderr
    sent = [json.loads(l) for l in seen.read_text().splitlines()] if seen.exists() else []
    return json.loads(p.stdout.strip().splitlines()[-1]), sent


def _by(sent):
    return {" ".join(s["argv"]): s["event"] for s in sent}


def test_the_adapter_listens_to_the_prompt_and_to_both_ends_of_a_tool_call(tmp_path):
    out, _ = _drive(tmp_path, [])
    assert out["registered"] == ["session.prompt", "tool.execute.after", "tool.execute.before"]


def test_a_tool_call_goes_to_the_go_hook_in_the_form_the_switch_decides(tmp_path):
    answers = {"plugin hook": {"permissionDecision": "deny", "permissionDecisionReason": "stage the named files"}}
    out, sent = _drive(tmp_path, [["tool.execute.before", BEFORE]], answers)
    assert out["results"] == ["blocked: stage the named files"]
    assert sent == [{"argv": ["plugin", "hook"], "event": {
        "hook_event_name": "PreToolUse", "tool_name": "shell", "session_id": "ses_1", "cwd": str(tmp_path),
        "tool_input": {"command": "ls"}}}]


def test_the_first_prompt_starts_the_session_then_every_prompt_is_submitted_and_prepared(tmp_path):
    answers = {"plugin session-start": {"additionalContext": "Still failing: test_x"},
               "plugin user-prompt-submit": {"additionalContext": "MCM observation: basis changed"}}
    out, sent = _drive(tmp_path, [["session.prompt", PROMPT], ["session.prompt", PROMPT]], answers)
    assert out["results"] == ["ran", "ran"]
    order = [" ".join(s["argv"]) for s in sent]
    assert order.count("plugin session-start") == 1 and order[0] == "plugin session-start"
    assert order.count("plugin user-prompt-submit") == 2 and order.count("plugin prepare") == 2
    by = _by(sent)
    assert by["plugin session-start"] == {"hook_event_name": "SessionStart", "source": "startup",
                                            "session_id": "ses_1", "cwd": str(tmp_path)}
    want = {"hook_event_name": "UserPromptSubmit", "prompt": "Write a Dockerfile", "session_id": "ses_1", "cwd": str(tmp_path)}
    assert by["plugin user-prompt-submit"] == want and by["plugin prepare"] == want
    puts = [c[1] for c in out["calls"] if c[0] == "put"]
    assert {"sessionID": "ses_1", "key": "mcm-engine.session", "value": "Still failing: test_x"} in puts
    assert {"sessionID": "ses_1", "key": "mcm-engine.prompt", "value": "MCM observation: basis changed"} in puts
    assert len(puts) == 2


def test_a_finished_tool_call_is_prepared_in_the_background(tmp_path):
    out, sent = _drive(tmp_path, [["tool.execute.after", AFTER_OK]])
    assert out["results"] == ["ran"]
    assert [s["argv"] for s in sent] == [["plugin", "prepare"]]
    assert sent[0]["event"] == {"hook_event_name": "PostToolUse", "tool_name": "shell", "session_id": "ses_1",
                                "cwd": str(tmp_path), "tool_input": {"command": "ls"},
                                "tool_response": "a\n"}


def test_a_failed_tool_call_is_reported_with_its_error_and_the_answer_reaches_the_session(tmp_path):
    answers = {"plugin post-tool-use-failure": {"additionalContext": "Seen before: install frob first"}}
    out, sent = _drive(tmp_path, [["tool.execute.after", AFTER_BAD]], answers)
    by = _by(sent)
    assert set(by) == {"plugin post-tool-use-failure", "plugin prepare"}
    assert by["plugin post-tool-use-failure"] == {
        "hook_event_name": "PostToolUseFailure", "tool_name": "shell", "session_id": "ses_1", "cwd": str(tmp_path),
        "tool_input": {"command": "frob"}, "error": "Exit code 127\nsh: frob: command not found\nExited with code 127"}
    assert ["put", {"sessionID": "ses_1", "key": "mcm-engine.failure", "value": "Seen before: install frob first"}] in out["calls"]


def test_a_tool_that_threw_is_a_failure_too(tmp_path):
    event = {**BEFORE, "status": "error", "error": "permission denied"}
    _, sent = _drive(tmp_path, [["tool.execute.after", event]])
    assert _by(sent)["plugin post-tool-use-failure"]["error"] == "permission denied"


def test_a_hook_that_is_not_the_go_binary_gets_only_the_tool_call_as_before(tmp_path):
    events = [["session.prompt", PROMPT], ["tool.execute.before", BEFORE], ["tool.execute.after", AFTER_BAD]]
    out, sent = _drive(tmp_path, events, script=FAKE_PYTHON)
    assert out["results"] == ["ran", "ran", "ran"]
    assert sent == [{"argv": ["hook"], "event": {"tool_name": "shell", "session_id": "ses_1", "cwd": str(tmp_path),
                                                 "tool_input": {"command": "ls"}}}]


def test_with_no_setting_the_go_binary_on_the_path_is_used(tmp_path):
    env = {"PATH": f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}"}
    _, sent = _drive(tmp_path, [["tool.execute.before", BEFORE]], env=env)
    assert [s["argv"] for s in sent] == [["plugin", "hook"]]


def test_with_no_go_binary_anywhere_mcm_engine_is_run_as_before(tmp_path):
    fallback = tmp_path / "old"
    fallback.mkdir()
    engine = fallback / "mcm-engine"
    engine.write_text(FAKE_PYTHON % {"py": sys.executable})
    engine.chmod(engine.stat().st_mode | stat.S_IXUSR)
    quiet = [d for d in os.environ["PATH"].split(os.pathsep) if not (Path(d) / "mcm-hook").exists()
             and not (Path(d) / "mcm-engine").exists()]
    env = {"PATH": os.pathsep.join([str(fallback), *quiet])}
    events = [["session.prompt", PROMPT], ["tool.execute.before", BEFORE]]
    out, sent = _drive(tmp_path, events, env=env)
    assert out["results"] == ["ran", "ran"]
    assert [s["argv"] for s in sent] == [["hook"]]


def test_with_nothing_installed_every_event_passes(tmp_path):
    quiet = [d for d in os.environ["PATH"].split(os.pathsep) if not (Path(d) / "mcm-hook").exists()
             and not (Path(d) / "mcm-engine").exists()]
    events = [["session.prompt", PROMPT], ["tool.execute.before", BEFORE], ["tool.execute.after", AFTER_BAD]]
    out, sent = _drive(tmp_path, events, env={"PATH": os.pathsep.join(quiet)})
    assert out["results"] == ["ran", "ran", "ran"] and sent == [] and out["calls"] == []
