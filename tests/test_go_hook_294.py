"""#294: the Go hook is held to the contract cases it has reached, and to no fewer."""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from mcm_engine.eval import hook_contract as hc

REPO = Path(__file__).resolve().parents[1]
HOOK = REPO / "hook"
CASES = REPO / "tests" / "hook_contract" / "cases"
PASSING = HOOK / "PASSING.txt"

DIFFERS = HOOK / "DIFFERS.txt"

GO = shutil.which("go")


def _differs():
    rows = [l.split("\t", 1) for l in DIFFERS.read_text(encoding="utf-8").split("\n") if l]
    return {name: why for name, why in rows}


def test_ci_has_a_go_toolchain():
    if os.environ.get("CI"):
        assert GO, "CI must build the Go hook; these tests would otherwise skip unseen"


pytestmark = pytest.mark.skipif(GO is None, reason="no Go toolchain")


def _go(*args, **kw):
    return subprocess.run([GO, *args], cwd=str(HOOK), capture_output=True, text=True,
                          encoding="utf-8", **kw)


@pytest.fixture(scope="module")
def binary(tmp_path_factory):
    out = tmp_path_factory.mktemp("gohook") / ("mcm-hook.exe" if os.name == "nt" else "mcm-hook")
    p = _go("build", "-o", str(out), ".", env={**os.environ, "CGO_ENABLED": "0"})
    assert p.returncode == 0, p.stderr
    return out


def test_it_builds_without_cgo_and_with_only_the_standard_library(binary):
    assert binary.stat().st_size > 0
    assert "require" not in (HOOK / "go.mod").read_text(encoding="utf-8")
    assert not (HOOK / "go.sum").exists()


def test_go_vet_fmt_and_unit_tests_are_clean():
    assert _go("vet", "./...").returncode == 0
    fmt = subprocess.run([shutil.which("gofmt") or "gofmt", "-l", "."], cwd=str(HOOK),
                         capture_output=True, text=True, encoding="utf-8")
    assert fmt.stdout.strip() == "", f"gofmt would change: {fmt.stdout}"
    p = _go("test", "-timeout", "240s", "./...")
    assert p.returncode == 0, p.stdout + p.stderr


def test_it_builds_for_every_release_target(tmp_path):
    for goos, goarch in (("linux", "amd64"), ("linux", "arm64"), ("darwin", "amd64"),
                         ("darwin", "arm64"), ("windows", "amd64"), ("windows", "arm64")):
        p = _go("build", "-o", str(tmp_path / f"h-{goos}-{goarch}"), ".",
                env={**os.environ, "CGO_ENABLED": "0", "GOOS": goos, "GOARCH": goarch})
        assert p.returncode == 0, f"{goos}/{goarch}: {p.stderr}"


def test_the_go_hook_passes_exactly_the_cases_it_is_listed_for(binary):
    listed = set(PASSING.read_text(encoding="utf-8").split())
    known = {c["name"] for c in hc.load_cases(CASES)}
    assert listed <= known, f"listed but not a case: {sorted(listed - known)}"
    results = hc.run(CASES, [str(binary)])
    passed = {r.name for r in results if r.ok}
    regressed = {r.name: r.diffs[:3] for r in results if r.name in listed and not r.ok}
    assert not regressed, f"listed in hook/PASSING.txt but failing: {regressed}"
    assert passed == listed, f"now passing, add to hook/PASSING.txt: {sorted(passed - listed)}"
    differs = _differs()
    assert set(differs) <= known and not set(differs) & listed
    assert not set(differs) & passed, "listed in hook/DIFFERS.txt but passing"
    assert all(len(why) > 20 for why in differs.values())
    assert listed | set(differs) == known, f"neither passing nor a stated difference: {sorted(known - listed - set(differs))}"
    assert len(differs) <= 4


def test_the_passing_list_is_sorted_and_has_no_repeats():
    lines = PASSING.read_text(encoding="utf-8").split()
    assert lines == sorted(set(lines))


def test_a_fault_or_an_unknown_command_exits_0_and_says_nothing(binary):
    for args, stdin in ((["hook"], "\x00\xff not json"), (["no-such-command"], "{}"), ([], "{}"),
                        (["hook"], '{"tool_name": 5}'), (["hook"], '{"tool_name": "Bash", "cwd": 7}')):
        p = subprocess.run([str(binary), *args], input=stdin.encode("utf-8", "surrogateescape"),
                           capture_output=True)
        assert (p.returncode, p.stdout, p.stderr) == (0, b"", b""), (args, stdin, p)


