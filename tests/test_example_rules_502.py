"""#502: the product ships no house rules; six are an example file a user can import into a store."""
from __future__ import annotations

import importlib.util
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

from mcm_engine import triggers

from .test_hook_prepared_297 import _project, _run, binary, needs_go, store  # noqa: F401

REPO = Path(__file__).resolve().parents[1]
EXAMPLES = REPO / "examples" / "hook-rules" / "stored-house-rules.json"
IMPORTER = REPO / "scripts" / "import_rules.py"
IDS = ["pgrep-wait-loop", "git-add-all", "piped-test-then-commit", "launchctl-unmanaged-stop",
       "pytest-n-auto", "discard-unowned-changes"]
CACHE = ".claude/mcm-rules.cache.json"


def _importer():
    spec = importlib.util.spec_from_file_location("import_rules_script", IMPORTER)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _rules() -> list[dict]:
    return json.loads(EXAMPLES.read_text(encoding="utf-8"))


def test_the_file_holds_six_house_rules_each_with_one_deny_row_a_reason_and_a_replacement():
    rules = _rules()
    assert len(rules) == 6
    rows = []
    for r in rules:
        assert set(r) >= {"title", "keywords", "category", "content"}
        assert r["title"].startswith("House rule: ")
        got = triggers.extract(r["content"], 1)["rows"]
        assert len(got) == 1, r["title"]
        assert got[0]["action"] == "deny" and got[0]["tool"] == "Bash"
        assert got[0]["reason"] and got[0]["instead"]
        rows.append(got[0]["id"])
    assert sorted(rows) == sorted(IDS)


def test_the_file_names_no_private_project_host_label_or_entry_number():
    text = EXAMPLES.read_text(encoding="utf-8")
    assert not re.search(r"\b(RULE|NEGATIVE|KNOWLEDGE|ERROR) #\d", text)
    assert "owner rule" not in text.lower() and "gh-pr-merge" not in text
    assert not re.search(r"com\.unxmaal|localharness", text)
    assert "com.example." in text, "the launchctl row carries a placeholder label for the user to edit"


def test_the_import_command_reads_the_file_and_a_dry_run_sends_nothing():
    mod = _importer()
    assert [r["title"] for r in mod.load_rules_json(EXAMPLES)] == [r["title"] for r in _rules()]
    p = subprocess.run([sys.executable, str(IMPORTER), "--json", str(EXAMPLES), "--url", "http://127.0.0.1:1/mcp"],
                       capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert p.returncode == 0, p.stderr
    assert "6 rules" in p.stdout and "dry run" in p.stdout


def test_a_json_file_that_is_not_a_list_of_rules_is_refused(tmp_path):
    mod = _importer()
    for bad in ('{"a": 1}', '[1, 2]', '[{"title": "t"}]', "not json"):
        path = tmp_path / "bad.json"
        path.write_text(bad, encoding="utf-8")
        with pytest.raises(ValueError):
            mod.load_rules_json(path)


def _decision(binary, root, command: str, env) -> dict:
    p = _run(binary, ["prepared", "hook"], {"session_id": "s", "cwd": str(root), "tool_name": "Bash",
                                            "tool_input": {"command": command}}, env)
    assert p.returncode == 0
    return json.loads(p.stdout)["hookSpecificOutput"] if p.stdout.strip() else {}


def _dirty_repo(root: Path) -> None:
    (root / ".git").rmdir()
    for args in (["init", "-q"], ["add", "a.txt"], ["commit", "-q", "-m", "one"]):
        if args[0] == "add":
            (root / "a.txt").write_text("one\n", encoding="utf-8")
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-C", str(root), *args],
                       check=True, capture_output=True, timeout=30)
    (root / "a.txt").write_text("two\n", encoding="utf-8")


COMMANDS = {
    "pgrep-wait-loop": "while pgrep -f myproc; do sleep 1; done",
    "git-add-all": "git add -A",
    "piped-test-then-commit": "pytest -q | tail -3 && git commit -m x",
    "launchctl-unmanaged-stop": "launchctl bootout gui/501/com.example.myservice",
    "pytest-n-auto": "uv run pytest -n auto",
    "discard-unowned-changes": "git checkout -- a.txt",
}


@needs_go
def test_before_the_import_all_are_allowed_and_after_it_each_is_denied_with_its_reason_and_replacement(binary, store, tmp_path):
    root = _project(tmp_path, "proj")
    _dirty_repo(root)
    live = {"MCM_MCP_URL": store}
    event = {"hook_event_name": "UserPromptSubmit", "session_id": "s", "cwd": str(root), "prompt": "ok"}

    def fetch():
        (root / CACHE).unlink(missing_ok=True)
        (root / (CACHE + ".tried")).unlink(missing_ok=True)
        assert _run(binary, ["prepare"], event, live).stdout == b""

    fetch()
    for cmd in [*COMMANDS.values(), "gh pr merge 12 --squash", "gh -R o/r pr merge 5"]:
        assert _decision(binary, root, cmd, live) == {}, f"allowed before any rule is stored: {cmd}"

    p = subprocess.run([sys.executable, str(IMPORTER), "--json", str(EXAMPLES), "--url", store, "--send"],
                       capture_output=True, text=True, encoding="utf-8", timeout=120)
    assert p.returncode == 0 and "created=6" in p.stdout, p.stdout + p.stderr

    fetch()
    by_id = {}
    for r in _rules():
        row = triggers.extract(r["content"], 1)["rows"][0]
        by_id[row["id"]] = row
    for row_id, cmd in COMMANDS.items():
        said = _decision(binary, root, cmd, live)
        assert said.get("permissionDecision") == "deny", cmd
        reason = said["permissionDecisionReason"]
        assert f"DENIED ({row_id}, RULE #" in reason, reason
        assert by_id[row_id]["reason"] in reason and by_id[row_id]["instead"] in reason
    for cmd in ("gh pr merge 12 --squash", "git add src/a.py", "pytest -n 6", "git checkout main"):
        assert _decision(binary, root, cmd, live) == {}, cmd
