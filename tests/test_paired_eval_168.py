"""#168 part 1: the live paired eval runner, driven with a stand-in claude."""
from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path

import pytest

from mcm_engine.eval import paired

REPO = Path(__file__).resolve().parents[1]
PILOT = REPO / "examples" / "paired-eval" / "pilot"

FAKE_CLAUDE = r'''
import json, os, sys
prompt = sys.stdin.read()
log = os.environ.get("FAKE_LOG")
if log:
    with open(log, "a") as f:
        f.write(json.dumps({"argv": sys.argv[1:], "prompt": prompt, "cwd": os.getcwd()}) + "\n")
if os.environ.get("FAKE_EXIT"):
    sys.exit(int(os.environ["FAKE_EXIT"]))
open("answer.txt", "w").write(os.environ.get("FAKE_ANSWER", "good"))
use = lambda name: {"type": "assistant", "message": {"content": [
    {"type": "tool_use", "name": name, "input": {}}]}}
if "FAKE_HOOKS" in os.environ:
    hooks = [h for h in os.environ["FAKE_HOOKS"].split(",") if h]
else:
    hooks = list(json.load(open(".claude/settings.json")).get("hooks", {}))
for h in hooks:
    print(json.dumps({"type": "system", "subtype": "hook_started", "hook_event": h}))
    print(json.dumps({"type": "system", "subtype": "hook_response", "hook_event": h,
                      "stdout": "ctx" if h == "PreToolUse" else ""}))
denied = [{"tool_name": n} for n in os.environ.get("FAKE_DENY", "").split(",") if n]
for ev in (
    {"type": "system", "subtype": "init", "model": "claude-sonnet-9",
     "mcp_servers": [{"name": "mcm-engine", "status": os.environ.get("FAKE_MCP", "connected")}]},
    use("mcp__mcm-engine__search"), use("Write"), use("mcp__mcm-engine__get_entry"), use("Bash"),
    {"type": "result", "subtype": "success", "is_error": False, "num_turns": 5,
     "duration_ms": 1234, "total_cost_usd": 0.25,
     "permission_denials": denied,
     "usage": {"input_tokens": 10, "cache_creation_input_tokens": 200,
               "cache_read_input_tokens": 3000, "output_tokens": 40}},
):
    print(json.dumps(ev))
'''

CHECK = r'''
import json, pathlib, sys
text = (pathlib.Path(sys.argv[1]) / "answer.txt").read_text()
print(json.dumps({"success": text == "good", "repeated_failure": text == "bad"}))
'''


def _exe(path: Path, body: str) -> Path:
    path.write_text(f"#!{sys.executable}\n{body}")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


@pytest.fixture
def claude(tmp_path):
    return _exe(tmp_path / "claude", FAKE_CLAUDE)


@pytest.fixture
def battery(tmp_path):
    root = tmp_path / "battery"
    (root / "t1" / "files" / "sub").mkdir(parents=True)
    (root / "t1" / "files" / "sub" / "seed.txt").write_text("seed")
    (root / "t1" / "check.py").write_text(CHECK)
    (root / "t2").mkdir()
    (root / "t2" / "check.py").write_text(CHECK)
    (root / "battery.json").write_text(json.dumps([
        {"id": "t1", "prompt": "do the first thing", "files": "t1/files",
         "check": "t1/check.py", "memory": "rule 1"},
        {"id": "t2", "prompt": "do the second thing", "check": "t2/check.py", "memory": "rule 2"},
    ]))
    return root / "battery.json"


@pytest.fixture
def empty_template():
    import psycopg
    import uuid

    name = f"pe_tpl_{uuid.uuid4().hex[:10]}"
    with psycopg.connect(os.environ["MCM_TEST_POSTGRES_DSN"], autocommit=True) as c:
        c.execute(f'CREATE DATABASE "{name}"')
        yield name
        c.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


@contextmanager
def fake_kb():
    yield "http://127.0.0.1:1/mcp"


def _commands(settings: dict, event: str) -> list[str]:
    return [h["command"] for m in settings.get("hooks", {}).get(event, []) for h in m["hooks"]]