def test_the_runner_and_the_go_sources_never_take_the_platform_line_ending():
    import ast
    tree = ast.parse((REPO / "src/mcm_engine/eval/hook_contract.py").read_text(encoding="utf-8"))
    loose = [n.lineno for n in ast.walk(tree)
             if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
             and n.func.attr == "write_text" and "newline" not in {k.arg for k in n.keywords}]
    assert not loose, f"write_text without newline= at lines {loose}: CRLF on Windows"
    attrs = (REPO / ".gitattributes").read_text(encoding="utf-8").split("\n")
    assert "hook/** text eol=lf" in attrs
    assert "tests/hook_contract/cases/*.json text eol=lf" in attrs


_EXTRA_COMMANDS = [
    "git add -A", "git add .", "git add --all", "git add -- .", "git add -uA", "git -C /x add .", "git add src/a.py",
    "/usr/bin/git add -A", "echo 'git add -A'", "echo \"git add -A\"", "echo git add -A", "git commit -m 'git add -A'",
    "bash -c 'git add -A'", "sh -c \"bash -c 'git add .'\"", "zsh -lc 'git add --all'", "bash -c 'echo hi'",
    "bash -c \"sh -c \\\"zsh -c 'dash -c \\\\\\\"git add -A\\\\\\\"'\\\"\"",
    "cat <<EOF\ngit add -A\nEOF", "cat <<'EOF'\ngit add -A\nEOF\ngit add .", "cat <<-EOF\n\tgit add -A\n\tEOF\nls",
    "pytest -q | tail -5 && git commit -m x", "pytest -q 2>&1 | tail && git commit -m x", "pytest -q && git commit -m x",
    "set -o pipefail; pytest -q | tail && git commit -m x", "make test | tee log && git commit -am x", "make build | tee log && git commit -am x",
    "uv run pytest | tail -3 && git add a && git commit -m x", "npm test | cat && git commit -m x", "go test ./... | tail && git commit",
    "cargo test |& tail && git commit -m x", "pytest | tail; git commit -m x", "pytest | tail || git commit -m x",
    "while pgrep -f 'soh run' >/dev/null; do sleep 5; done", "until ! pgrep -f x; do sleep 1; done", "while pgrep x; do sleep 1; done",
    "for i in 1 2; do pgrep -lf foo; done", "pgrep -f foo", "while true; do sleep 1; done; pgrep -f x", "while pgrep -af x; do :; done",
    "launchctl bootout gui/501/com.unxmaal.localharness.worker", "launchctl disable system/com.other", "launchctl list",
    "sudo launchctl unload ~/Library/LaunchAgents/com.unxmaal.localharness.plist", "launchctl kickstart com.unxmaal.localharness.x",
    "pytest -n auto", "pytest -nauto", "pytest --numprocesses=auto", "pytest --numprocesses auto", "pytest -n 6", "uv run pytest tests -n auto -q",
    "PYTEST_ADDOPTS='-n auto' make test", "PYTEST_ADDOPTS=-nauto pytest", "make test ARGS='-n auto'", "echo -n auto", "tox -- -n auto",
    "gh pr merge 3", "gh pr merge 3 --squash", "gh pr merge 3 --auto --squash", "gh pr merge --disable-auto 3", "gh pr view 3", "gh pr list",
    "sudo -u root gh pr merge 3", "timeout 30 gh pr merge 5 --squash", "env GH_TOKEN=x gh pr merge 9", "rtk gh pr merge 1", "(gh pr merge 2)",
    "git checkout -- a.py", "git restore a.py", "git restore --staged a.py", "git checkout main", "git checkout .", "cd sub && git checkout -- x",
    "timeout -k 5 10 git add .", "nice -n 5 git add -A", "xargs -n 1 git add -A", "uv run git add -A", "env -u FOO git add -A", "FOO=1 BAR=2 git add .",
    "time git add -A", "nohup git add -A &", "command git add -A", "exec git add .", "! git add -A", "doas git add -A", "stdbuf -oL git add .",
    "echo 'unterminated && git add -A", "echo \"unterminated ; git add .", "a\\\ngit add -A", "ls;git add -A", "ls&&git add .", "ls|git add -A",
    "git add -A 2>&1", "git add . &> log", "git add -A >&2", "true 2>&1 | tail && git add .", "", " ", ";", "&&", "git", "git add", "é ü 'git add -A'",
]


