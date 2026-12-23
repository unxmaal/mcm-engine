"""#294: the hook contract runner and the committed corpus.

The runner treats a hook as a black box (argv, stdin, env, files in, stdout,
exit code, state file and event log out), so the same cases judge the Python
hook and the Go binary.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from mcm_engine.eval import hook_contract as hc

REPO = Path(__file__).resolve().parents[1]
CASES = REPO / "tests" / "hook_contract" / "cases"
PY_HOOK = [sys.executable, "-m", "mcm_engine.cli"]


def _fake_hook(tmp_path: Path, body: str) -> list[str]:
    script = tmp_path / "fakehook.py"
    script.write_text(
        "import json, os, sys, time, pathlib, urllib.request\n"
        "cmd = sys.argv[1]\n"
        "event = json.loads(sys.stdin.read() or '{}')\n"
        "cwd = pathlib.Path(event.get('cwd') or os.getcwd())\n"
        + textwrap.dedent(body),
        encoding="utf-8",
    )
    return [sys.executable, "-I", str(script)]


def _case(tmp_path: Path, **over) -> Path:
    case = {"name": "c", "steps": [{"command": "hook", "event": {"cwd": "<cwd>"}}]}
    case.update(over)
    d = tmp_path / "cases"
    d.mkdir(exist_ok=True)
    p = d / f"{case['name']}.json"
    p.write_text(json.dumps(case), encoding="utf-8")
    return p


ECHO = """
print(json.dumps({"cmd": cmd, "tool": event.get("tool_name")}))
"""


def test_a_matching_case_passes(tmp_path):
    p = _case(tmp_path, steps=[{
        "command": "hook", "event": {"cwd": "<cwd>", "tool_name": "Read"},
        "expect": {"exit": 0, "stdout": {"cmd": "hook", "tool": "Read"}, "stderr": ""},
    }])
    r = hc.run_case(hc.load_case(p), _fake_hook(tmp_path, ECHO))
    assert r.ok, r.diffs


def test_a_wrong_stdout_fails_and_names_the_step(tmp_path):
    p = _case(tmp_path, steps=[{
        "command": "hook", "event": {"cwd": "<cwd>", "tool_name": "Read"},
        "expect": {"exit": 0, "stdout": {"cmd": "hook", "tool": "Edit"}, "stderr": ""},
    }])
    r = hc.run_case(hc.load_case(p), _fake_hook(tmp_path, ECHO))
    assert not r.ok
    assert any("step 0" in d and "stdout" in d for d in r.diffs), r.diffs


def test_a_wrong_exit_code_fails(tmp_path):
    p = _case(tmp_path, steps=[{
        "command": "hook", "event": {"cwd": "<cwd>"},
        "expect": {"exit": 0, "stdout": None, "stderr": ""},
    }])
    r = hc.run_case(hc.load_case(p), _fake_hook(tmp_path, "sys.exit(2)\n"))
    assert not r.ok and any("exit" in d for d in r.diffs)


def test_a_step_with_no_expectation_fails_outside_record_mode(tmp_path):
    p = _case(tmp_path)
    r = hc.run_case(hc.load_case(p), _fake_hook(tmp_path, ECHO))
    assert not r.ok and any("no expectation" in d for d in r.diffs)


STATE = """
sp = cwd / ".claude" / "mcp-enforcement-state.json"
state = json.loads(sp.read_text(encoding="utf-8")) if sp.exists() else {}
state["seen"] = state.get("seeded")
state["at"] = time.time()
state["where"] = str(cwd / "x.py")
state["iso"] = time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime())
sp.parent.mkdir(exist_ok=True)
sp.write_text(json.dumps(state), encoding="utf-8")
with open(cwd / ".claude" / "mcp-enforcement-events.jsonl", "a", encoding="utf-8") as f:
    f.write(json.dumps({"ts": time.time(), "action": "warn", "ms": 12.5}) + "\\n")
