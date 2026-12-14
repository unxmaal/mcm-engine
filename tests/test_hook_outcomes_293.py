"""#293: every hook message in a transcript gets a label for what the agent did next."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from mcm_engine.eval import hook_outcomes as ho

REPO = Path(__file__).resolve().parents[1]
STOP = "[mcm-engine] STOP. Project contract requires a knowledge-base search before further work.\nYou have made 8 calls."
LESSON = ("[mcm-engine] Lessons matching this action (verify relevance):\n"
          "- NEGATIVE #44: git-workflow: ran gh pr checks --watch\n- RULE #2074: hook parity")
SEARCH = "mcp__mcm-engine__search"


def use(tid, name="Bash", **inp):
    return {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": tid, "name": name, "input": inp}]}}


def res(tid, text="ok", is_error=False):
    return {"type": "user", "message": {"content": [
        {"type": "tool_result", "tool_use_id": tid, "content": text, "is_error": is_error}]}}


def ctx(tid, *texts, event="PreToolUse"):
    return {"type": "attachment", "attachment": {"type": "hook_additional_context", "content": list(texts),
                                                 "hookName": event, "toolUseID": tid, "hookEvent": event}}


def ask(tid, reason="[mcm-engine] CONSULTATION GAP recorded — 20 edits, no look-first read."):
    out = {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "ask",
                                  "permissionDecisionReason": reason}}
    return {"type": "attachment", "attachment": {"type": "hook_success", "hookEvent": "PreToolUse", "toolUseID": tid,
                                                 "stdout": json.dumps(out), "command": "mcm-engine hook"}}


def denied(tid, rule="git-add-all"):
    return res(tid, f"PreToolUse:Bash hook error: [mcm-engine] DENIED ({rule}, NEGATIVE #7): `git add -A` sweeps. "
                    "Instead: stage the named files.", True)


def rows(*records, **kw):
    return ho.label_records(list(records), **kw)


def one(*records, **kw):
    (row,) = rows(*records, **kw)
    return row


def test_a_gate_nag_followed_by_a_kb_read_is_complied_and_by_anything_else_is_ignored():
    head = [use("t1", command="ls"), ctx("t1", STOP), res("t1")]
    assert one(*head, use("t2", SEARCH, query="x"))["outcome"] == "complied"
    assert one(*head, use("t2", "mcm-engine__report_error", error_text="x"))["outcome"] == "complied"
    row = one(*head, use("t2", command="ls -l"))
    assert (row["kind"], row["outcome"], row["tool_use_id"], row["event"]) == ("gate", "ignored", "t1", "PreToolUse")
    assert one(*head, use("t2", "mcp__mcm-engine__add_rule", title="x"))["outcome"] == "ignored"
    assert one(*head)["outcome"] == "no_followup"


@pytest.mark.parametrize("text", [
    "[mcm-engine] reminder: still no look-first MCP read after 12 calls.",
    "[mcm-engine] consequential op on 'rm' with no look-first read on that topic.",
    "[mcm-engine] consultation gap: 12 edits, no look-first read."])
def test_the_other_gate_wordings_are_the_same_kind(text):
    assert one(use("t1"), ctx("t1", text), res("t1"), use("t2", SEARCH))["kind"] == "gate"


def test_the_next_action_is_the_one_after_the_hooked_calls_result_not_a_sibling_in_the_same_batch():
    recs = [use("t1", command="a"), use("t2", SEARCH, query="q"), ctx("t1", STOP), res("t1"), res("t2"),
            use("t3", command="b")]
    assert one(*recs)["outcome"] == "ignored"


def test_a_sibling_call_written_between_the_message_and_the_result_is_not_the_next_action():
    recs = [use("t1", command="a"), ctx("t1", STOP), use("t2", SEARCH, query="q"), res("t1"), res("t2"),
            use("t3", command="b")]
    assert one(*recs)["outcome"] == "ignored"


def test_text_that_quotes_a_deny_in_a_successful_result_is_not_a_deny():
    quoted = "log line: PreToolUse:Bash hook error: [mcm-engine] DENIED (git-add-all, NEGATIVE #7): sweeps."
    assert rows(use("t1", command="cat log"), res("t1", quoted), use("t2", command="x")) == []


def test_a_hook_cancelled_without_timing_out_is_not_counted_as_lost():
    cancelled = {"type": "attachment", "attachment": {"type": "hook_cancelled", "hookEvent": "PostToolUseFailure",
                 "toolUseID": "t1", "command": "mcm-engine post-tool-use-failure"}}
    assert rows(use("t1"), res("t1", "x", True), cancelled) == []


def test_a_lesson_is_call_failed_when_the_hooked_call_errors_and_fetched_when_its_entry_is_read():
    head = [use("t1", command="gh pr checks 1 --watch"), ctx("t1", LESSON)]
    row = one(*head, res("t1", "boom", True), use("t2", "mcp__mcm-engine__get_entry", type="negative", id=44))
    assert (row["kind"], row["outcome"], row["fetched"], row["ids"]) == ("lessons", "call_failed", True,
                                                                         ["negative:44", "rule:2074"])
    row = one(*head, res("t1"), use("t2", command="x"), res("t2"),
              use("t3", "mcp__mcm-engine__get_entry", type="rule", id="2074"))
    assert (row["outcome"], row["fetched"]) == ("fetched", True)
    row = one(*head, res("t1"), use("t2", "mcp__mcm-engine__get_entry", type="rule", id=44))
    assert (row["outcome"], row["fetched"]) == ("ran_ok", False)
    assert one(*head)["outcome"] == "no_followup"


def test_a_fetch_counts_only_inside_the_window():
    tail = [x for i in range(5) for x in (use(f"n{i}", command="x"), res(f"n{i}"))]
    recs = [use("t1"), ctx("t1", LESSON), res("t1"), *tail,
            use("g", "mcp__mcm-engine__get_entry", type="negative", id=44)]
    assert one(*recs)["outcome"] == "ran_ok"
    assert one(*recs, window=6)["outcome"] == "fetched"


def test_a_deny_is_changed_unless_the_next_action_is_denied_too():
    head = [use("t1", command="git add -A"), denied("t1")]
    row = one(*head, use("t2", command="git add a.py"), res("t2"))
    assert (row["kind"], row["outcome"], row["rule"], row["ids"]) == ("deny", "changed", "git-add-all", ["negative:7"])
    got = rows(*head, use("t2", command="git add ."), denied("t2"), use("t3", command="git add a.py"), res("t3"))
    assert [r["outcome"] for r in got] == ["denied_again", "changed"]
    assert one(*head)["outcome"] == "no_followup"


def test_a_deny_written_as_a_permission_decision_is_one_row_even_when_the_result_repeats_it():
    reason = "[mcm-engine] DENIED (pipe-into-commit, NEGATIVE #12, #31): tests piped into commit. Instead: run them first."
    hook = ask("t1", reason)
    hook["attachment"]["stdout"] = hook["attachment"]["stdout"].replace('"ask"', '"deny"')
    row = one(use("t1", command="pytest && git commit"), hook, res("t1", reason, True), use("t2", command="pytest"))
    assert (row["kind"], row["outcome"], row["rule"], row["ids"]) == (
        "deny", "changed", "pipe-into-commit", ["negative:12", "negative:31"])
    assert one(use("t1", command="x"), hook, use("t2", command="pytest"))["kind"] == "deny"


def test_an_ask_is_approved_or_rejected_by_how_the_asked_call_ended():
    assert one(use("t1", "Edit", file_path="a.py"), ask("t1"), res("t1", "updated"))["outcome"] == "approved"
    row = one(use("t1", "Edit", file_path="a.py"), ask("t1"), res("t1", "The user doesn't want to proceed", True))
    assert (row["kind"], row["outcome"]) == ("ask", "rejected")
    assert one(use("t1", "Edit", file_path="a.py"), ask("t1"))["outcome"] == "no_followup"


def test_a_fixation_check_is_unchanged_when_the_next_action_edits_the_same_file():
    text = "[mcm-engine] FIXATION CHECK — 8 consecutive edits to src/a.py with no test run."
    head = [use("t1", "Edit", file_path="/r/src/a.py"), ctx("t1", text), res("t1")]
    assert one(*head, use("t2", "Write", file_path="/r/src/a.py"))["outcome"] == "unchanged"
    assert one(*head, use("t2", "Edit", file_path="/r/src/b.py"))["outcome"] == "changed"
    row = one(*head, use("t2", command="pytest"))
    assert (row["kind"], row["outcome"]) == ("fixation", "changed")
    assert one(*head, use("t2", "Read", file_path="/r/src/a.py"))["outcome"] == "changed"


def test_recall_is_empty_fetched_or_not_fetched():
    hit = ("[mcm-engine] This request references prior work; auto-retrieved for 'parity' (verify relevance "
           "before relying on it):\n[RULE #2074] hook parity\n[KNOWLEDGE/FINDING #482] stop hook")
    none = "[mcm-engine] This request references prior work; auto-retrieved for 'x' (verify):\nNo results for 'x'."
    row = one(ctx("u1", hit, event="UserPromptSubmit"), use("t1", "mcp__mcm-engine__get_entry", type="knowledge", id=482))
    assert (row["kind"], row["outcome"], row["ids"]) == ("prompt_recall", "fetched", ["rule:2074", "knowledge:482"])
    assert one(ctx("u1", hit, event="UserPromptSubmit"), use("t1", command="x"))["outcome"] == "not_fetched"
    assert one(ctx("u1", none, event="UserPromptSubmit"), use("t1", command="x"))["outcome"] == "empty"
    assert one(ctx("u1", none, event="UserPromptSubmit"))["outcome"] == "empty"
    assert one(ctx("u1", hit, event="UserPromptSubmit"))["outcome"] == "no_followup"
    mixed = none + "\n[RULE #9] a hit for a second term"
    assert one(ctx("u1", mixed, event="UserPromptSubmit"), use("t1", command="x"))["outcome"] == "not_fetched"


def test_failure_recall_is_failed_again_when_the_same_tool_errors_next():
    text = ("[mcm-engine] This failure may match known errors/fixes; auto-retrieved for 'frobnicate' (verify before "
            "relying on it):\n[ERROR #1795] gofmt lists every file")
    head = [use("t1", command="frobnicate"), res("t1", "not found", True), ctx("t1", text, event="PostToolUseFailure")]
    row = one(*head, use("t2", command="frobnicate -v"), res("t2", "not found", True))
    assert (row["kind"], row["outcome"]) == ("failure_recall", "failed_again")
    assert one(*head, use("t2", command="other"), res("t2"))["outcome"] == "not_fetched"
    assert one(*head, use("t2", "mcp__mcm-engine__get_entry", type="error", id=1795))["outcome"] == "fetched"
    assert one(*head, use("t2", "Read", file_path="x"), res("t2", "nope", True))["outcome"] == "not_fetched"


def test_session_start_asks_are_complied_when_the_context_tools_are_called():
    load = "[mcm-engine] Load your working context now via the MCP: call the `session_start` tool."
    compact = "[mcm-engine] This session was just compacted — the summary above dropped detail."
    voice = "[mcm-engine] House voice: read the situation, take a position, be brief."
    got = rows(ctx("SessionStart", load, voice, event="SessionStart"), use("t1", command="ls"), res("t1"),
               use("t2", "mcp__mcm-engine__session_start"))
    assert [(r["kind"], r["outcome"]) for r in got] == [("session_start", "complied"), ("voice", "unmeasurable")]
    assert one(ctx("s", compact, event="SessionStart"), use("t1", "mcp__mcm-engine__get_resume_context"))["outcome"] == "complied"
    assert one(ctx("s", compact, event="SessionStart"), use("t1", SEARCH))["outcome"] == "ignored"


def test_one_attachment_string_holding_two_messages_gives_two_rows():
    got = rows(use("t1", command="x"), ctx("t1", STOP + "\n\n" + LESSON), res("t1"), use("t2", SEARCH))
    assert [(r["kind"], r["outcome"]) for r in got] == [("gate", "complied"), ("lessons", "ran_ok")]


def test_a_message_the_ledger_does_not_know_is_kept_as_unknown_and_other_hooks_text_is_left_out():
    got = rows(use("t1"), ctx("t1", "[mcm-engine] Something new this hook says.", "[other-hook] hello"), res("t1"))
    assert [(r["kind"], r["outcome"]) for r in got] == [("unknown", "unknown")]


def test_timeouts_and_crashes_of_the_hook_are_counted_apart_from_messages():
    cancelled = {"type": "attachment", "attachment": {"type": "hook_cancelled", "hookEvent": "PreToolUse",
                 "toolUseID": "t1", "command": "mcm-engine hook", "timedOut": True, "timeoutMs": 2000}}
    crashed = {"type": "attachment", "attachment": {"type": "hook_non_blocking_error", "hookEvent": "PreToolUse",
               "toolUseID": "t2", "command": "/x/mcm-hook hook", "stderr": "Traceback"}}
    other = {"type": "attachment", "attachment": {"type": "hook_cancelled", "hookEvent": "Stop",
             "toolUseID": "t3", "command": "stop-hook.sh", "timedOut": True}}
    got = rows(use("t1"), cancelled, res("t1"), use("t2"), crashed, res("t2"), other)
    assert [(r["kind"], r["outcome"]) for r in got] == [("timeout", "lost"), ("crash", "lost")]
    rep = ho.summarize(got)
    assert (rep["messages"], rep["lost"], rep["coverage"]) == (0, {"timeout": 1, "crash": 1}, None)


def test_every_message_the_hook_can_emit_in_the_contract_cases_has_a_known_kind():
    seen = set()
    for path in sorted((REPO / "tests/hook_contract/cases").glob("*.json")):
        for step in json.loads(path.read_text(encoding="utf-8")).get("steps", []):
            hso = ((step.get("expect") or {}).get("stdout") or {}).get("hookSpecificOutput") or {}
            for text in filter(None, [hso.get("additionalContext"), hso.get("permissionDecisionReason")]):
                for message in ho.split_messages(text):
                    kind = ho.kind_of(message, hso.get("hookEventName", ""))
                    assert kind != "unknown", (path.name, message[:80])
                    seen.add(kind)
    assert {"gate", "lessons", "fixation", "prompt_recall", "failure_recall", "session_start", "deny", "ask"} <= seen


def test_summary_counts_by_kind_and_outcome_and_coverage_leaves_out_what_cannot_be_judged():
    got = rows(use("t1"), ctx("t1", STOP), res("t1"), use("t2", SEARCH), ctx("t2", STOP), res("t2"),
               ctx("s", "[mcm-engine] House voice: be brief.", event="SessionStart"))
    rep = ho.summarize(got)
    assert rep["by_kind"] == {"gate": {"complied": 1, "no_followup": 1}, "voice": {"unmeasurable": 1}}
    assert (rep["messages"], rep["labelled"], rep["coverage"]) == (3, 1, 0.3333)
    text = ho.format_report(rep)
    assert "gate" in text and "complied" in text and "33.3%" in text


def _write(path, records):
    path.write_text("\n".join(json.dumps(r) for r in records) + "\nnot json\n", encoding="utf-8", newline="\n")


def test_load_reads_files_and_directories_and_counts_a_copied_session_once(tmp_path):
    recs = [use("t1"), ctx("t1", STOP), res("t1"), use("t2", SEARCH)]
    _write(tmp_path / "a.jsonl", recs)
    _write(tmp_path / "b.jsonl", recs + [use("t3"), ctx("t3", STOP), res("t3"), use("t4")])
    (tmp_path / "notes.txt").write_text("x", encoding="utf-8")
    got = ho.label_paths([tmp_path])
    assert [(r["session"], r["tool_use_id"], r["outcome"]) for r in got] == [
        ("a", "t1", "complied"), ("b", "t3", "ignored")]
    assert ho.summarize(got)["sessions"] == 2
    assert len(ho.label_paths([tmp_path / "a.jsonl"])) == 1
    with pytest.raises(OSError):
        ho.label_paths([tmp_path / "missing.jsonl"])


def test_messages_not_tied_to_a_tool_call_are_told_apart_by_record_id_not_by_their_constant_hook_id(tmp_path):
    load = "[mcm-engine] Load your working context now via the MCP: call the `session_start` tool."

    def start(uuid):
        return {**ctx("SessionStart", load, event="SessionStart"), "uuid": uuid}

    _write(tmp_path / "a.jsonl", [start("u-1"), use("t1", SEARCH)])
    _write(tmp_path / "b.jsonl", [start("u-1"), use("t1", SEARCH), start("u-2"), use("t2", "mcp__mcm-engine__session_start")])
    _write(tmp_path / "c.jsonl", [start("u-3"), use("t9", "mcp__mcm-engine__session_start")])
    got = ho.label_paths([tmp_path])
    assert [(r["session"], r["outcome"]) for r in got] == [("a", "ignored"), ("b", "complied"), ("c", "complied")]
    assert all("uuid" not in r and "_key" not in r for r in got)


def test_resume_context_handed_over_by_the_hook_is_its_own_kind_with_nothing_to_judge():
    row = one(ctx("SessionStart", "[mcm-engine] Resume context for 'unxmaal':\nRecent knowledge", event="SessionStart"))
    assert (row["kind"], row["outcome"]) == ("resume_context", "unmeasurable")


def test_a_record_holding_a_unicode_line_separator_is_still_one_record(tmp_path):
    odd = use("t0", command="echo a\u2028b\x0bc\x85d")
    path = tmp_path / "a.jsonl"
    path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in [odd, use("t1"), ctx("t1", STOP), res("t1")]),
                    encoding="utf-8", newline="\n")
    recs = ho.load_records(path)
    assert len(recs) == 4 and recs[0]["message"]["content"][0]["input"]["command"] == "echo a\u2028b\x0bc\x85d"
    path.write_bytes(path.read_bytes().replace(b"\n", b"\r\n"))
    assert len(ho.load_records(path)) == 4


def _cli(*args):
    return subprocess.run([sys.executable, "-m", "mcm_engine.cli", "hook-outcomes", *args], capture_output=True,
                          text=True, encoding="utf-8", cwd=str(REPO))


def test_cli_prints_the_table_writes_the_ledger_and_gates_on_coverage(tmp_path):
    _write(tmp_path / "a.jsonl", [use("t1"), ctx("t1", STOP), res("t1"), use("t2", SEARCH),
                                  use("t3"), ctx("t3", LESSON), res("t3")])
    p = _cli(str(tmp_path), "--out", str(tmp_path / "ledger.jsonl"))
    assert p.returncode == 0, p.stderr
    assert "gate" in p.stdout and "lessons" in p.stdout
    ledger = [json.loads(l) for l in (tmp_path / "ledger.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [(r["kind"], r["outcome"]) for r in ledger] == [("gate", "complied"), ("lessons", "ran_ok")]
    assert "text" not in ledger[0] and ledger[1]["ids"] == ["negative:44", "rule:2074"]
    rep = json.loads(_cli(str(tmp_path), "--json").stdout)
    assert (rep["messages"], rep["coverage"]) == (2, 1.0)
    assert _cli(str(tmp_path), "--min-coverage", "0.9").returncode == 0
    _write(tmp_path / "b.jsonl", [use("u1"), ctx("u1", STOP), res("u1")])
    assert _cli(str(tmp_path), "--min-coverage", "0.9").returncode == 1
    p = _cli(str(tmp_path / "nope.jsonl"))
    assert p.returncode == 2 and "Traceback" not in p.stderr and "nope.jsonl" in p.stderr