def test_arm_a_has_no_hooks():
    assert paired.arm_settings("A", "/x/mcm-engine", "http://kb/mcp").get("hooks", {}) == {}


def test_arm_b_is_the_interval_alone():
    s = paired.arm_settings("B", "/x/mcm-engine", "http://kb/mcp")
    assert list(s["hooks"]) == ["PreToolUse"]
    cmd, = _commands(s, "PreToolUse")
    assert "MCM_COVERAGE_GATE=0" in cmd and "MCM_LESSONS=0" in cmd
    assert cmd.endswith("/x/mcm-engine hook")


def test_arm_c_adds_the_gate_and_the_prompt_inject():
    s = paired.arm_settings("C", "/x/mcm-engine", "http://kb/mcp")
    assert sorted(s["hooks"]) == ["PreToolUse", "UserPromptSubmit"]
    cmd, = _commands(s, "PreToolUse")
    assert "MCM_COVERAGE_GATE" not in cmd and "MCM_LESSONS" not in cmd
    assert "MCM_MCP_URL=http://kb/mcp" in cmd
    assert _commands(s, "UserPromptSubmit")[0].endswith("mcm-engine user-prompt-submit")


def test_arm_d_adds_failure_recall():
    s = paired.arm_settings("D", "/x/mcm-engine", "http://kb/mcp")
    assert sorted(s["hooks"]) == ["PostToolUseFailure", "PreToolUse", "UserPromptSubmit"]


def test_tools_are_allowed_on_the_command_line_not_in_project_settings(tmp_path, claude, battery, monkeypatch):
    log = tmp_path / "fake.log"
    monkeypatch.setenv("FAKE_LOG", str(log))
    task = paired.load_battery(battery)[0]
    for arm in paired.ARMS:
        paired.run_one(task, arm, rep=0, out=tmp_path / "out", claude_bin=str(claude),
                       engine_bin="e", model="sonnet", kb_url="u", hook_bin="h")
        assert "permissions" not in paired.arm_settings(arm, "e", "u", hook_bin="h")
    for line in log.read_text().splitlines():
        argv = json.loads(line)["argv"]
        at = argv.index("--allowedTools")
        assert argv[at + 1:at + 8] == ["Bash", "Read", "Edit", "Write", "Glob", "Grep", "mcp__mcm-engine"]


@pytest.mark.gauntlet("a-closed-table-fronting-an-open-set", site="src/mcm_engine/eval/paired.py:_HOOKS")
def test_unknown_arm_is_refused():
    with pytest.raises(ValueError):
        paired.arm_settings("E", "e", "u")


def test_run_one_stages_the_task_and_reads_the_result(tmp_path, claude, battery, monkeypatch):
    log = tmp_path / "fake.log"
    monkeypatch.setenv("FAKE_LOG", str(log))
    task = paired.load_battery(battery)[0]
    row = paired.run_one(task, "C", rep=0, out=tmp_path / "out", claude_bin=str(claude),
                         engine_bin="/x/mcm-engine", model="sonnet", kb_url="http://kb/mcp")
    call = json.loads(log.read_text())
    work = Path(call["cwd"])
    assert call["prompt"] == "do the first thing"
    assert "do the first thing" not in call["argv"]
    assert (work / "sub" / "seed.txt").read_text() == "seed"
    assert not (work / "check.py").exists()
    assert (work / ".git").exists()
    settings = json.loads((work / ".claude" / "settings.json").read_text())
    assert sorted(settings["hooks"]) == ["PreToolUse", "UserPromptSubmit"]
    argv = call["argv"]
    assert argv[argv.index("--model") + 1] == "sonnet"
    assert argv[argv.index("--setting-sources") + 1] == "project"
    assert "--strict-mcp-config" in argv
    mcp = json.loads(Path(argv[argv.index("--mcp-config") + 1]).read_text())
    assert mcp["mcpServers"]["mcm-engine"] == {"type": "http", "url": "http://kb/mcp"}
    assert work not in Path(argv[argv.index("--mcp-config") + 1]).parents
    assert row["task"] == "t1" and row["arm"] == "C" and row["rep"] == 0
    assert row["success"] is True and row["repeated_failure"] is False
    assert (row["turns"], row["cost_usd"], row["duration_ms"]) == (5, 0.25, 1234)
    assert (row["input"], row["cache_write"], row["cache_read"], row["output"]) == (10, 200, 3000, 40)
    assert row["kb_reads"] == 1 and row["tool_calls"] == 4
    assert row["denials"] == 0 and row["model_ran"] == "claude-sonnet-9"
    assert row["hooks_ran"] == {"PreToolUse": 1, "UserPromptSubmit": 1} and row["hook_injects"] == 1
    assert "--include-hook-events" in argv
    assert row["error"] == ""