"""


def test_state_and_events_are_seeded_masked_and_compared(tmp_path):
    p = _case(
        tmp_path,
        state={"seeded": "<now-3600>"},
        steps=[{"command": "hook", "event": {"cwd": "<cwd>"},
                "expect": {"exit": 0, "stdout": None, "stderr": ""}}],
        expect={
            "state": {"seeded": "<now-3600>", "seen": "<now-3600>", "at": "<now>",
                      "where": "<cwd>/x.py", "iso": "<iso>"},
            "events": [{"ts": "<now>", "action": "warn", "ms": "<ms>"}],
        },
    )
    r = hc.run_case(hc.load_case(p), _fake_hook(tmp_path, STATE))
    assert r.ok, r.diffs


def test_a_wrong_state_fails(tmp_path):
    p = _case(
        tmp_path,
        steps=[{"command": "hook", "event": {"cwd": "<cwd>"},
                "expect": {"exit": 0, "stdout": None, "stderr": ""}}],
        expect={"state": {"seen": 1}, "events": []},
    )
    r = hc.run_case(hc.load_case(p), _fake_hook(tmp_path, STATE))
    assert not r.ok
    assert any(d.startswith("state") for d in r.diffs) and any(d.startswith("events") for d in r.diffs)


KB = """
url = os.environ.get("MCM_MCP_URL")
if not url:
    print(json.dumps({"kb": None}))
    sys.exit(0)
def post(payload):
    req = urllib.request.Request(url, data=json.dumps(payload).encode(), method="POST",
        headers={"Content-Type": "application/json", "Accept": "application/json, text/event-stream"})
    with urllib.request.urlopen(req, timeout=5) as r:
        raw = r.read()
        return json.loads(raw) if raw.strip() else None