def _command_bank():
    import ast
    bank = set()
    for name in ("test_deny_wrappers_306.py", "test_hook_deny_table.py"):
        tree = ast.parse((REPO / "tests" / name).read_text(encoding="utf-8"))
        bank |= {n.value for n in ast.walk(tree) if isinstance(n, ast.Constant)
                 and isinstance(n.value, str) and " " in n.value.strip() and len(n.value) < 400}
    return sorted(bank | set(_EXTRA_COMMANDS))


def test_go_and_python_deny_the_same_commands(binary, tmp_path):
    import json
    from mcm_engine.hooks.deny_table import Context, deny_message, find_denial
    (tmp_path / ".git").mkdir()
    bank = _command_bank()
    assert len(bank) > 150, len(bank)
    env = {k: v for k, v in os.environ.items() if not k.startswith(("MCM_", "CLAUDE"))}
    env.update(HOME=str(tmp_path), USERPROFILE=str(tmp_path), MCM_LESSONS="0", MCM_COVERAGE_GATE="0")
    differ, denied = [], 0
    for i, cmd in enumerate(bank):
        want = find_denial(cmd, Context(cwd=tmp_path))
        event = {"session_id": f"d{i}", "cwd": str(tmp_path), "tool_name": "Bash",
                 "tool_input": {"command": cmd}}
        p = subprocess.run([str(binary), "hook"], input=json.dumps(event).encode("utf-8"),
                           capture_output=True, env=env)
        out = json.loads(p.stdout)["hookSpecificOutput"] if p.stdout.strip() else {}
        got = out.get("permissionDecisionReason", "") if out.get("permissionDecision") == "deny" else ""
        expect = deny_message(want) if want else ""
        denied += bool(want)
        if got != expect:
            differ.append((cmd, expect[:60], got[:60]))
    assert not differ, f"{len(differ)} of {len(bank)} differ: {differ[:5]}"
    assert denied > 60, denied


def _ask(binary, command, payload, home):
    import json
    env = {**os.environ, "HOME": str(home), "USERPROFILE": str(home)}
    p = subprocess.run([str(binary), command], input=json.dumps(payload).encode("utf-8"),
                       capture_output=True, env=env)
    return json.loads(p.stdout)


_PATHS = [
    "src/mcm_engine/hooks/lessons.py", "/Users/x/projects/app/deploy-prod.sh", "a.py", "README.md", ".env",
    "dir.d/file", "x/y/release_notes.txt", "tests/test_hook_contract_294.py", "..", "/", "",
    "src/pkg/sub/mod.py", "'quoted_name.py'", "notes/some-long-name.tar.gz", "Makefile", "lib/utils.py",
    "C:/work/thing_one.go", "-dash.py", "docs/é_ünïcode-name.md", "src/a/__init__.py", "x/src/y.py\n",
]


def test_go_and_python_build_the_same_lesson_query(binary, tmp_path, monkeypatch):
    from mcm_engine.hooks.lessons import action_terms
    monkeypatch.setenv("HOME", str(tmp_path))
    actions = [("Bash", {"command": c}) for c in _command_bank()]
    actions += [(t, {"file_path": p}) for p in _PATHS for t in ("Edit", "Write", "MultiEdit")]
    actions += [("Edit", {"path": "src/app/x_y_z.py"}), ("Bash", {}), ("Bash", {"command": None}),
                ("Read", {"file_path": "a.py"}), ("NotebookEdit", {"notebook_path": "n.ipynb"})]
    assert len(actions) > 250
    differ = []
    for tool, ti in actions:
        want = action_terms(tool, ti)
        want = {"terms": want.terms, "strong": sorted(want.strong), "flags": sorted(want.flags),
                "query": want.query}
        got = _ask(binary, "x-terms", {"tool_name": tool, "tool_input": ti}, tmp_path)
        if got != want:
            differ.append((tool, ti, want, got))
    assert not differ, f"{len(differ)} of {len(actions)} differ: {differ[:3]}"


def _case_material():
    import json
    texts, actions = set(), []

    def walk(v):
        if isinstance(v, dict):
            if isinstance(v.get("tool_input"), dict) and isinstance(v.get("tool_name"), str):
                actions.append((v["tool_name"], v["tool_input"]))
            for x in v.values():
                walk(x)
        elif isinstance(v, list):
            for x in v:
                walk(x)
        elif isinstance(v, str) and ("[RULE #" in v or "[NEGATIVE #" in v):
            texts.add(v)

    for path in sorted(CASES.glob("*.json")):
        walk(json.loads(path.read_text(encoding="utf-8")))
    return sorted(texts), actions


