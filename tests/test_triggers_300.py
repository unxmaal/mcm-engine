"""#300 part 3: a rule in the store can carry hook rows; list_triggers hands them all over."""
from __future__ import annotations

import json
import os
import re
import time

import pytest

from mcm_engine import triggers
from mcm_engine.replay_queries import open_context
from mcm_engine.tools.corpus import register_corpus_tools
from mcm_engine.tools.rules import register_rules_tools
from mcm_engine.tracker import NudgeConfig, SessionTracker

from .test_entries_only_193 import BACKENDS, _new_store

ROW = {"tool": "Bash", "action": "deny", "reason": "no frobnicate", "when": {"program": ["frobnicate"]}}


def block(obj, fence="```") -> str:
    text = obj if isinstance(obj, str) else json.dumps(obj, ensure_ascii=False)
    return f"{fence}mcm-trigger\n{text}\n{fence}\n"


def test_one_block_is_one_row_named_after_the_rule():
    got = triggers.extract("Why.\n\n" + block(ROW) + "\nMore prose.\n", 7)
    assert got == {"rows": [{**ROW, "id": "kb-7", "kb": "RULE #7"}], "programs": {}, "define": {}}


def test_several_blocks_are_numbered_and_the_rule_number_cannot_be_forged():
    second = {**ROW, "action": "ask", "kb": "RULE #1", "when": {"program": ["widget"]}}
    named = {**ROW, "id": "no-gizmo", "when": {"program": ["gizmo"]}}
    got = triggers.extract(block(ROW) + "text\n" + block(second) + block(named), 12)
    assert [r["id"] for r in got["rows"]] == ["kb-12-1", "kb-12-2", "no-gizmo"]
    assert {r["kb"] for r in got["rows"]} == {"RULE #12"}
    assert got["rows"][1]["action"] == "ask"


def test_a_block_may_span_lines_and_use_tildes():
    pretty = json.dumps(ROW, indent=2)
    got = triggers.extract(block(pretty, "~~~") + block(pretty, "````"), 3)
    assert len(got["rows"]) == 2


@pytest.mark.parametrize("bad", [
    "{not json", "[1, 2]", '"text"', "", json.dumps({"tool": "Bash", "action": "deny"}),
    json.dumps({"tool": "Bash", "when": {"program": ["x"]}}),
    json.dumps({**ROW, "when": "always"}), json.dumps({**ROW, "action": 5}),
])
def test_a_block_that_is_not_a_row_is_skipped_and_the_rest_are_kept(bad):
    got = triggers.extract(block(bad) + block(ROW), 4)
    assert got["rows"] == [{**ROW, "id": "kb-4", "kb": "RULE #4"}]


def test_a_block_shown_inside_another_fence_is_not_a_row():
    shown = "````markdown\n" + block(ROW) + "````\n"
    assert triggers.extract(shown, 5)["rows"] == []
    assert triggers.extract("```text\n" + block(ROW, "~~~") + "```\n", 5)["rows"] == []
    assert len(triggers.extract(shown + block(ROW), 5)["rows"]) == 1
    assert triggers.extract("```mcm-trigger\n" + json.dumps(ROW), 5)["rows"] == [], "no closing fence"
    assert triggers.extract("```mcm-triggers\n" + json.dumps(ROW) + "\n```\n", 5)["rows"] == []


def test_crlf_text_reads_the_same():
    text = ("Why.\n" + block(json.dumps(ROW, indent=2)) + "end\n").replace("\n", "\r\n")
    assert triggers.extract(text, 6)["rows"] == [{**ROW, "id": "kb-6", "kb": "RULE #6"}]


@pytest.mark.parametrize("ch", list("  \x85\x0b\x0c\x1c\x1d\x1e"))
def test_a_line_separator_inside_a_string_does_not_cut_the_block(ch):
    row = {**ROW, "reason": f"first{ch}second"}
    assert triggers.extract(block(row), 8)["rows"] == [{**row, "id": "kb-8", "kb": "RULE #8"}]


def test_a_block_of_programs_and_named_conditions_is_not_a_row():
    extra = {"programs": {"frob": {"value_flags": ["-C"]}}, "define": {"frob-push": {"program": ["frob"]}}}
    got = triggers.extract(block(extra) + block({"define": {"other": {"program": ["o"]}}}) + block(ROW), 9)
    assert got["programs"] == extra["programs"]
    assert set(got["define"]) == {"frob-push", "other"}
    assert [r["id"] for r in got["rows"]] == ["kb-9"]
    assert triggers.extract(block({"programs": ["x"]}), 9) == {"rows": [], "programs": {}, "define": {}}


def test_no_text_gives_nothing():
    for text in (None, "", "plain prose with ``` in it"):
        assert triggers.extract(text, 1) == {"rows": [], "programs": {}, "define": {}}


