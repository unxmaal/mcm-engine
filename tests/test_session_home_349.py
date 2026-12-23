"""#349: one session keeps one set of hook files, wherever its shell goes."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from mcm_engine.eval.hook_contract import _FakeKB, stored_rules_document

REPO = Path(__file__).resolve().parents[1]
GO, GIT = shutil.which("go"), shutil.which("git")
pytestmark = pytest.mark.skipif(GO is None or GIT is None, reason="needs the Go toolchain and git")
SID = "sess-349"
DOCKER_RULE = ("[RULE #7] Every Dockerfile sets USER 65532 before CMD (containers)\n"
               "  A Dockerfile that ends as root fails the image scan. Fix: add USER 65532 before CMD.\n"
               "  Match: Dockerfile docker image")
NOTE = "A fix was not stored"


def use(tid, name="Bash", **inp):
    return {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": tid, "name": name, "input": inp}]}}


def res(tid, text="ok", is_error=False):
    return {"type": "user", "message": {"content": [
        {"type": "tool_result", "tool_use_id": tid, "content": text, "is_error": is_error}]}}


def write(path, records):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8", newline="\n")
    return path


ASK = [{"type": "user", "message": {"content": "Write a Dockerfile for the uploader"}}]
FAILED = [use("r1", command="uv run pytest tests/test_plan.py -q"),
          res("r1", "Exit code 1\nFAILED tests/test_plan.py::test_tier - KeyError: 'tier'", True)]
FIXED = [use("e1", "Edit", file_path="/p/src/plan.py"), res("e1"),
         use("g1", command="uv run pytest tests/test_plan.py -q"), res("g1", "1 passed")]
LATER = [r for i in range(8) for r in (use(f"x{i}", "Read", file_path="/p/x.py"), res(f"x{i}"))]


@pytest.fixture(scope="module")
def binary(tmp_path_factory):
    out = tmp_path_factory.mktemp("gohook349") / ("mcm-hook.exe" if os.name == "nt" else "mcm-hook")
    p = subprocess.run([GO, "build", "-o", str(out), "."], cwd=str(REPO / "hook"), capture_output=True, text=True,
                       env={**os.environ, "CGO_ENABLED": "0"})
    assert p.returncode == 0, p.stderr
    return out


def repo(root: Path, dirty: bool) -> Path:
    root.mkdir(parents=True)

    def git(*args):
        subprocess.run([GIT, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false",
                        "-C", str(root), *args], check=True, capture_output=True)

    git("init", "-q")
    (root / "mine.txt").write_text("one\n", encoding="utf-8", newline="\n")
    git("add", "mine.txt")
    git("commit", "-q", "-m", "one")
    if dirty:
        (root / "mine.txt").write_text("two\n", encoding="utf-8", newline="\n")
    return root.resolve()


@pytest.fixture
def dirs(tmp_path):
    return repo(tmp_path / "a home" / "proj", dirty=False), repo(tmp_path / "visited", dirty=True)


def listing(root: Path) -> list[str]:
    return sorted(p.relative_to(root).as_posix() for p in root.rglob("*"))


STORED = Path(__file__).resolve().parents[1] / "examples" / "hook-rules" / "stored-house-rules.json"


class Session:
    def __init__(self, binary, tmp_path, home, kb_url="", project_dir=True):
        self.binary, self.home = binary, home
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(("MCM_", "CLAUDE"))}
        user = tmp_path / "user"
        user.mkdir(exist_ok=True)
        self.env.update({"HOME": str(user), "USERPROFILE": str(user), "MCM_MCP_URL": kb_url})
        if project_dir:
            self.env["CLAUDE_PROJECT_DIR"] = home.as_posix()
        self.transcript = tmp_path / "transcripts" / f"{SID}.jsonl"

    def run(self, cwd: Path, *args, **event):
        event = {"session_id": SID, "cwd": cwd.as_posix(), "transcript_path": self.transcript.as_posix(), **event}
        p = subprocess.run([str(self.binary), *args], input=json.dumps(event).encode("utf-8"), capture_output=True,
                           env=self.env, cwd=str(cwd), timeout=30)
        assert p.returncode == 0, p.stderr
        return p.stdout.decode("utf-8")

    def call(self, cwd: Path, tool="Bash", **inp):
        out = self.run(cwd, "prepared", "hook", hook_event_name="PreToolUse", tool_name=tool,
                       tool_input=inp or {"command": "ls"})
        return json.loads(out)["hookSpecificOutput"] if out.strip() else {}

    def events(self, root: Path) -> list[dict]:
        path = root / ".claude" / "mcp-enforcement-events.jsonl"
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf-8").split("\n") if line.strip()]

    def state(self, root: Path) -> dict:
        return json.loads((root / ".claude" / "mcp-enforcement-state.json").read_text(encoding="utf-8"))


def text_of(hso: dict) -> str:
    return hso.get("additionalContext", "") + hso.get("permissionDecisionReason", "")


def test_a_session_that_moves_between_two_repos_keeps_one_picture_one_state_and_says_the_fix_note_once(
        binary, dirs, tmp_path):
    home, visited = dirs
    kb = _FakeKB([{"tool": "search", "text": DOCKER_RULE}])
    try:
        s = Session(binary, tmp_path, home, kb.url)
        before = listing(visited)
        write(s.transcript, ASK)
        s.run(home, "prepared", "prepare", hook_event_name="UserPromptSubmit", prompt=ASK[0]["message"]["content"])
        write(s.transcript, ASK + FAILED)
        s.call(visited, "Bash", command="uv run pytest tests/test_plan.py -q")
        s.run(visited, "prepared", "prepare", hook_event_name="PostToolUse")
        write(s.transcript, ASK + FAILED + FIXED)
        s.run(visited, "prepared", "prepare", hook_event_name="PostToolUse")
        write(s.transcript, ASK + FAILED + FIXED + LATER)
        s.run(home, "prepared", "prepare", hook_event_name="PostToolUse")
        said = [text_of(s.call(cwd)) for cwd in (visited, home, visited, home, visited, home)]
        stop = s.run(visited, "prepared", "stop", hook_event_name="Stop") + s.run(home, "prepared", "stop", hook_event_name="Stop")
        docker = [text_of(s.call(cwd, "Write", file_path=(cwd / "Dockerfile").as_posix(), content="FROM x\n"))
                  for cwd in (visited, home)]
    finally:
        kb.close()

    assert sum(NOTE in t for t in said) == 1 and NOTE in said[0], said
    assert NOTE not in stop, "the note shown once before a tool call came again when the turn ended"
    assert "USER 65532" in docker[0], "candidates prepared at home are not found by a call in the visited repo"
    assert "USER 65532" not in docker[1], "an entry shown in the visited repo was shown again at home"
    pictures = sorted(p.name for p in (home / ".claude" / "mcm-picture").iterdir())
    assert pictures == [f"{SID}.cand.json", f"{SID}.json"]
    state = s.state(home)
    assert list(state) == [SID] and state[SID]["builtin_calls"] == 9
    assert [e.get("at") for e in s.events(home) if e["action"] == "fix_draft"] == ["pretool"]
    assert listing(visited) == before, "the hook wrote in a repo the session only visited"
    assert not (visited / ".claude").exists()


def test_without_the_project_dir_each_directory_keeps_its_own_files_as_before(binary, dirs, tmp_path):
    home, visited = dirs
    s = Session(binary, tmp_path, home, project_dir=False)
    for cwd in (home, visited, visited):
        s.call(cwd)
    assert s.state(home)[SID]["builtin_calls"] == 1 and s.state(visited)[SID]["builtin_calls"] == 2


def test_a_visited_repos_own_rules_apply_to_calls_made_there_and_nothing_is_written_there(binary, dirs, tmp_path):
    home, visited = dirs
    (visited / ".claude").mkdir()
    (visited / ".claude" / "mcm-rules.json").write_text(json.dumps({"rules": [
        {"id": "podman", "tool": "Bash", "action": "deny", "reason": "not here", "when": {"program": ["podman"]}}]}),
        encoding="utf-8", newline="\n")
    s = Session(binary, tmp_path, home)
    before = listing(visited)
    assert s.call(visited, "Bash", command="podman ps").get("permissionDecision") == "deny"
    assert s.call(home, "Bash", command="podman ps").get("permissionDecision") != "deny"
    assert listing(visited) == before
    assert [e["pattern"] for e in s.events(home) if e["action"] == "deny"] == ["podman"]


def test_git_checks_read_the_repo_the_call_is_in(binary, dirs, tmp_path):
    home, visited = dirs
    s = Session(binary, tmp_path, home)
    rows = tmp_path / "stored-rows.json"
    rows.write_text(json.dumps(stored_rules_document(STORED)), encoding="utf-8", newline="\n")
    s.env["MCM_RULES_FILE"] = str(rows)
    before = listing(visited)
    for cwd in (home, visited):
        assert s.call(cwd, "Bash", command="git add -A").get("permissionDecision") == "deny"
    assert s.call(visited, "Bash", command="git checkout -- mine.txt").get("permissionDecision") == "deny", \
        "the visited repo has a change the agent did not make"
    assert s.call(home, "Bash", command="git checkout -- mine.txt").get("permissionDecision") != "deny", \
        "home's mine.txt is clean"
    assert listing(visited) == before
    assert [e["pattern"] for e in s.events(home) if e["action"] == "deny"] == [
        "git-add-all", "git-add-all", "discard-unowned-changes"]


def test_a_subagent_working_elsewhere_uses_the_parent_sessions_home(binary, dirs, tmp_path):
    home, visited = dirs
    s = Session(binary, tmp_path, home)
    write(s.transcript, ASK + FAILED)
    s.run(home, "picture")
    before = listing(visited)
    agent = dict(agent_id="a1", agent_type="general-purpose")
    brief = s.run(visited, "prepared", "subagent-start", hook_event_name="SubagentStart", **agent)
    assert "KeyError: 'tier'" in json.loads(brief)["hookSpecificOutput"]["additionalContext"]
    for _ in range(2):
        s.run(visited, "prepared", "hook", hook_event_name="PreToolUse", tool_name="Bash",
              tool_input={"command": "ls"}, **agent)
    s.call(home)
    state = s.state(home)
    assert state[f"{SID}:a1"]["builtin_calls"] == 2 and state[SID]["builtin_calls"] == 1
    assert listing(visited) == before


def test_files_an_older_hook_left_in_a_visited_repo_are_neither_read_nor_changed(binary, dirs, tmp_path):
    home, visited = dirs
    old = Session(binary, tmp_path, home, project_dir=False)
    write(old.transcript, ASK + FAILED + FIXED + LATER)
    old.run(visited, "prepared", "prepare", hook_event_name="PostToolUse")
    assert NOTE in text_of(old.call(visited)), "the seed must be a session the old layout already spoke to"
    left = {p: p.read_bytes() for p in (visited / ".claude").rglob("*") if p.is_file()}
    assert len(left) >= 3
    s = Session(binary, tmp_path, home)
    s.run(visited, "prepared", "prepare", hook_event_name="PostToolUse")
    for cwd in (visited, home, visited):
        s.call(cwd)
    s.run(visited, "prepared", "stop", hook_event_name="Stop")
    assert {p: p.read_bytes() for p in (visited / ".claude").rglob("*") if p.is_file()} == left
    assert s.state(home)[SID]["builtin_calls"] == 3
    assert (home / ".claude" / "mcm-picture" / f"{SID}.json").exists()


def scratch_project(tmp_path):
    root = tmp_path / "live project"
    (root / ".git").mkdir(parents=True)
    return root


def test_the_go_suite_does_not_write_into_a_project_dir_it_inherits(tmp_path):
    live = scratch_project(tmp_path)
    p = subprocess.run([GO, "test", "-timeout", "240s", "-count=1", "-run", "TestAPreparedPreToolUseHandsOver|TestStopHandsOver|TestWithoutAUsable",
                        "."], cwd=str(REPO / "hook"), capture_output=True, text=True,
                       env={**os.environ, "CGO_ENABLED": "0", "CLAUDE_PROJECT_DIR": live.as_posix()})
    assert p.returncode == 0, p.stdout[-2000:]
    assert listing(live) == [".git"]


def test_the_python_suite_does_not_write_into_a_project_dir_it_inherits(tmp_path):
    live = scratch_project(tmp_path)
    p = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "tests/test_subagents_302.py", "-k",
         "test_the_fact_only_the_parent_has_reaches_a_new_subagent_and_no_other_session"],
        cwd=str(REPO), capture_output=True, text=True, env={**os.environ, "CLAUDE_PROJECT_DIR": live.as_posix()})
    assert p.returncode == 0 and "1 passed" in p.stdout, p.stdout[-2000:]
    assert listing(live) == [".git"]