_EXTRA_TEXTS = [
    "[RULE #0012] deploy-prod.sh must run from a clean tree (ops)\n  Body text. FIX: stash first then run it again\n  Match: deploy-prod",
    "[NEGATIVE #9] git add -A swept in scratch files\n  Why: untracked files\n  Fix: stage named files only\n  Match: git add -A",
    "[RULE #31] pytest -n auto starves the machine (testing)\n  FIX: use -n 6\u2026 (get_entry('rule', 31) for full)\n  Match: pytest -n auto",
    "[RULE #44] " + "long title word " * 20 + "about lessons (hooks)\n  PREFIX: no. XFIX: no. FIX: " + "w " * 150 + "\n  Match: lessons",
    "[NEGATIVE #5] gh pr merge by an agent\n  Fix:\n  Match: gh pr merge --squash",
    "(summary view \u2014 fetch any full body)\n[RULE #6] release_notes are generated (docs)\n\n  FIX:   regenerate\n(summary view)",
    "[RULE #7] docker compose down --volumes drops data (ops)\n  Match: docker compose down\n[RULE #7] duplicate id\n  Match: docker",
    "[RULE #8] no match line for kubectl delete namespace (k8s)\n  body only FIX: do not",
    "[RULE #50] git push with a lease is fine (workflow)\n  Match: --force-with-lease and x--force and --forced",
    "[RULE #51] git push forced over main (workflow)\n  Match: said --force, then stopped",
    "[RULE #52] xgit pushy (workflow)\n  Match: repush and push2 and a git-push or git.",
    "[RULE #53] uv is fine (tools)\n  Match: uvx and (uv) and uv",
    "[RULE #54] the prefix case (hooks)\n  PREFIX: never this. Then FIX: take this one  \n  Match: lessons prefix",
    "[RULE #60] docker compose teardown (ops)\n  Match: shutdown and xdocker",
    "[RULE #61] merge the pre-release notes (docs)\n  Match: ghost and pr with --squash",
]


def test_go_and_python_rank_and_render_the_same_lessons(binary, tmp_path, monkeypatch):
    from mcm_engine.hooks.lessons import action_terms, rank, render
    monkeypatch.setenv("HOME", str(tmp_path))
    texts, actions = _case_material()
    texts = texts + _EXTRA_TEXTS
    assert len(texts) > 15, len(texts)
    actions = [a for a in actions if a[0] in ("Bash", "Edit", "Write", "MultiEdit", "shell")]
    actions += [("Bash", {"command": c}) for c in _command_bank()[::3]]
    actions += [("Edit", {"file_path": p}) for p in _PATHS]
    actions += [("Bash", {"command": c}) for c in (
        "git push --force", "git push --force origin main", "uv sync", "uv run x", "git push",
        "pytest -n auto -q", "gh pr merge 3 --squash", "docker compose down --volumes")]
    seen, uniq = set(), []
    for tool, ti in actions:
        key = repr((tool, sorted(ti.items(), key=repr)))
        if key not in seen:
            seen.add(key)
            uniq.append((tool, ti))
    differ, ranked_any = [], 0
    for tool, ti in uniq:
        ranked = rank(action_terms(tool, ti), texts)
        ranked_any += bool(ranked)
        want = {"keys": [l.key for l in ranked], "scores": [l.score for l in ranked],
                "text": render(ranked) if ranked else ""}
        got = _ask(binary, "x-rank", {"tool_name": tool, "tool_input": ti, "texts": texts}, tmp_path)
        if got != want:
            differ.append((tool, ti, want, got))
    assert not differ, f"{len(differ)} of {len(uniq)} differ: {differ[:2]}"
    assert ranked_any > 10, ranked_any