def test_the_document_holds_every_rules_rows_and_later_rules_win_a_key():
    doc = triggers.document([
        (2, block(ROW) + block({"define": {"d": {"program": ["old"]}}})),
        (5, block({"define": {"d": {"program": ["new"]}}, "programs": {"p": {}}})),
        (9, "no rows here"),
    ])
    assert doc == {"version": 1, "rows": [{**ROW, "id": "kb-2", "kb": "RULE #2"}],
                   "programs": {"p": {}}, "define": {"d": {"program": ["new"]}}}


class _FakeMCP:
    def __init__(self):
        self.tools = {}

    def tool(self):
        def deco(fn):
            self.tools[fn.__name__] = fn
            return fn
        return deco


@pytest.fixture(params=BACKENDS)
def env(request, tmp_path):
    ctx = open_context(_new_store(request.param, tmp_path))
    mcp, tracker = _FakeMCP(), SessionTracker(NudgeConfig())
    register_rules_tools(mcp, ctx, tracker, "proj")
    register_corpus_tools(mcp, ctx, tracker)
    return mcp.tools, ctx.storage


def _add(tools, title, content) -> int:
    out = tools["add_rule"](title=title, keywords="k", content=content)
    assert out.startswith(("Rule added", "Rule revised")), out
    m = re.search(r"\(#(\d+) supersedes", out)
    return int(m.group(1)) if m else None


def _listed(tools, **kw) -> dict:
    return json.loads(tools["list_triggers"](**kw))


def _ids(storage) -> dict[str, int]:
    return {r.title: r.id for r in storage.list_rules() if r.status == "active"}


def test_list_triggers_returns_the_rows_of_stored_rules(env):
    tools, storage = env
    assert _listed(tools) == {"version": 1, "rows": [], "programs": {}, "define": {}}
    _add(tools, "No frobnicate", "Frobnicate eats the disk.\n\n" + block(ROW))
    _add(tools, "Plain", "A rule with no row.")
    _add(tools, "Widgets", block({**ROW, "when": {"program": ["widget"]}})
         + block({"programs": {"widget": {"value_flags": ["-C"]}}}))
    ids = _ids(storage)
    doc = _listed(tools, project="proj")
    assert doc["version"] == 1
    assert [(r["id"], r["kb"]) for r in doc["rows"]] == [
        (f"kb-{ids['No frobnicate']}", f"RULE #{ids['No frobnicate']}"),
        (f"kb-{ids['Widgets']}", f"RULE #{ids['Widgets']}")]
    assert doc["rows"][0]["when"] == ROW["when"] and doc["programs"] == {"widget": {"value_flags": ["-C"]}}


def test_a_rule_that_is_recalled_superseded_or_archived_gives_no_row(env):
    tools, storage = env
    for name in ("recalled", "superseded", "archived", "kept"):
        _add(tools, name, block({**ROW, "id": name}))
    _add(tools, "successor", "It replaces the superseded one and carries no row.")
    ids = _ids(storage)
    assert {r["id"] for r in _listed(tools)["rows"]} == {"recalled", "superseded", "archived", "kept"}
    assert "Recalled rule" in tools["recall_entry"]("rule", ids["recalled"], reason="wrong")
    assert "Superseded" in tools["supersede_rule"](ids["superseded"], ids["successor"])
    storage.soft_delete_rule(ids["archived"])
    assert [r["id"] for r in _listed(tools)["rows"]] == ["kept"]


def test_a_rule_added_again_gives_only_its_newest_row(env):
    tools, storage = env
    _add(tools, "No frobnicate", block(ROW))
    first = _ids(storage)["No frobnicate"]
    new_id = _add(tools, "No frobnicate", block({**ROW, "reason": "second thoughts"}))
    assert new_id and new_id != first
    assert _listed(tools)["rows"] == [{**ROW, "reason": "second thoughts", "id": f"kb-{new_id}", "kb": f"RULE #{new_id}"}]
    _add(tools, "No frobnicate", "The row was a mistake; prose only now.")
    assert _listed(tools)["rows"] == []


def test_the_answer_is_json_alone_and_the_tool_is_a_read(env):
    tools, _storage = env
    for i in range(4):
        _add(tools, f"rule {i}", block({**ROW, "id": f"r{i}"}))
        json.loads(tools["list_triggers"]())
    assert "list_triggers" in SessionTracker.READ_ONLY_TOOLS
    assert "list_triggers" not in SessionTracker.RESOLVES["rules_check"]


from .test_hook_prepared_297 import _project, _run, binary, needs_go, store  # noqa: E402,F401

CACHE = ".claude/mcm-rules.cache.json"
DEAD = {"MCM_MCP_URL": "http://127.0.0.1:1/mcp"}


