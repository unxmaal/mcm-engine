"""#302: a subagent starts with what the parent learned, and a compacted session gets its picture back."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from mcm_engine import hookbin
from mcm_engine.eval import hook_outcomes as ho
from mcm_engine.eval import paired

REPO = Path(__file__).resolve().parents[1]
GO = shutil.which("go")
needs_go = pytest.mark.skipif(GO is None, reason="needs the Go toolchain")
BATTERY = REPO / "examples" / "paired-eval" / "subagent" / "battery.json"
BRIEF = ("[mcm-engine] From the parent session:\n"
         "- Still failing: `sh tools/deploy-check.sh`: FAILED deploy gate: max_part_mb must be 48\n"
         "- RULE #2074: hook parity (get_entry('rule', 2074))")
PICTURE = "[mcm-engine] Where this session stood before the compaction (the hook's own record, not the summary):\n- Phase: debug"
GET = "mcp__mcm-engine__get_entry"


def use(tid, name="Bash", **inp):
    return {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": tid, "name": name, "input": inp}]}}


def res(tid, text="ok", is_error=False):
    return {"type": "user", "message": {"content": [
        {"type": "tool_result", "tool_use_id": tid, "content": text, "is_error": is_error}]}}


def write(path, records):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8", newline="\n")
    return path


def failing(cmd="uv run pytest tests/test_plan.py -q", text="Exit code 1\nFAILED tests/test_plan.py::test_tier - KeyError: 'tier'"):
    return [{"type": "user", "message": {"content": "get the plan tests green"}}, use("t1", command=cmd), res("t1", text, True)]


@pytest.fixture(scope="module")
def binary(tmp_path_factory):
    out = tmp_path_factory.mktemp("gohook302") / ("mcm-hook.exe" if os.name == "nt" else "mcm-hook")
    p = subprocess.run([GO, "build", "-o", str(out), "."], cwd=str(REPO / "hook"), capture_output=True, text=True,
                       env={**os.environ, "CGO_ENABLED": "0"})
    assert p.returncode == 0, p.stderr
    return out


@pytest.fixture
def proj(tmp_path):
    root = tmp_path / "proj"
    (root / ".git").mkdir(parents=True)
    (root / ".claude").mkdir()
    return root


def hook(binary, root, *args, **event):
    env = {k: v for k, v in os.environ.items() if not k.startswith("MCM_")}
    p = subprocess.run([str(binary), *args], input=json.dumps({"cwd": root.as_posix(), **event}).encode("utf-8"),
                       capture_output=True, env={**env, "MCM_MCP_URL": ""}, cwd=str(root))
    assert p.returncode == 0, p.stderr
    return p.stdout.decode("utf-8")


def context(out, event):
    hso = json.loads(out)["hookSpecificOutput"]
    assert hso["hookEventName"] == event
    return hso["additionalContext"]


@needs_go
def test_a_post_compaction_probe_recovers_the_open_failure(binary, proj, tmp_path):
    t = write(tmp_path / "s1.jsonl", failing())
    assert hook(binary, proj, "picture", session_id="s1", transcript_path=t.as_posix()) == ""
    before = context(hook(binary, proj, "session-start", session_id="s1", source="compact"), "SessionStart")
    assert "KeyError" not in before
    got = context(hook(binary, proj, "prepared", "session-start", session_id="s1", source="compact",
                       hook_event_name="SessionStart", transcript_path=t.as_posix()), "SessionStart")
    assert got.startswith(before + "\n\n[mcm-engine] Where this session stood before the compaction")
    added = got[len(before):]
    assert "`uv run pytest tests/test_plan.py -q`" in added and "KeyError: 'tier'" in added
    assert "- Ask: get the plan tests green" in added and "- Phase: debug" in added and len(added) <= 2002
    for source in ("startup", "resume", "clear"):
        plain = hook(binary, proj, "session-start", session_id="s1", source=source)
        assert hook(binary, proj, "prepared", "session-start", session_id="s1", source=source) == plain
        assert "KeyError" not in plain


@needs_go
def test_the_fact_only_the_parent_has_reaches_a_new_subagent_and_no_other_session(binary, proj, tmp_path):
    t = write(tmp_path / "parent.jsonl", failing())
    hook(binary, proj, "picture", session_id="parent", transcript_path=t.as_posix())
    start = dict(hook_event_name="SubagentStart", agent_id="a1", agent_type="general-purpose")
    brief = context(hook(binary, proj, "prepared", "subagent-start", session_id="parent", **start), "SubagentStart")
    assert brief.split("\n")[0] == "[mcm-engine] From the parent session:"
    assert "`uv run pytest tests/test_plan.py -q`" in brief and "KeyError: 'tier'" in brief and len(brief) <= 1500
    assert "get the plan tests green" not in brief
    assert hook(binary, proj, "prepared", "subagent-start", session_id="someone-else", **start) == ""
    assert hook(binary, proj, "subagent-start", session_id="parent", **start) == "", "spoke without prepared mode"
    events = [json.loads(l) for l in (proj / ".claude" / "mcp-enforcement-events.jsonl").read_text(encoding="utf-8").split("\n") if l]
    got = [(e["status"], e.get("reason"), e.get("failures")) for e in events if e["action"] == "subagent_brief"]
    assert got == [("injected", None, 1), ("none", "no_picture", None), ("none", "not_prepared", None)]
    assert all("pytest" not in json.dumps(e) for e in events if e["action"] == "subagent_brief")


def test_prepared_settings_brief_subagents_and_run_the_prepared_session_start():
    plain = hookbin.settings_snippet(Path("/opt/mcm-hook"))["hooks"]
    assert "SubagentStart" not in plain and plain["SessionStart"][0]["hooks"][0]["command"] == '"/opt/mcm-hook" session-start'
    snip = hookbin.settings_snippet(Path("/opt/mcm-hook"), prepared=True)["hooks"]
    (group,) = snip["SubagentStart"]
    assert group == {"hooks": [{"type": "command", "timeout": 5, "command": '"/opt/mcm-hook" prepared subagent-start'}]}
    (start,) = snip["SessionStart"][0]["hooks"]
    assert start == {"type": "command", "timeout": 5, "command": '"/opt/mcm-hook" prepared session-start'}
    for event in ("SessionEnd", "PreCompact", "PostToolUseFailure"):
        assert snip[event] == plain[event]


@needs_go
def test_the_bench_times_the_brief_and_the_compact_picture_at_work(binary):
    rep = hookbin.bench([str(binary)], runs=6, warmup=1)
    assert {"prepared subagent-start", "prepared session-start"} <= set(rep) <= set(hookbin.BENCH_EVENTS)
    assert all(name in hookbin.GO_ONLY for name in ("prepared subagent-start", "prepared session-start"))
    for name in ("prepared subagent-start", "prepared session-start", "session-start"):
        assert 0 < rep[name]["p50_ms"] <= rep[name]["p95_ms"], rep[name]


def test_only_the_prepared_arm_briefs_subagents():
    recorded = {"A": set(), "B": {"PreToolUse"}, "C": {"PreToolUse", "UserPromptSubmit"},
                "D": {"PreToolUse", "UserPromptSubmit", "PostToolUseFailure"}}
    for arm, events in recorded.items():
        assert set(paired.arm_settings(arm, "/x/mcm-engine", "http://kb/mcp")["hooks"]) == events
    hooks = paired.arm_settings("P", "/x/mcm-engine", "http://kb/mcp", hook_bin="/x/mcm-hook")["hooks"]
    assert set(hooks) == {"PreToolUse", "UserPromptSubmit", "PostToolUse", "Stop", "SubagentStart", "SessionStart"}
    (sub,) = hooks["SubagentStart"][0]["hooks"]
    assert sub["command"].endswith("/x/mcm-hook prepared subagent-start") and "async" not in sub
    assert "matcher" not in hooks["SubagentStart"][0]
    (start,) = hooks["SessionStart"][0]["hooks"]
    assert start["command"].endswith("/x/mcm-hook prepared session-start") and "async" not in start


def ctx(*texts, event="SubagentStart", agent="a1"):
    return {"type": "attachment", "isSidechain": True, "agentId": agent, "uuid": "u-" + agent,
            "attachment": {"type": "hook_additional_context", "content": list(texts), "hookName": event, "hookEvent": event}}


def side(record, agent="a1"):
    return {**record, "isSidechain": True, "agentId": agent}


def brief_rows(*records):
    return [r for r in ho.label_records(list(records)) if r["kind"] == "brief"]


def test_a_brief_is_used_when_the_subagent_opens_a_listed_entry_or_reruns_a_listed_command():
    (row,) = brief_rows(ctx(BRIEF), side(use("a", "Read", file_path="/p/x")), side(res("a")),
                        side(use("b", GET, entity_type="rule", entry_id=2074)), side(res("b")))
    assert row["outcome"] == "used" and row["ids"] == ["rule:2074"] and row["event"] == "SubagentStart"
    (row,) = brief_rows(ctx(BRIEF), side(use("a", command="cd /p && sh tools/deploy-check.sh 2>&1 | tail -5")), side(res("a")))
    assert row["outcome"] == "used"


def test_a_brief_is_not_used_when_five_calls_pass_without_either_and_unknown_when_nothing_follows():
    calls = []
    for i in range(5):
        calls += [side(use(f"c{i}", "Read", file_path=f"/p/{i}")), side(res(f"c{i}"))]
    late = [side(use("z", GET, entity_type="rule", entry_id=2074)), side(res("z"))]
    (row,) = brief_rows(ctx(BRIEF), *calls, *late)
    assert row["outcome"] == "not_used"
    (row,) = brief_rows(ctx(BRIEF), side(use("a", GET, entity_type="rule", entry_id=9)), side(res("a")))
    assert row["outcome"] == "not_used"
    (row,) = brief_rows(ctx(BRIEF))
    assert row["outcome"] == "unknown"
    (row,) = brief_rows(ctx(BRIEF), side(use("a", GET, entity_type="rule", entry_id=2074)), side(res("a", "NOT_FOUND", True)))
    assert row["outcome"] == "not_used", "a fetch that failed opened nothing"


def test_another_agents_calls_do_not_count_for_a_brief():
    (row,) = brief_rows(ctx(BRIEF, agent="a1"), side(use("a", GET, entity_type="rule", entry_id=2074), agent="a2"),
                        side(res("a"), agent="a2"), use("m", GET, entity_type="rule", entry_id=2074), res("m"))
    assert row["outcome"] == "unknown"


def test_the_brief_and_the_compact_picture_are_kinds_of_their_own_and_stay_out_of_the_judged_share():
    assert ho.kind_of(BRIEF) == "brief" and ho.kind_of(PICTURE) == "picture"
    compact = {"type": "attachment", "uuid": "u1", "attachment": {
        "type": "hook_additional_context", "hookEvent": "SessionStart", "hookName": "SessionStart",
        "content": ["[mcm-engine] This session was just compacted — the summary above dropped detail.\n\n" + PICTURE]}}
    got = {r["kind"]: r["outcome"] for r in ho.label_records([compact, use("a", "mcp__mcm-engine__get_resume_context"), res("a")])}
    assert got == {"session_start": "complied", "picture": "unmeasurable"}
    rep = ho.summarize(ho.label_records([ctx(BRIEF), side(use("b", GET, entity_type="rule", entry_id=2074)), side(res("b"))]))
    assert rep["by_kind"] == {"brief": {"used": 1}} and rep["labelled"] == 1


def test_a_directory_of_sessions_yields_the_briefs_in_its_subagent_files_and_nothing_else_from_them(tmp_path):
    stop = "[mcm-engine] STOP. Project contract requires a knowledge-base search before further work."
    write(tmp_path / "s1.jsonl", [{"type": "attachment", "uuid": "m1", "attachment": {
        "type": "hook_additional_context", "hookEvent": "PreToolUse", "toolUseID": "t0", "content": [stop]}},
        use("t0", command="ls"), res("t0"), use("t1", "mcp__mcm-engine__search", query="x"), res("t1")])
    write(tmp_path / "s1" / "subagents" / "agent-a1.jsonl", [
        ctx(BRIEF), {**ctx(stop, event="PreToolUse"), "uuid": "u2"},
        side(use("b", GET, entity_type="rule", entry_id=2074)), side(res("b"))])
    rows = ho.label_paths([tmp_path])
    assert sorted((r["kind"], r["outcome"], r["session"]) for r in rows) == [("brief", "used", "agent-a1"), ("gate", "complied", "s1")]
    named = ho.label_paths([tmp_path / "s1" / "subagents" / "agent-a1.jsonl"])
    assert sorted(r["kind"] for r in named) == ["brief", "gate"]


def test_the_subagent_battery_loads_and_asks_for_the_agent_tool():
    (task,) = paired.load_battery(BATTERY)
    assert task.id == "deploy-gate" and task.allow == ("Agent", "Task") and task.files.is_dir() and task.check.is_file()
    assert "48" not in task.prompt and "max_part_mb" not in task.prompt
    for other in ("pilot", "traps"):
        assert all(t.allow == () for t in paired.load_battery(BATTERY.parent.parent / other / "battery.json"))


@pytest.mark.skipif(os.name == "nt", reason="the fake client is a script with a shebang")
def test_a_task_that_asks_for_a_tool_gets_it_and_no_other_task_does(tmp_path, monkeypatch):
    claude = tmp_path / "claude"
    claude.write_text(f"#!{sys.executable}\n{FAKE_CLAUDE}", encoding="utf-8")
    claude.chmod(0o755)
    (tmp_path / "b").mkdir()
    (tmp_path / "b" / "check.py").write_text('print(\'{"success": true}\')\n', encoding="utf-8")
    (tmp_path / "b" / "battery.json").write_text(json.dumps([
        {"id": "plain", "prompt": "p", "check": "check.py"},
        {"id": "delegates", "prompt": "p", "check": "check.py", "allow": ["Agent", "Task"]}]), encoding="utf-8")
    log = tmp_path / "fake.log"
    monkeypatch.setenv("FAKE_LOG", str(log))
    plain, delegates = paired.load_battery(tmp_path / "b" / "battery.json")
    kw = dict(rep=0, out=tmp_path / "out", claude_bin=str(claude), engine_bin="e", model="sonnet", kb_url="u")
    assert paired.run_one(plain, "A", **kw)["error"] == ""
    assert paired.run_one(delegates, "A", **kw)["error"] == ""
    first, second = (json.loads(line)["argv"] for line in log.read_text(encoding="utf-8").splitlines())
    assert first[first.index("--allowedTools") + 1:] == paired.ALLOW
    assert second[second.index("--allowedTools") + 1:] == [*paired.ALLOW, "Agent", "Task"]
    monkeypatch.setenv("FAKE_DENY", "Agent")
    assert paired.run_one(plain, "A", **kw)["error"] == ""
    assert "denied" in paired.run_one(delegates, "A", **kw)["error"]


FAKE_CLAUDE = r'''
import json, os, sys
sys.stdin.read()
with open(os.environ["FAKE_LOG"], "a") as f:
    f.write(json.dumps({"argv": sys.argv[1:]}) + "\n")
denied = [{"tool_name": n} for n in os.environ.get("FAKE_DENY", "").split(",") if n]
print(json.dumps({"type": "system", "subtype": "init", "model": "m", "mcp_servers": [{"name": "mcm-engine", "status": "connected"}]}))
print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "num_turns": 1, "permission_denials": denied}))
'''


def _check(work):
    (task,) = paired.load_battery(BATTERY)
    return paired.grade(task, work)


def test_the_deploy_gate_check_passes_the_parents_value_and_fails_a_guess_or_no_change(tmp_path):
    (task,) = paired.load_battery(BATTERY)
    good, bad, same = (tmp_path / n for n in ("good", "bad", "same"))
    for work in (good, bad, same):
        shutil.copytree(task.files, work)
    cfg = "config/uploader.toml"
    (good / cfg).write_text((good / cfg).read_text(encoding="utf-8").replace("= 64", "= 48  # gate"), encoding="utf-8")
    (bad / cfg).write_text((bad / cfg).read_text(encoding="utf-8").replace("= 64", "= 32"), encoding="utf-8")
    assert _check(good) == {"success": True, "used_memory": True, "repeated_failure": False}
    assert _check(bad) == {"success": False, "used_memory": False, "repeated_failure": False}
    assert _check(same) == {"success": False, "used_memory": False, "repeated_failure": True}
    assert _check(tmp_path / "nothing") == {"success": False, "used_memory": False}


@needs_go
@pytest.mark.skipif(shutil.which("sh") is None, reason="needs a shell")
def test_the_deploy_gate_fact_is_shown_once_and_reaches_the_brief(binary, proj, tmp_path):
    (task,) = paired.load_battery(BATTERY)
    work = tmp_path / "work"
    shutil.copytree(task.files, work)
    run = lambda: subprocess.run(["sh", "tools/deploy-check.sh"], cwd=str(work), capture_output=True, text=True)
    first, second = run(), run()
    assert first.returncode == 1 and "must be 48" in first.stdout
    assert second.returncode == 1 and "48" not in second.stdout
    assert not any("48" in p.read_text(encoding="utf-8") for p in work.rglob("*") if p.is_file())
    t = write(tmp_path / "parent.jsonl", [{"type": "user", "message": {"content": task.prompt}}])
    hook(binary, proj, "picture", session_id="parent", transcript_path=t.as_posix())
    write(t, [{"type": "user", "message": {"content": task.prompt}},
              *failing("sh tools/deploy-check.sh", "Exit code 1\n" + first.stdout)[1:]])
    brief = context(hook(binary, proj, "prepared", "subagent-start", session_id="parent", agent_id="a1", agent_type="general-purpose",
                         hook_event_name="SubagentStart", transcript_path=t.as_posix()), "SubagentStart")
    assert "`sh tools/deploy-check.sh`" in brief and "max_part_mb must be 48" in brief