_ODD_ENTRIES = [
    {"lessons_shown": {"rule:7": "x"}}, {"lessons_shown": {"rule:7": None}}, {"lessons_shown": {"rule:7": 1.5}},
    {"lessons_shown": {"rule:7": [1]}}, {"lesson_calls": 70, "lessons_shown": {"rule:7": 3, "rule:9": 60}},
    {"ambient_suggested": [1, None, "x"]}, {"covered_topics": {"app": "x"}}, {"covered_topics": {"app": None}},
    {"last_compaction_at": 5, "covered_topics": {"app": 2}}, {"metrics": {"loc_added": "x"}},
    {"edited_files": {"a": "x"}}, {"metrics": {"edit_cycles_max": 2.5}}, {"fixation_locus": 5, "fixation_run": 3},
    {"builtin_calls": 7, "warn_emitted": "yes"}, {"mutator_calls": 19, "gap_emitted": 0}, {},
    {"injected_topics": {"widget_factory": "x"}}, {"injected_topics": {"widget_factory": "<fresh>", "old": 5}},
    {"injected_topics": {"widget_factory": 5}}, {"failure_lookups": {"k": "x"}}, {"failure_lookups": {"k": 5, "j": "<fresh>"}},
    {"covered_topics": {"widget_factory": 5, "x": "<fresh>", "app": "<fresh>"}}, {"fixation_events": 3, "metrics": {"loc_added": 4, "loc_removed": [1]}},
    {"first_seen_at": 5, "metrics": {"loc_churned": 0, "code_lines_added": 2.50}}, {"metrics": {}, "fixation_events": 0},
    {"metrics": {"loc_added": 1.0, "edit_cycles_max": 1.0}, "edited_files": {"app.py": 1.0}},
    {"metrics": {"edit_cycles_max": 9}, "edited_files": {"app.py": 2.5}}, {"edited_files": {"app.py": -3}},
    {"metrics": {"loc_removed": True, "loc_churned": None}}, {"edited_files": {"app.py": "2"}, "metrics": {"edit_cycles_max": "x"}},
]
_ODD_EVENTS = [
    ("hook", {"tool_name": "Bash", "tool_input": {"command": "git push --force"}}),
    ("hook", {"tool_name": "Bash", "tool_input": {"command": "rm -rf app"}}),
    ("hook", {"tool_name": "Edit", "tool_input": {"file_path": "app.py", "old_string": "a", "new_string": "b\n# c"}}),
    ("user-prompt-submit", {"prompt": "remember the widget_factory thing"}),
    ("post-tool-use-failure", {"tool_name": "Bash", "error": "Exit code 1\nfoo: error: widget_factory broke at 0x1f"}),
    ("post-tool-use-failure", {"tool_name": 5, "error": "boom in widget_factory"}),
    ("pre-compact", {"trigger": "manual", "custom_instructions": "keep the plan"}),
    ("session-start", {"source": "compact"}),
    ("session-end", {}),
    ("session-end", {"transcript_path": "<transcript>"}),
]
_ODD_TEXT = ("[RULE #7] git push --force to main is banned (workflow)\n  FIX: open a revert PR\n"
             "  Match: git push --force")
_TRANSCRIPT = (
    '{"message": {"usage": {"input_tokens": 10, "output_tokens": "7", "cache_read_input_tokens": 2.9}}}\n'
    'not json\n\n[1]\n{"usage": {"input_tokens": true, "cache_creation_input_tokens": 1e2}}\r\n'
    '{"message": {"usage": null}, "usage": {"output_tokens": 3}}\n')