def _decision(binary, root, command: str, args=("prepared", "hook")) -> dict:
    p = _run(binary, list(args), {"session_id": "s", "cwd": str(root), "tool_name": "Bash",
                                  "tool_input": {"command": command}}, DEAD)
    assert p.returncode == 0
    return json.loads(p.stdout)["hookSpecificOutput"] if p.stdout.strip() else {}


def _grow_old(root) -> None:
    then = time.time() - 3600
    for name in (CACHE, CACHE + ".tried"):
        os.utime(root / name, (then, then))


def _fetches(root) -> list[dict]:
    from mcm_engine.jsonl import lines
    text = (root / ".claude" / "mcp-enforcement-events.jsonl").read_text(encoding="utf-8")
    return [r for r in map(json.loads, lines(text)) if r.get("action") == "triggers"]


@needs_go
def test_a_rule_stored_today_denies_the_call_after_the_next_fetch_and_stops_when_recalled(binary, store, tmp_path):
    from mcm_engine.hooks.mcp_http import call_tools

    call_tools(store, [("add_rule", {
        "title": "Never frobnicate", "keywords": "frobnicate, disk",
        "content": "Frobnicate ate the disk twice.\r\n\r\n" + block(
            {**ROW, "reason": "frobnicate eats the disk twice", "instead": "use widget"}).replace("\n", "\r\n")})],
               timeout=30)
    (row,) = json.loads(call_tools(store, [("list_triggers", {})], timeout=30)[0])["rows"]
    rule_id = int(row["kb"].removeprefix("RULE #"))
    live = {"MCM_MCP_URL": store}

    root = _project(tmp_path, "prepared")
    assert _decision(binary, root, "frobnicate --now") == {}
    event = {"hook_event_name": "UserPromptSubmit", "session_id": "s", "cwd": str(root), "prompt": "ok"}
    assert _run(binary, ["prepare"], event, live).stdout == b""
    assert [r["id"] for r in json.loads((root / CACHE).read_text(encoding="utf-8"))["rules"]] == [f"kb-{rule_id}"]
    said = _decision(binary, root, "sudo frobnicate --now")
    assert said["permissionDecision"] == "deny"
    assert f"RULE #{rule_id}" in said["permissionDecisionReason"] and "use widget" in said["permissionDecisionReason"]
    assert _decision(binary, root, "git add -A")["permissionDecision"] == "deny"
    assert _decision(binary, root, "echo frobnicate") == {}
    assert _decision(binary, root, "frobnicate x", args=("hook",))["permissionDecision"] == "deny", "plain mode reads the cache too"
    off = _run(binary, ["prepared", "hook"], {"session_id": "s", "cwd": str(root), "tool_name": "Bash",
                                              "tool_input": {"command": "frobnicate x"}}, {**DEAD, "MCM_KB_RULES": "0"})
    assert off.stdout == b""

    plain = _project(tmp_path, "plain")
    started = _run(binary, ["session-start"], {"session_id": "s", "cwd": str(plain), "source": "startup"}, live)
    assert json.loads(started.stdout)["hookSpecificOutput"]["hookEventName"] == "SessionStart"
    assert _decision(binary, plain, "frobnicate x", args=("hook",))["permissionDecision"] == "deny"

    assert "Recalled rule" in call_tools(store, [("recall_entry", {"entity_type": "rule", "entry_id": rule_id,
                                                                  "reason": "wrong"})], timeout=30)[0]
    _run(binary, ["prepare"], event, live)
    assert _decision(binary, root, "frobnicate x")["permissionDecision"] == "deny", "the cache is not asked for again inside its age"
    _grow_old(root)
    _run(binary, ["prepare"], event, live)
    assert _decision(binary, root, "frobnicate x") == {}
    assert [(r["status"], r["count"]) for r in _fetches(root)] == [("ok", 1), ("ok", 0)]
    assert json.loads((root / CACHE).read_text(encoding="utf-8"))["rules"] == []


@needs_go
def test_a_store_that_cannot_answer_leaves_the_cache_and_the_hook_alone(binary, tmp_path):
    root = _project(tmp_path, "down")
    (root / ".claude").mkdir()
    kept = json.dumps({"version": 1, "at": time.time(), "rules": [{**ROW, "id": "kb-3", "kb": "RULE #3"}]})
    (root / CACHE).write_text(kept, encoding="utf-8")
    os.utime(root / CACHE, (1, 1))
    p = _run(binary, ["prepare"], {"hook_event_name": "UserPromptSubmit", "session_id": "s", "cwd": str(root),
                                   "prompt": "ok"}, DEAD)
    assert (p.returncode, p.stdout) == (0, b"")
    assert (root / CACHE).read_text(encoding="utf-8") == kept
    assert [r["status"] for r in _fetches(root)] == ["error"]
    assert _decision(binary, root, "frobnicate x")["permissionDecision"] == "deny"