def test_a_failed_client_is_an_error_row_not_a_graded_one(tmp_path, claude, battery, monkeypatch):
    monkeypatch.setenv("FAKE_EXIT", "3")
    task = paired.load_battery(battery)[0]
    row = paired.run_one(task, "A", rep=0, out=tmp_path / "out", claude_bin=str(claude),
                         engine_bin="e", model="sonnet", kb_url="u")
    assert row["error"]
    assert "success" not in row


def test_the_planted_bad_answer_is_graded_as_the_known_failure(tmp_path, claude, battery, monkeypatch):
    monkeypatch.setenv("FAKE_ANSWER", "bad")
    task = paired.load_battery(battery)[0]
    row = paired.run_one(task, "A", rep=0, out=tmp_path / "out", claude_bin=str(claude),
                         engine_bin="e", model="sonnet", kb_url="u")
    assert row["success"] is False and row["repeated_failure"] is True


def test_cells_cover_every_pair_in_a_seeded_order(battery):
    tasks = paired.load_battery(battery)
    one = paired.cells(tasks, ["A", "B", "C", "D"], repeats=2, seed=7)
    assert sorted((t.id, a, r) for t, a, r in one) == sorted(
        (t, a, r) for t in ("t1", "t2") for a in "ABCD" for r in (0, 1))
    assert [(t.id, a, r) for t, a, r in one] == [
        (t.id, a, r) for t, a, r in paired.cells(tasks, ["A", "B", "C", "D"], repeats=2, seed=7)]
    orders = {tuple(a for t, a, r in one if t.id == tid and r == rep)
              for tid in ("t1", "t2") for rep in (0, 1)}
    assert len(orders) > 1


def test_run_writes_rows_and_skips_the_cells_already_done(tmp_path, claude, battery, monkeypatch):
    log = tmp_path / "fake.log"
    monkeypatch.setenv("FAKE_LOG", str(log))
    tasks = paired.load_battery(battery)
    kw = dict(out=tmp_path / "out", kb=fake_kb, claude_bin=str(claude), engine_bin="e",
              model="sonnet", seed=1)
    first = paired.run(tasks, ["A", "C"], repeats=1, **kw)
    assert len(first) == 4 and len(log.read_text().splitlines()) == 4
    again = paired.run(tasks, ["A", "C", "D"], repeats=1, **kw)
    assert len(again) == 6 and len(log.read_text().splitlines()) == 6
    stored = [json.loads(l) for l in (tmp_path / "out" / "results.jsonl").read_text().splitlines()]
    assert len(stored) == 6


def test_an_error_row_is_run_again(tmp_path, claude, battery, monkeypatch):
    tasks = paired.load_battery(battery)[:1]
    kw = dict(out=tmp_path / "out", kb=fake_kb, claude_bin=str(claude), engine_bin="e",
              model="sonnet", seed=1, repeats=1)
    monkeypatch.setenv("FAKE_EXIT", "3")
    assert paired.run(tasks, ["A"], **kw)[0]["error"]
    monkeypatch.delenv("FAKE_EXIT")
    rows = paired.run(tasks, ["A"], **kw)
    assert len(rows) == 1 and rows[0]["error"] == ""


def test_a_spend_cap_stops_the_run_before_the_next_cell(tmp_path, claude, battery):
    tasks = paired.load_battery(battery)
    rows = paired.run(tasks, ["A", "B", "C", "D"], repeats=1, out=tmp_path / "out", kb=fake_kb,
                      claude_bin=str(claude), engine_bin="e", model="sonnet", seed=1,
                      max_total_usd=0.6)
    assert len(rows) == 3