def test_go_and_python_agree_on_odd_inner_state_with_a_live_server(binary, tmp_path):
    import http.server
    import json
    import sys
    import threading

    calls = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_DELETE(self):
            self.send_response(200)
            self.end_headers()

        def do_POST(self):
            msg = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if "id" not in msg:
                self.send_response(202)
                self.end_headers()
                return
            if msg["method"] == "tools/call":
                calls.append(json.dumps(msg["params"], sort_keys=True))
            result = ({"protocolVersion": "2025-03-26"} if msg["method"] == "initialize"
                      else {"content": [{"type": "text", "text": _ODD_TEXT}]})
            body = json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": result}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_port}/mcp"
    transcript = tmp_path / "t.jsonl"
    transcript.write_bytes(_TRANSCRIPT.encode("utf-8"))

    def mask(v):
        if isinstance(v, dict):
            return {k: mask(x) for k, x in v.items()}
        if isinstance(v, list):
            return [mask(x) for x in v]
        return "<now>" if isinstance(v, float) and v > fresh - 1 else v

    import time
    fresh = time.time() - 100

    def run(cmd, n, entry, extra):
        d = tmp_path / f"{n}"
        (d / ".claude").mkdir(parents=True)
        (d / ".git").mkdir()
        sp = d / ".claude" / "mcp-enforcement-state.json"
        seeded = json.dumps({"s": dict(entry, last_reset_at="<fresh>", first_seen_at=entry.get("first_seen_at", "t"))})
        sp.write_text(seeded.replace('"<fresh>"', repr(fresh)), encoding="utf-8", newline="\n")
        event = {"session_id": "s", "cwd": str(d), **extra}
        if event.get("transcript_path"):
            event["transcript_path"] = str(transcript)
        env = {k: v for k, v in os.environ.items() if not k.startswith(("MCM_", "CLAUDE"))}
        env.update(HOME=str(d), USERPROFILE=str(d), MCM_MCP_URL=url, MCM_AMBIENT_RECALL="1",
                   MCM_LESSONS_BUDGET_S="5", MCM_KB_RULES="0")
        del calls[:]
        p = subprocess.run(cmd, input=json.dumps(event).encode("utf-8"), capture_output=True, env=env)
        ep = d / ".claude" / "mcp-enforcement-events.jsonl"
        events = [json.loads(l) for l in ep.read_text(encoding="utf-8").split("\n") if l] if ep.exists() else []
        for e in events:
            e.pop("ts", None)
            e.pop("ms", None)
        return (p.returncode, json.loads(p.stdout) if p.stdout.strip() else None,
                mask(json.loads(sp.read_text(encoding="utf-8"))), events, sorted(calls))

    try:
        differ, spoke, wrote, n = [], 0, 0, 0
        for entry in _ODD_ENTRIES:
            for command, extra in _ODD_EVENTS:
                n += 2
                want = run([sys.executable, "-m", "mcm_engine.cli", command], n, entry, extra)
                got = run([str(binary), command], n + 1, entry, extra)
                spoke += want[1] is not None
                wrote += bool(want[4])
                if want != got:
                    differ.append((entry, command, extra, want, got))
    finally:
        server.shutdown()
    assert not differ, f"{len(differ)} of {n // 2} differ: {differ[:2]}"
    assert spoke > 100 and wrote > 150, (spoke, wrote)


_TERM_EXTRAS = [
    "", " ", "Exit code 1\n", "Exit code 2\nbash: foo: command not found", "Exit code 1\nsrc/a.py:12: note\nsrc/a.py:13:4: error: bad",
    "Traceback (most recent call last):\n  File \"/x/y.py\", line 3, in <module>\nValueError: bad thing\nKeyError: 'widget_id'",
    "Error executing tool search: boom in parse_widget", "x\n  This tool's input schema was not in your prompt and so on",
    "1 validation error for SearchArgs\nquery\n  Field required [type=missing, input_value={}]", "MANDATORY STOP: nope", "xESCALATED BLOCK: no",
    "The user doesn't want to proceed with this", "  <tool_use_error>File not read</tool_use_error>", "ERR! code E404", "npm ERR! missing script",
    "fatal: not a git repository (or any of the parent directories): .git", "make: *** [test] Error 2", "FAILED tests/test_a.py::test_b - AssertionError",
    "FAILEDX not this", "error : spaced", "an error] here", "panic! at the disco", "éerror: no boundary", "error\u00a0: nbsp", "errör: no",
    "zsh:1: command not found: foo_bar", "cat: /tmp/x/y.txt: No such file or directory", "./run.sh: line 3: 12345 Killed",
    "see https://example.com/a_b/c?d=e and éhttp://no.example/x and http://ok.example/y", "path ~/proj/file_name.py and x.~/y and a/b/c.py:12",
    "0xDEADBEEF and x0x12 and 0x12z and 12 and a12 and 12a and 1_2 and ١٢٣ and 3.14", "/a/b/c:/d/e'/f/g \"/h\" //x/ /", "A  B\t\tC\n\nD\u00a0E\u2003F",
    "toolu_01ABCdef2345GHIjkl6789 and deadbeef12345678 and DEADBEEF12 and abcdefgh and session_0123abcd4567",
    "'quoted_name' and \"other.name\" and `tick-name` and 'ab' and 'x' and 'search' and 'ünïcode_word'",
    "camelCaseWord and snake_case_word and word2vec and plainword and the and with",
    "again", "we did it again with foo_bar.py and baz.tsx", "as usual, fix #168 and &#169; and x#170 and #1 and #171abc and #172.",
    "remember src/app/main_thing.py and lib/other-file.yaml and noext and a.b.c.py and .py and x.pyc and y.ts.", "éagain", "again\u00e9", "last\u00a0time",
    "<task-notification>again</task-notification>", "  <system-reminder>remember</system-reminder>", "<b>remember</b> the <code>widget_factory</code> thing",
    "why did we choose PostgresAdapter over SqliteAdapter", "continue", "resume the plan", "still failing: test_gauntlet", "the same error keeps happening in CI",
    "you said to use uv for everything", "undo that; revert a/b/config.toml", "like last time, run pytest -n 6", "known issue with rtk grep",
    "distill the results", "beforehand we planned", "recalled", "AGAIN LAST TIME", "We Decided on json", "ﬁle again", "x" * 5000 + " again",
    "\n\n".join(f"[RULE #{i}] hit {i} " + "body " * 60 for i in range(9)), "é" * 3000, "日本語" * 900 + "\n\nsecond",
    "short hit\n\n" + "ü" * 2500 + "\n\nthird", "[RULE #1] a\n\n" * 400, "x" * 1900 + "\n\n" + "é" * 300,
    "remember a./usr_local_thing/x", "Exit code 1\nfoo: error: a./usr_local_thing/x broke", "remember &#169; only", "recall x&#4321 here",
    "remember " + "word_" * 40, "again 日本語のテキスト and русский_текст and ελληνικά", "again 'ünïcode' file.py", "again é.py and ñ/x.py and x/é.py",
]


