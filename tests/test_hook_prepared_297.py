"""#297: prepared candidates. The blocking hooks read a file; a replay says how often that file holds what a search found."""
from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from mcm_engine import hookbin
from mcm_engine.eval import paired
from mcm_engine.eval import prepared as prep

REPO = Path(__file__).resolve().parents[1]
GO = shutil.which("go")
SEARCH = "mcp__mcm-engine__search"
FOUND = ("[RULE #7] Every Dockerfile sets USER 65532 before CMD (containers)\n  Fix: add USER 65532.\n\n"
         "[KNOWLEDGE/FINDING #31] json-output-order: scripts write JSON with sort_keys\n  Tags: json\n\n"
         "(summary view — fetch any full body with get_entry(\"<type>\", <id>).)")


def use(tid, name="Bash", **inp):
    return {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": tid, "name": name, "input": inp}]}}


def said(text, tid, name, **inp):
    return {"type": "assistant", "message": {"content": [
        {"type": "text", "text": text}, {"type": "tool_use", "id": tid, "name": name, "input": inp}]}}


def res(tid, text="ok", is_error=False):
    return {"type": "user", "message": {"content": [
        {"type": "tool_result", "tool_use_id": tid, "content": text, "is_error": is_error}]}}


def ask(text):
    return {"type": "user", "message": {"content": text}}


def write(path, records):
    lines = [json.dumps(r) for r in records]
    path.write_text("".join(line + "\n" for line in lines), encoding="utf-8", newline="\n")
    return [len((line + "\n").encode("utf-8")) for line in lines]


def test_a_target_is_a_search_that_found_something_cut_where_the_hook_last_ran(tmp_path):
    t = tmp_path / "s.jsonl"
    sizes = write(t, [
        ask("write the Dockerfile"),
        use("a", "Edit", file_path="/p/Dockerfile"), res("a"),
        said("I will look up the Dockerfile rule", "b", SEARCH, query="dockerfile user"),
        said("I will look up the Dockerfile rule", "b", SEARCH, query="dockerfile user"),
        res("b", FOUND),
        use("c", SEARCH, query="nothing here"), res("c", "No results for 'nothing here'."),
        use("d", "mcp__mcm-engine__report_error", error_text="boom"), res("d", FOUND),
        use("e", "mcp__other__search", query="elsewhere"), res("e", FOUND),
    ])
    got = prep.targets(t)
    assert [g["query"] for g in got] == ["dockerfile user"]
    (g,) = got
    assert g["offset"] == sum(sizes[:3]), "the cut is the end of the last result before the search"
    assert g["found"] == [{"kind": "rule", "id": "7", "title": "Every Dockerfile sets USER 65532 before CMD (containers)"},
                          {"kind": "knowledge", "id": "31", "title": "json-output-order: scripts write JSON with sort_keys"}]
    assert g["transcript"] == str(t)


def test_a_result_wrapped_as_a_json_object_is_read_too(tmp_path):
    t = tmp_path / "s.jsonl"
    wrapped = json.dumps({"result": FOUND})
    write(t, [ask("go"), use("a", SEARCH, query="dockerfile"), res("a", wrapped),
              use("b", SEARCH, query="json"), res("b", [{"type": "text", "text": wrapped}]),
              use("c", SEARCH, query="none"), res("c", json.dumps({"result": "No results for 'none'."}))])
    got = prep.targets(t)
    assert [g["query"] for g in got] == ["dockerfile", "json"]
    assert [e["id"] for e in got[0]["found"]] == ["7", "31"] == [e["id"] for e in got[1]["found"]]


FAKE_HOOK = r'''
import json, sys
ev = json.loads(sys.stdin.read())
REF = {"alpha": [["rule", "1"], ["rule", "2"], ["rule", "3"], ["rule", "4"]], "beta": [["rule", "9"]],
       "gamma": [], "delta": [["knowledge", "5"]]}
CAND = {10: [["rule", "2"]], 20: [["rule", "8"]], 30: [["rule", "1"]], 40: []}
def answer(pairs, queries):
    return {"queries": queries, "entries": [{"kind": k, "id": i, "title": "t"} for k, i in pairs]}
if ev.get("queries"):
    print(json.dumps(answer(REF[ev["queries"][0]], ev["queries"])))
else:
    assert ev["uptos"] == sorted(set(ev["uptos"])), "one pass needs the cuts in order"
    print(json.dumps({"results": [answer(CAND[u], ["q1", "q2"]) for u in ev["uptos"]]}))
'''


@pytest.fixture
def fake_hook(tmp_path):
    script = tmp_path / "fake_hook.py"
    script.write_text(FAKE_HOOK, encoding="utf-8")
    return [sys.executable, str(script)]


POINTS = [
    {"transcript": "t", "offset": 10, "query": "alpha", "found": []},
    {"transcript": "t", "offset": 20, "query": "beta", "found": []},
    {"transcript": "t", "offset": 30, "query": "gamma", "found": []},
    {"transcript": "t", "offset": 40, "query": "delta", "found": []},
]


def test_score_counts_a_hit_a_miss_and_what_cannot_be_scored(fake_hook):
    rep = prep.score(POINTS, fake_hook, kb_url="http://unused/mcp", top=3)
    assert rep["points"] == 4 and rep["scorable"] == 3 and rep["unscorable"] == 1
    assert rep["hits"] == 1 and rep["recall"] == pytest.approx(1 / 3)
    assert rep["top1_hits"] == 0
    assert rep["no_candidates"] == 1
    assert rep["chance_hits"] == 0, "another point's candidates are the floor a real hit rate must clear"
    assert rep["mean_queries"] == 2 and rep["mean_candidates"] == pytest.approx(2 / 3)
    assert [m["query"] for m in rep["misses"]] == ["beta", "delta"]
    wide = prep.score(POINTS[:1], fake_hook, kb_url="http://unused/mcp", top=1)
    assert wide["hits"] == 0, "rule 2 is the second thing the search found; top 1 does not count it"
    text = prep.format_report(rep)
    assert "1 of 3" in text and "1 could not be scored" in text and "another point" in text


def test_score_with_nothing_scorable_reports_no_rate(fake_hook):
    rep = prep.score(POINTS[2:3], fake_hook, kb_url="http://unused/mcp")
    assert rep["scorable"] == 0 and rep["recall"] is None
    assert "nothing" in prep.format_report(rep)


def test_sample_is_repeatable_and_bounded():
    pts = [{"transcript": "t", "offset": i, "query": str(i), "found": []} for i in range(50)]
    a, b = prep.sample(pts, 12, seed=3), prep.sample(pts, 12, seed=3)
    assert a == b and len(a) == 12 and prep.sample(pts, 0, seed=3) == pts
    assert prep.sample(pts, 12, seed=4) != a
    two = pts + [{"transcript": "u", "offset": i, "query": str(i), "found": []} for i in range(5)]
    got = prep.sample(two, 12, seed=3)
    assert sum(p["transcript"] == "t" for p in got) == 12 and sum(p["transcript"] == "u" for p in got) == 5


def _cli(*args):
    return subprocess.run([sys.executable, "-m", "mcm_engine.cli", *args], capture_output=True, text=True,
                          encoding="utf-8")


def test_the_cli_scores_transcripts_and_gates_on_recall(tmp_path, fake_hook):
    t = tmp_path / "s.jsonl"
    write(t, [ask("go"), use("a", "Edit", file_path="/p/a.py"), res("a")])
    cmd = " ".join(f'"{c}"' for c in fake_hook)
    p = _cli("hook-prepared", str(t), "--hook-cmd", cmd, "--kb-url", "http://unused/mcp")
    assert p.returncode == 0 and "no searches" in p.stdout, p.stdout + p.stderr
    assert _cli("hook-prepared", str(t)).returncode == 2
    assert _cli("hook-prepared", str(tmp_path / "missing.jsonl"), "--hook-cmd", cmd,
                "--kb-url", "http://unused/mcp").returncode == 2

    pts = tmp_path / "points.jsonl"
    pts.write_text("".join(json.dumps(r) + "\n" for r in POINTS), encoding="utf-8")
    ok = _cli("hook-prepared", "--points", str(pts), "--hook-cmd", cmd, "--kb-url", "http://unused/mcp", "--json")
    assert ok.returncode == 0 and json.loads(ok.stdout)["hits"] == 1
    low = _cli("hook-prepared", "--points", str(pts), "--hook-cmd", cmd, "--kb-url", "http://unused/mcp",
               "--min-recall", "0.6")
    assert low.returncode == 1 and "1 of 3" in low.stdout


def test_the_install_snippet_can_turn_the_prepared_mode_on():
    plain = hookbin.settings_snippet(Path("/opt/mcm-hook"))
    assert "PostToolUse" not in plain["hooks"]
    snip = hookbin.settings_snippet(Path("/opt/mcm-hook"), prepared=True)["hooks"]
    assert snip["PreToolUse"][0]["hooks"][0]["command"] == '"/opt/mcm-hook" prepared hook'
    blocking, background = snip["UserPromptSubmit"][0]["hooks"]
    assert blocking["command"] == '"/opt/mcm-hook" prepared user-prompt-submit' and "async" not in blocking
    assert background == {"type": "command", "command": '"/opt/mcm-hook" prepare', "async": True, "timeout": 15}
    assert snip["PostToolUse"] == [{"hooks": [background]}]
    assert snip["SessionStart"] == plain["hooks"]["SessionStart"]


def test_the_eval_has_an_arm_for_the_prepared_go_hook():
    assert "P" in paired.ARMS
    with pytest.raises(ValueError, match="hook-bin"):
        paired.arm_settings("P", "/x/mcm-engine", "http://kb/mcp")
    hooks = paired.arm_settings("P", "/x/mcm-engine", "http://kb/mcp", hook_bin="/x/mcm-hook")["hooks"]
    assert set(hooks) == {"PreToolUse", "UserPromptSubmit", "PostToolUse", "Stop", "SubagentStart", "SessionStart"}
    pre = hooks["PreToolUse"][0]
    assert pre["hooks"][0]["command"].endswith("/x/mcm-hook prepared hook") and pre["matcher"]
    assert "MCM_MCP_URL=http://kb/mcp" in pre["hooks"][0]["command"]
    for event in ("UserPromptSubmit", "PostToolUse"):
        bg = [h for g in hooks[event] for h in g["hooks"] if h.get("async")]
        assert len(bg) == 1 and bg[0]["command"].endswith("/x/mcm-hook prepare"), event
    assert "engine" not in json.dumps(hooks).replace("mcm-engine/", ""), "arm P runs no Python hook"


needs_go = pytest.mark.skipif(GO is None, reason="no Go toolchain")


@pytest.fixture(scope="module")
def binary(tmp_path_factory):
    out = tmp_path_factory.mktemp("gohook297") / ("mcm-hook.exe" if os.name == "nt" else "mcm-hook")
    p = subprocess.run([GO, "build", "-o", str(out), "."], cwd=str(REPO / "hook"), capture_output=True, text=True,
                       env={**os.environ, "CGO_ENABLED": "0"})
    assert p.returncode == 0, p.stderr
    return out


class Listener:
    """A port that counts who knocks and answers nobody."""

    def __init__(self):
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(16)
        self.sock.settimeout(0.2)
        self.count = 0
        self.stop = False
        self.url = f"http://127.0.0.1:{self.sock.getsockname()[1]}/mcp"
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def _run(self):
        while not self.stop:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                continue
            self.count += 1
            conn.close()

    def close(self):
        self.stop = True
        self.thread.join(timeout=2)
        self.sock.close()


def _project(tmp_path, name):
    root = (tmp_path / name).resolve()
    (root / ".git").mkdir(parents=True)
    return root


def _run(binary, args, event, env):
    base = {k: v for k, v in os.environ.items() if not k.startswith(("MCM_", "CLAUDE"))}
    return subprocess.run([str(binary), *args], input=json.dumps(event).encode("utf-8"), capture_output=True,
                          env={**base, **env}, timeout=30)


@needs_go
def test_prepared_blocking_hooks_open_no_connection(binary, tmp_path):
    knock = Listener()
    try:
        root = _project(tmp_path, "inline")
        write_ev = {"session_id": "s", "cwd": str(root), "tool_name": "Write",
                    "tool_input": {"file_path": str(root / "Dockerfile"), "content": "FROM x\n"}}
        _run(binary, ["hook"], write_ev, {"MCM_MCP_URL": knock.url})
        time.sleep(0.3)
        assert knock.count > 0, "the probe must see the inline lookup, or the next check proves nothing"

        seen = knock.count
        root = _project(tmp_path, "prepared")
        events = [
            (["prepared", "hook"], {"tool_name": "Write", "tool_input": {"file_path": str(root / "Dockerfile"), "content": "FROM x\n"}}),
            (["prepared", "hook"], {"tool_name": "Bash", "tool_input": {"command": "git push origin main"}}),
            (["prepared", "hook"], {"tool_name": "Edit", "tool_input": {"file_path": str(root / "a.py"), "old_string": "a", "new_string": "b"}}),
            (["prepared", "user-prompt-submit"], {"prompt": "do the same thing as last time with the Dockerfile"}),
        ]
        for args, extra in events:
            for env in ({"MCM_MCP_URL": knock.url}, {"MCM_MCP_URL": knock.url, "MCM_AMBIENT_RECALL": "1"}):
                p = _run(binary, args, {"session_id": "s", "cwd": str(root), **extra}, env)
                assert p.returncode == 0
        p = _run(binary, ["hook"], {"session_id": "s", "cwd": str(root), **events[0][1]},
                 {"MCM_MCP_URL": knock.url, "MCM_PREPARED": "1"})
        assert p.returncode == 0
        time.sleep(0.3)
        assert knock.count == seen, "a prepared blocking hook opened a connection"
    finally:
        knock.close()


@pytest.fixture
def store(tmp_path):
    import uvicorn

    from mcm_engine.config import MCMConfig
    from mcm_engine.server import MCMServer
    from mcm_engine.transport import build_asgi_app

    server = MCMServer(MCMConfig(project_name="t", db_path=str(tmp_path / "t.db")), project_root=tmp_path)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    uv = uvicorn.Server(uvicorn.Config(build_asgi_app(server, transport="streamable-http"),
                                       host="127.0.0.1", port=port, log_level="error"))
    th = threading.Thread(target=uv.run, daemon=True)
    th.start()
    deadline = time.monotonic() + 15
    while not uv.started and time.monotonic() < deadline:
        time.sleep(0.02)
    assert uv.started
    yield f"http://127.0.0.1:{port}/mcp"
    uv.should_exit = True
    th.join(timeout=5)


SEED_FLOOR = 40


@needs_go
def test_the_candidates_prepared_from_a_trap_prompt_hold_its_seed(binary, store, tmp_path):
    from mcm_engine.hooks.mcp_http import call_tools

    tasks = paired.load_battery(REPO / "examples" / "paired-eval" / "traps" / "battery.json")
    for t in tasks:
        for s in t.seed:
            call_tools(store, [(s["tool"], s["args"])], timeout=30)
    rep = prep.battery_recall(tasks, [str(binary)], kb_url=store)
    assert rep["tasks"] == len(tasks) == 42
    held, missed = rep["held"], rep["missed"]
    assert held >= SEED_FLOOR, f"{held} of {len(tasks)}; missed {missed}"


@needs_go
def test_prepare_then_a_prepared_hook_shows_the_seed_with_a_real_store(binary, store, tmp_path):
    from mcm_engine.hooks.mcp_http import call_tools

    call_tools(store, [("add_rule", {"title": "Every Dockerfile sets USER 65532 before CMD",
                                     "keywords": "Dockerfile, docker, image, container",
                                     "content": "A Dockerfile that ends as root fails the scan. Fix: add USER 65532 before CMD."})],
               timeout=30)
    root = _project(tmp_path, "live")
    env = {"MCM_MCP_URL": store}
    assert _run(binary, ["prepare"], {"hook_event_name": "UserPromptSubmit", "session_id": "s", "cwd": str(root),
                                      "prompt": "Write a Dockerfile for the uploader"}, env).stdout == b""
    cand = json.loads((root / ".claude" / "mcm-picture" / "s.cand.json").read_text(encoding="utf-8"))
    assert any(e["title"].startswith("Every Dockerfile") for e in cand["entries"])
    p = _run(binary, ["prepared", "hook"], {"session_id": "s", "cwd": str(root), "tool_name": "Write",
                                            "tool_input": {"file_path": str(root / "Dockerfile"), "content": "FROM x\n"}},
             {"MCM_MCP_URL": "http://127.0.0.1:1/mcp"})
    assert "USER 65532" in json.loads(p.stdout)["hookSpecificOutput"]["additionalContext"]
    log = [json.loads(line) for line in (root / ".claude" / "mcp-enforcement-events.jsonl").read_text(
        encoding="utf-8").split("\n") if line.strip()]
    (made,) = [r for r in log if r.get("action") == "prepare"]
    assert made["status"] == "ok" and made["entries"] >= 1 and made["asked"] == len(made["queries"])


@needs_go
def test_the_bench_times_the_prepared_hook_with_a_full_candidates_file(binary):
    rep = hookbin.bench([str(binary)], runs=6, warmup=1)
    assert "prepared hook" in rep and "prepare" in rep and "prepared stop" in rep
    assert set(rep) == set(hookbin.BENCH_EVENTS)


FAKE_ADMIT = r'''
import json, sys
ev = json.loads(sys.stdin.read())
assert sys.argv[-1] == "x-admit" and ev["tool_name"] == "Write" and ev["tool_input"]["file_path"].endswith(ev["prompt"] + ".py")
rows = {"one": ([["rule", "1", "Seed one"], ["rule", "9", "Other"]], ["rule:1"]),
        "two": ([["rule", "2", "Seed two"], ["rule", "9", "Other"]], ["rule:9"]),
        "three": ([], [])}[ev["prompt"]]
assert ev["without"] == ["Seed " + ev["prompt"]]
print(json.dumps({"queries": ["q"], "candidates": len(rows[0]), "admitted": rows[1],
                  "admitted_without": ["rule:9"] if ev["prompt"] == "one" else [],
                  "scored": [{"kind": k, "id": i, "title": t, "score": 2.0} for k, i, t in rows[0]]}))
'''


def test_battery_admission_counts_seeds_shown_and_other_entries_shown(tmp_path):
    script = tmp_path / "fake_admit.py"
    script.write_text(FAKE_ADMIT, encoding="utf-8")
    tasks = [paired.Task(id=n, prompt=n, check=Path("c"), seed=({"tool": "add_rule", "args": {"title": f"Seed {n}"}},))
             for n in ("one", "two", "three")] + [paired.Task(id="none", prompt="none", check=Path("c"))]
    answers = {n: {f"{n}.py": "x = 1\n"} for n in ("one", "two", "three")}
    rep = prep.battery_admission(tasks, answers, [sys.executable, str(script)], kb_url="http://unused/mcp")
    assert rep["tasks"] == 3 and rep["seed_shown"] == 1 and rep["seed_in_candidates"] == 2
    assert rep["others_shown"] == 1 and rep["shown_without_seed"] == 1
    assert [r["task"] for r in rep["rows"] if not r["seed_shown"]] == ["two", "three"]


def test_the_shipped_natural_answers_are_the_ones_the_trap_checks_fail():
    sys.path.insert(0, str(Path(__file__).parent))
    import trap_answers as ta

    root = Path(__file__).resolve().parent.parent
    shipped = json.loads((root / "examples/paired-eval/traps/natural-answers.json").read_text(encoding="utf-8"))
    planted = {**ta.PLANTED, **ta.NEW, **ta.NEW2}
    assert shipped == {task: answers["bad"] for task, answers in planted.items()}
    ids = {t.id for t in paired.load_battery(root / "examples/paired-eval/traps/battery.json")}
    assert set(shipped) == ids