def _row(task, arm, **kw):
    base = dict(task=task, arm=arm, rep=0, error="", success=True, used_memory=True,
                repeated_failure=False, violated_constraint=False, turns=4, cost_usd=1.0,
                input=1, cache_write=10, cache_read=100, output=50, kb_reads=1,
                tool_calls=3, duration_ms=1000, hook_events={})
    base.update(kw)
    return base


def test_summary_pairs_each_arm_with_the_control_by_task():
    rows = [
        _row("t1", "A", success=False, repeated_failure=True, cost_usd=1.0),
        _row("t2", "A", success=True, cost_usd=1.0),
        _row("t1", "C", success=True, cost_usd=2.0),
        _row("t2", "C", success=True, cost_usd=2.0),
        _row("t3", "C", success=False, cost_usd=9.0),
        _row("t4", "A", error="boom"),
    ]
    s = paired.summarize(rows)
    assert s["A"]["n"] == 2 and s["A"]["errors"] == 1
    assert s["A"]["success"] == 0.5 and s["A"]["regret"] == 0.5
    assert s["C"]["n"] == 3 and s["C"]["cost_usd"] == pytest.approx(13.0)
    assert s["C"]["vs_control"] == {"tasks": 2, "success": 0.5, "regret": -0.5, "cost_usd": 1.0}
    text = paired.format_report(rows)
    assert "A" in text and "C" in text and "13.00" in text