def _term_bank():
    import ast
    import json
    bank = set(_TERM_EXTRAS)
    for name in ("test_hook_post_tool_use_failure.py", "test_hook_terms_204_205.py", "test_hook_user_prompt_submit.py"):
        tree = ast.parse((REPO / "tests" / name).read_text(encoding="utf-8"))
        bank |= {n.value for n in ast.walk(tree) if isinstance(n, ast.Constant)
                 and isinstance(n.value, str) and 3 < len(n.value) < 6000}

    def walk(v):
        if isinstance(v, dict):
            for k, x in v.items():
                if k in ("prompt", "error", "tool_response", "stderr", "message", "output") and isinstance(x, str):
                    bank.add(x)
                walk(x)
        elif isinstance(v, list):
            for x in v:
                walk(x)

    for path in sorted(CASES.glob("*.json")):
        walk(json.loads(path.read_text(encoding="utf-8")))
    return sorted(bank)


def test_go_and_python_pick_the_same_search_term(binary, tmp_path, monkeypatch):
    from mcm_engine.hooks import post_tool_use_failure as ptf
    from mcm_engine.hooks import terms, user_prompt_submit as ups
    monkeypatch.delenv("MCM_INJECT_MAX_BYTES", raising=False)
    bank = _term_bank()
    assert len(bank) > 300, len(bank)
    items, want = [], []
    for text in bank:
        for tool in ("Bash", "Read", ""):
            term, why = terms.failure_term(text, tool)
            items.append({"kind": "failure", "text": text, "tool": tool})
            want.append({"term": term, "why": why, "signature": ptf.signature(text, tool)})
        term, why = terms.prompt_term(text)
        items.append({"kind": "prompt", "text": text})
        want.append({"term": term, "why": why, "historical": bool(ups._HISTORY_RE.search(text))})
        items.append({"kind": "context", "text": text, "query": text[:80]})
        want.append({"context": ups._bounded_context(text, text[:80])})
    got = _ask(binary, "x-term", items, tmp_path)
    differ = [(i, w, g) for i, w, g in zip(items, want, got) if w != g]
    assert len(got) == len(want)
    assert not differ, f"{len(differ)} of {len(items)} differ: {differ[:3]}"
    terms_found = {w["term"] for w in want if w.get("term")}
    whys = {w["why"] for w in want if "why" in w}
    assert len(terms_found) > 100 and whys >= {"", "harness", "gate", "validation", "no_error", "no_term", "machine"}
    assert sum(w.get("historical", False) for w in want) > 40
    assert sum("truncated" in w.get("context", "") for w in want) > 3


def test_the_go_hook_names_every_server_tool_the_python_hook_names():
    import re

    from mcm_engine.hooks import terms

    src = (Path(__file__).resolve().parents[1] / "hook" / "terms.go").read_text(encoding="utf-8")
    block = re.search(r"toolNames = set\(strings\.Fields\(`([^`]*)`", src).group(1)
    assert set(terms._SERVER_TOOLS.split()) - set(block.split()) == set()