post({"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {}})
post({"jsonrpc": "2.0", "method": "notifications/initialized"})
out = post({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "search", "arguments": {"query": event.get("q", "")}}})
print(json.dumps({"kb": out["result"]["content"][0]["text"], "url": url}))
"""


def test_the_fake_kb_answers_by_tool_and_match_and_records_requests(tmp_path):
    p = _case(
        tmp_path,
        kb=[{"tool": "search", "match": "uv", "text": "use uv"},
            {"tool": "search", "text": "No results found."}],
        steps=[
            {"command": "hook", "event": {"cwd": "<cwd>", "q": "uv venv"},
             "expect": {"exit": 0, "stdout": {"kb": "use uv", "url": "<kb>"}, "stderr": ""}},
            {"command": "hook", "event": {"cwd": "<cwd>", "q": "other"},
             "expect": {"exit": 0, "stdout": {"kb": "No results found.", "url": "<kb>"}, "stderr": ""}},
        ],
        expect={"requests": [{"tool": "search", "arguments": {"query": "other"}},
                             {"tool": "search", "arguments": {"query": "uv venv"}}]},
    )
    r = hc.run_case(hc.load_case(p), _fake_hook(tmp_path, KB))
    assert r.ok, r.diffs


def test_a_missing_request_fails(tmp_path):
    p = _case(
        tmp_path, kb=[{"tool": "search", "text": "x"}],
        steps=[{"command": "hook", "event": {"cwd": "<cwd>", "q": "a"},
                "expect": {"exit": 0, "stdout": {"kb": "x", "url": "<kb>"}, "stderr": ""}}],
        expect={"requests": []},
    )
    r = hc.run_case(hc.load_case(p), _fake_hook(tmp_path, KB))
    assert not r.ok and any(d.startswith("requests") for d in r.diffs)


def test_no_kb_means_no_url_even_when_the_caller_has_one(tmp_path, monkeypatch):
    monkeypatch.setenv("MCM_MCP_URL", "http://127.0.0.1:1/mcp")
    p = _case(tmp_path, steps=[{"command": "hook", "event": {"cwd": "<cwd>"},
                                "expect": {"exit": 0, "stdout": {"kb": None}, "stderr": ""}}])
    r = hc.run_case(hc.load_case(p), _fake_hook(tmp_path, KB))
    assert r.ok, r.diffs


ENV = """
print(json.dumps({k: v for k, v in sorted(os.environ.items()) if k.startswith("MCM_")}))
print(os.environ.get("HOME"), file=sys.stderr)
"""


def test_only_the_case_env_reaches_the_hook_and_home_is_scratch(tmp_path, monkeypatch):
    monkeypatch.setenv("MCM_LESSONS", "0")
    monkeypatch.setenv("MCM_AMBIENT_RECALL", "1")
    p = _case(tmp_path, env={"MCM_COVERAGE_GATE": "0"},
              steps=[{"command": "hook", "event": {"cwd": "<cwd>"},
                      "expect": {"exit": 0, "stdout": {"MCM_COVERAGE_GATE": "0"},
                                 "stderr": "<home>\n"}}])
    r = hc.run_case(hc.load_case(p), _fake_hook(tmp_path, ENV))
    assert r.ok, r.diffs


def test_project_files_are_written_with_placeholders_filled(tmp_path):
    body = """
    print(json.dumps({"t": (cwd / "sub" / "t.jsonl").read_text(encoding="utf-8"),
                      "git": (cwd / ".git").is_dir()}))
    """
    p = _case(tmp_path, files={"sub/t.jsonl": "at <cwd>"},
              steps=[{"command": "hook", "event": {"cwd": "<cwd>"},
                      "expect": {"exit": 0, "stdout": {"t": "at <cwd>", "git": True}, "stderr": ""}}])
    r = hc.run_case(hc.load_case(p), _fake_hook(tmp_path, body))
    assert r.ok, r.diffs


def test_record_writes_expectations_that_then_pass(tmp_path):
    p = _case(tmp_path, state={"seeded": "<now-600>"})
    hook = _fake_hook(tmp_path, STATE + ECHO)
    r = hc.run_case(hc.load_case(p), hook, record=True)
    assert r.ok, r.diffs
    hc.save_case(p, r.case)
    stored = json.loads(p.read_text(encoding="utf-8"))
    assert stored["steps"][0]["expect"]["stdout"] == {"cmd": "hook", "tool": None}
    assert stored["expect"]["state"]["at"] == "<now>"
    assert stored["expect"]["state"]["seen"] == "<now-600>"
    assert hc.run_case(hc.load_case(p), hook).ok


@pytest.mark.gauntlet("a-copy-whose-key-leaves-out-an-input-or-that-nothing-invalidates",
                      site="src/mcm_engine/eval/hook_contract.py:save_case")
def test_a_stored_expectation_fails_once_the_input_or_the_hook_changes(tmp_path):
    p = _case(tmp_path, steps=[{"command": "hook", "event": {"cwd": "<cwd>", "tool_name": "Read"}}])
    hook = _fake_hook(tmp_path, ECHO)
    hc.save_case(p, hc.run_case(hc.load_case(p), hook, record=True).case)
    assert hc.run_case(hc.load_case(p), hook).ok
    stored = json.loads(p.read_text(encoding="utf-8"))
    assert not any(k.startswith("_") for k in stored), "runner bookkeeping must not be stored"
    stored["steps"][0]["event"]["tool_name"] = "Edit"
    p.write_text(json.dumps(stored), encoding="utf-8")
    assert not hc.run_case(hc.load_case(p), hook).ok
    stored["steps"][0]["event"]["tool_name"] = "Read"
    p.write_text(json.dumps(stored), encoding="utf-8")
    other = _fake_hook(tmp_path, 'print(json.dumps({"cmd": cmd, "tool": "changed"}))\n')
    assert not hc.run_case(hc.load_case(p), other).ok


def test_record_refuses_a_case_that_differs_between_two_runs(tmp_path):
    p = _case(tmp_path)
    r = hc.run_case(hc.load_case(p), _fake_hook(tmp_path, "print(json.dumps({'r': os.getpid()}))\n"),
                    record=True)
    assert not r.ok and any("unstable" in d for d in r.diffs)


@pytest.mark.gauntlet("one-default-tuned-for-one-member-applied-to-all",
                      site="src/mcm_engine/eval/hook_contract.py:run_case(step_timeout)")
def test_a_hook_that_hangs_is_a_failure_not_a_hang(tmp_path):
    p = _case(tmp_path, steps=[{"command": "hook", "event": {"cwd": "<cwd>"},
                                "expect": {"exit": 0, "stdout": None, "stderr": ""}}])
    r = hc.run_case(hc.load_case(p), _fake_hook(tmp_path, "time.sleep(30)\n"), step_timeout=1.0)
    assert not r.ok and any("timed out" in d for d in r.diffs)


@pytest.mark.gauntlet("one-default-tuned-for-one-member-applied-to-all",
                      site="src/mcm_engine/eval/hook_contract.py:run(step_timeout)")
def test_the_step_timeout_is_the_callers_to_set_per_run_and_from_the_cli(tmp_path):
    slow = _case(tmp_path, name="slow", steps=[{"command": "hook", "event": {"cwd": "<cwd>"},
                                                "expect": {"exit": 0, "stdout": None, "stderr": ""}}])
    hook = _fake_hook(tmp_path, "time.sleep(1.5)\n")
    assert hc.run(slow.parent, hook, step_timeout=10.0)[0].ok
    tight = hc.run(slow.parent, hook, step_timeout=0.3)[0]
    assert not tight.ok and any("timed out after 0.3s" in d for d in tight.diffs)
    p = _cli("--cases", str(slow.parent), "--hook-cmd", " ".join(hook), "--step-timeout", "0.3")
    assert p.returncode == 1 and "timed out after 0.3s" in p.stdout
    assert hc.STEP_TIMEOUT_S >= 10 * 2.5, "the default must clear the slowest corpus case by a wide margin"


def test_duplicate_case_names_are_refused(tmp_path):
    _case(tmp_path, name="a")
    (tmp_path / "cases" / "b.json").write_text(json.dumps({"name": "a", "steps": []}), encoding="utf-8")
    with pytest.raises(ValueError, match="a"):
        hc.load_cases(tmp_path / "cases")


def _cli(*args, cwd=REPO):
    return subprocess.run([*PY_HOOK, "hook-contract", *args], capture_output=True, text=True,
                          encoding="utf-8", cwd=cwd)


def test_cli_exits_0_on_pass_1_on_fail_2_on_unknown_case(tmp_path):
    ok = _case(tmp_path, name="ok", steps=[{
        "command": "hook", "event": {"cwd": "<cwd>", "tool_name": "Read"},
        "expect": {"exit": 0, "stdout": {"cmd": "hook", "tool": "Read"}, "stderr": ""}}])
    hook = " ".join(_fake_hook(tmp_path, ECHO))
    p = _cli("--cases", str(ok.parent), "--hook-cmd", hook)
    assert p.returncode == 0, p.stdout + p.stderr
    assert "1 passed, 0 failed" in p.stdout
    _case(tmp_path, name="bad", steps=[{
        "command": "hook", "event": {"cwd": "<cwd>"},
        "expect": {"exit": 0, "stdout": {"nope": 1}, "stderr": ""}}])
    p = _cli("--cases", str(ok.parent), "--hook-cmd", hook)
    assert p.returncode == 1 and "bad" in p.stdout and "1 passed, 1 failed" in p.stdout
    p = _cli("--cases", str(ok.parent), "--hook-cmd", hook, "--only", "ghost")
    assert p.returncode == 2 and "ghost" in p.stderr


def test_cli_json_lists_each_case(tmp_path):
    ok = _case(tmp_path, name="ok", steps=[{
        "command": "hook", "event": {"cwd": "<cwd>", "tool_name": "Read"},
        "expect": {"exit": 0, "stdout": {"cmd": "hook", "tool": "Read"}, "stderr": ""}}])
    p = _cli("--cases", str(ok.parent), "--hook-cmd", " ".join(_fake_hook(tmp_path, ECHO)), "--json")
    assert json.loads(p.stdout) == {"passed": 1, "failed": 0, "cases": [{"name": "ok", "ok": True, "diffs": []}]}


# --- the committed corpus -------------------------------------------------

def test_the_corpus_is_big_enough_to_mean_something():
    cases = hc.load_cases(CASES)
    commands = {s["command"] for c in cases for s in c["steps"]}
    assert commands == {"hook", "session-start", "session-end", "pre-compact",
                        "user-prompt-submit", "post-tool-use-failure"}
    assert len(cases) >= 80
    assert all("expect" in s for c in cases for s in c["steps"])


HOOKS_SRC = REPO / "src" / "mcm_engine" / "hooks"
# Line coverage each hook module must get from the corpus alone. What is left out
# is report code, the embedded-store fallbacks and last-resort except blocks.
COVERAGE_FLOOR = {
    "clients.py": 100, "coverage.py": 90, "lessons.py": 85,
    "mcp_enforcement.py": 88, "mcp_http.py": 88, "post_tool_use_failure.py": 92,
    "pre_compact.py": 70, "session_end.py": 85, "session_start.py": 78, "terms.py": 72,
    "user_prompt_submit.py": 88,
}


@pytest.fixture(scope="module")
def corpus_run(tmp_path_factory):
    """The corpus against the Python hook, once, under coverage."""
    pytest.importorskip("coverage")
    cov = tmp_path_factory.mktemp("cov")
    old = os.environ.get("COVERAGE_FILE")
    os.environ["COVERAGE_FILE"] = str(cov / ".coverage")
    try:
        python_cases = [c["name"] for c in hc.load_cases(CASES) if not c.get("stored_rules")]
        results = hc.run(CASES, only=python_cases, hook_cmd=[sys.executable, "-m", "coverage", "run", "-p", "--branch",
                                 f"--source={HOOKS_SRC}", "-m", "mcm_engine.cli"])
        for args in (["combine", "-q", str(cov)], ["json", "-q", "-o", str(cov / "cov.json")]):
            subprocess.run([sys.executable, "-m", "coverage", *args], check=True,
                           capture_output=True, text=True, encoding="utf-8", cwd=str(cov))
    finally:
        if old is None:
            os.environ.pop("COVERAGE_FILE", None)
        else:
            os.environ["COVERAGE_FILE"] = old
    report = json.loads((cov / "cov.json").read_text(encoding="utf-8"))
    percent = {Path(f).name: d["summary"]["percent_covered"] for f, d in report["files"].items()}
    return results, percent


def test_the_python_hook_passes_the_corpus(corpus_run):
    results, _ = corpus_run
    bad = {r.name: r.diffs for r in results if not r.ok}
    assert not bad, json.dumps(bad, indent=1)[:4000]


def test_the_corpus_covers_each_hook_module(corpus_run):
    _, percent = corpus_run
    modules = {p.name for p in HOOKS_SRC.glob("*.py")} - {"__init__.py"}
    assert modules == set(COVERAGE_FLOOR), "a hook module has no coverage floor"
    low = {m: round(percent.get(m, 0.0), 1) for m, floor in COVERAGE_FLOOR.items()
           if percent.get(m, 0.0) < floor}
    assert not low, f"below floor: {low}"


def _denied(case) -> bool:
    return any(
        isinstance(s["expect"]["stdout"], dict)
        and s["expect"]["stdout"].get("hookSpecificOutput", {}).get("permissionDecision") == "deny"
        for s in case["steps"])


def test_recorded_outcomes_match_what_each_case_is_named_for():
    cases = hc.load_cases(CASES)
    wrong = [c["name"] for c in cases
             if (c["name"].startswith("deny-") and c["name"] != "deny-not-for-other-tools"
                 and not _denied(c))
             or (c["name"].startswith("allow-") and _denied(c))]
    assert not wrong
    crashed = [c["name"] for c in cases for s in c["steps"] if s["expect"]["exit"] != 0]
    assert not crashed, "a hook never exits non-zero"
    noisy = [c["name"] for c in cases for s in c["steps"] if "Traceback" in s["expect"]["stderr"]]
    assert not noisy


def test_a_hook_that_does_nothing_fails_most_of_the_corpus(tmp_path):
    results = hc.run(CASES, _fake_hook(tmp_path, "pass\n"))
    failed = sum(1 for r in results if not r.ok)
    assert failed >= 0.9 * len(results), f"{failed} of {len(results)}"



class _Srv:
    def __init__(self, port):
        self.server_address, self.closed = ("127.0.0.1", port), False

    def server_close(self):
        self.closed = True


def test_a_fake_kb_is_never_given_a_port_a_down_case_is_using():
    port = hc._down_port()
    try:
        made = [_Srv(port), _Srv(port), _Srv(port + 1)]
        todo = iter(made)
        got = hc._not_down(lambda: next(todo))
        assert got is made[2] and not got.closed
        assert made[0].closed and made[1].closed
        with pytest.raises(OSError):
            hc._not_down(lambda: _Srv(port), tries=3)
    finally:
        hc._DOWN_PORTS.discard(port)
    assert hc._not_down(lambda: _Srv(port)).server_address[1] == port