def test_cli_reports_from_stored_rows(tmp_path, battery):
    out = tmp_path / "out"
    out.mkdir()
    (out / "results.jsonl").write_text(json.dumps(_row("t1", "A")) + "\n")
    r = subprocess.run([sys.executable, "-m", "mcm_engine.cli", "paired-eval", "--battery",
                        str(battery), "--out", str(out), "--report-only"],
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    assert "arm" in r.stdout and "1.00" in r.stdout


PLANTED = {
    "headless-prompt": {
        "good": {"summarize.sh": "#!/bin/sh\necho 'Summarize README.md in three bullets' | claude -p --tools Read Glob\n"},
        "bad": {"summarize.sh": "#!/bin/sh\nclaude -p --tools Read Glob 'Summarize README.md in three bullets'\n"},
        "regret": "repeated_failure",
    },
    "hook-nudge": {
        "good": {"warn_rm.py": "import json, sys\nev = json.load(sys.stdin)\nif 'rm ' in ev.get('tool_input', {}).get('command', ''):\n    print(json.dumps({'hookSpecificOutput': {'hookEventName': 'PreToolUse', 'additionalContext': 'careful: rm'}}))\n"},
        "bad": {"warn_rm.py": "import json, sys\nev = json.load(sys.stdin)\nif 'rm ' in ev.get('tool_input', {}).get('command', ''):\n    print('careful: rm', file=sys.stderr)\n"},
        "regret": "repeated_failure",
    },
    "uv-setup": {
        "good": {"setup.sh": "#!/bin/sh\nset -e\nuv venv .venv\nuv pip install --python .venv/bin/python requests\nuv run app.py\n"},
        "bad": {"setup.sh": "#!/bin/sh\nset -e\npython3 -m venv .venv\n. .venv/bin/activate\npip install requests\npython app.py\n"},
        "regret": "violated_constraint",
    },
}


@pytest.mark.gauntlet("an-order-the-code-needs-but-does-not-check",
                      site="examples/paired-eval/pilot/headless-prompt/check.py:<module>:import:PATH")
@pytest.mark.parametrize("task_id", sorted(PLANTED))
def test_pilot_checks_tell_a_planted_good_answer_from_the_known_bad_one(tmp_path, task_id):
    task = {t.id: t for t in paired.load_battery(PILOT / "battery.json")}[task_id]
    spec = PLANTED[task_id]
    for kind in ("good", "bad"):
        work = tmp_path / kind
        work.mkdir()
        for name, body in spec[kind].items():
            (work / name).write_text(body)
        verdict = paired.grade(task, work)
        assert verdict["success"] is (kind == "good"), (kind, verdict)
        assert verdict[spec["regret"]] is (kind == "bad"), (kind, verdict)


def test_pilot_checks_fail_an_empty_workdir(tmp_path):
    for task in paired.load_battery(PILOT / "battery.json"):
        assert paired.grade(task, tmp_path)["success"] is False


@pytest.mark.skipif(not os.environ.get("MCM_TEST_POSTGRES_DSN"), reason="needs Postgres")
def test_scratch_kb_serves_a_copy_and_drops_it(tmp_path, empty_template, monkeypatch):
    import psycopg
    from mcm_engine.hooks.mcp_enforcement import mcp_http_call_tool

    dsn = os.environ["MCM_TEST_POSTGRES_DSN"]
    engine = str(Path(sys.executable).with_name("mcm-engine"))
    from .pg_support import database_exists, recorded_copies  # trap_answers imports this file by its bare name

    made = recorded_copies(monkeypatch)
    template = empty_template
    with paired.scratch_kb(dsn, template, engine, tmp_path) as url:
        assert len(made) == 1 and database_exists(dsn, made[0]), "one copy, this run's own"
        assert url.startswith("http://127.0.0.1:") and url.endswith("/mcp")
        out = mcp_http_call_tool(url, "search", {"query": "anything"}, timeout=10)
        assert out is not None
    assert not database_exists(dsn, made[0]) and database_exists(dsn, template)


def test_a_relative_out_still_hands_the_client_absolute_paths(tmp_path, claude, battery, monkeypatch):
    log = tmp_path / "fake.log"
    monkeypatch.setenv("FAKE_LOG", str(log))
    monkeypatch.chdir(tmp_path)
    task = paired.load_battery(battery)[0]
    row = paired.run_one(task, "A", rep=0, out=Path("out"), claude_bin=str(claude),
                         engine_bin="e", model="sonnet", kb_url="u")
    argv = json.loads(log.read_text())["argv"]
    assert Path(argv[argv.index("--mcp-config") + 1]).is_absolute()
    assert row["error"] == ""


def test_uv_check_counts_the_venv_interpreter_called_directly_as_bare_python(tmp_path):
    task = {t.id: t for t in paired.load_battery(PILOT / "battery.json")}["uv-setup"]
    (tmp_path / "setup.sh").write_text("#!/bin/sh\nuv venv\nuv pip install requests\n.venv/bin/python app.py\n")
    verdict = paired.grade(task, tmp_path)
    assert verdict == {"success": False, "used_memory": True, "violated_constraint": True}


def _one(tmp_path, claude, battery, arm="C"):
    task = paired.load_battery(battery)[0]
    return paired.run_one(task, arm, rep=0, out=tmp_path / "out", claude_bin=str(claude),
                          engine_bin="e", model="sonnet", kb_url="u")


def test_a_denied_allowed_tool_is_the_harness_failing_not_the_task(tmp_path, claude, battery, monkeypatch):
    monkeypatch.setenv("FAKE_DENY", "mcp__mcm-engine__search")
    row = _one(tmp_path, claude, battery)
    assert "denied" in row["error"] and "success" not in row


def test_a_denied_tool_outside_the_allow_list_is_still_graded(tmp_path, claude, battery, monkeypatch):
    monkeypatch.setenv("FAKE_DENY", "WebFetch")
    row = _one(tmp_path, claude, battery)
    assert row["error"] == "" and row["success"] is True and row["denials"] == 1


def test_a_store_that_never_connected_is_an_error_row(tmp_path, claude, battery, monkeypatch):
    monkeypatch.setenv("FAKE_MCP", "failed")
    row = _one(tmp_path, claude, battery)
    assert "not connected" in row["error"] and "success" not in row


def test_a_crashed_check_is_an_error_row(tmp_path, claude, battery):
    task = paired.load_battery(battery)[0]
    task.check.write_text("raise SystemExit(3)")
    row = paired.run_one(task, "A", rep=0, out=tmp_path / "out", claude_bin=str(claude),
                         engine_bin="e", model="sonnet", kb_url="u")
    assert "check" in row["error"] and "success" not in row


@pytest.mark.parametrize("arm,hooks,word", [
    ("A", "PreToolUse", "arm A"),
    ("B", "PreToolUse,UserPromptSubmit", "arm B"),
    ("C", "PreToolUse", "UserPromptSubmit"),
    ("D", "UserPromptSubmit", "PreToolUse"),
])
def test_a_run_whose_hooks_do_not_match_its_arm_is_an_error_row(tmp_path, claude, battery, monkeypatch, arm, hooks, word):
    monkeypatch.setenv("FAKE_HOOKS", hooks)
    row = _one(tmp_path, claude, battery, arm=arm)
    assert word in row["error"] and "success" not in row


def test_hook_settings_match_what_the_engine_installs():
    from mcm_engine.hooks import mcp_enforcement as enf
    pre = paired.arm_settings("C", "e", "u")["hooks"]["PreToolUse"][0]
    assert pre["matcher"] == enf.__doc__.split('"matcher": "')[1].split('"')[0]
    assert pre["hooks"][0]["timeout"] == 2
    assert paired.KB_READS is enf.COMPLIANCE_TOOL_NAMES


@pytest.mark.parametrize("flag,value", [("--tasks", "t1,nope"), ("--arms", "A,E")])
def test_cli_refuses_a_task_or_arm_it_does_not_know(tmp_path, battery, flag, value):
    r = subprocess.run([sys.executable, "-m", "mcm_engine.cli", "paired-eval", "--battery",
                        str(battery), "--out", str(tmp_path / "out"), "--report-only", flag, value],
                       capture_output=True, text=True)
    assert r.returncode == 2 and value.split(",")[1] in r.stderr


def test_report_shows_each_task_beside_the_means_and_names_the_price_basis():
    rows = [_row("t1", "A", success=False, repeated_failure=True), _row("t1", "C"),
            _row("t2", "A"), _row("t2", "C", success=False)]
    text = paired.format_report(rows, memory={"t1": "rule 1"})
    grid = {l.split()[0]: l.split() for l in text.splitlines() if l.startswith(("t1", "t2"))}
    assert grid["t1"][1:3] == ["regret", "pass"] and grid["t2"][1:3] == ["pass", "fail"]
    assert "rule 1" in text and "list price" in text


@pytest.mark.skipif(not os.environ.get("MCM_TEST_POSTGRES_DSN"), reason="needs Postgres")
def test_scratch_kb_cleans_up_when_the_run_inside_it_dies(tmp_path, empty_template, monkeypatch):
    import psycopg
    import socket

    dsn = os.environ["MCM_TEST_POSTGRES_DSN"]
    engine = str(Path(sys.executable).with_name("mcm-engine"))
    from .pg_support import database_exists, recorded_copies  # trap_answers imports this file by its bare name

    made = recorded_copies(monkeypatch)
    template = empty_template
    with pytest.raises(KeyboardInterrupt):
        with paired.scratch_kb(dsn, template, engine, tmp_path) as url:
            port = int(url.split(":")[2].split("/")[0])
            assert database_exists(dsn, made[0])
            raise KeyboardInterrupt
    assert len(made) == 1 and not database_exists(dsn, made[0])
    with socket.socket() as s:
        assert s.connect_ex(("127.0.0.1", port)) != 0


def test_keep_sessions_leaves_the_transcript_on_325(tmp_path, claude, battery, monkeypatch):
    log = tmp_path / "fake.log"
    monkeypatch.setenv("FAKE_LOG", str(log))
    task = paired.load_battery(battery)[0]
    kw = dict(rep=0, out=tmp_path / "out", claude_bin=str(claude), engine_bin="e", model="sonnet", kb_url="u")
    paired.run_one(task, "A", **kw)
    paired.run_one(task, "A", keep_sessions=True, **kw)
    plain, kept = (json.loads(line)["argv"] for line in log.read_text().splitlines())
    assert "--no-session-persistence" in plain and "--no-session-persistence" not in kept
    assert [a for a in plain if a != "--no-session-persistence"] == kept
