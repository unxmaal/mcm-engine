"""#204 and #205: the failure hook and the prompt hook search on a word from
the error or the request, never on echoed output, echoed input, a tool name or
an opaque id. The cases are the shapes seen in real sessions."""
from __future__ import annotations

import io
import json
import sys

import pytest

from mcm_engine.hooks import post_tool_use_failure as ptf
from mcm_engine.hooks import terms
from mcm_engine.hooks import user_prompt_submit as ups

# ---- #204: failures ---------------------------------------------------------------

STDOUT_ONLY = [
    # a trailing grep matched nothing: the text is the command's own output
    "Exit code 1\n== 0176\n2026-10-28T23:03:19 logs/jobs/0176.log\n"
    "running Qwen3.6-27B-Q4_K_M on lane code\n== 0177\n2026-10-28T23:03:20 logs/jobs/0177.log",
    "Exit code 1\n[dependency-groups]\ndev = [\n    \"pytest>=9.1.1\",\n]\n\n"
    "[tool.pytest.ini_options]\ntestpaths = [\"tests\"]\ntmp/\n.DS_Store",
    "Exit code 1\n-   5 # A Y position (panel coordinates) inside each opening.\n7a8,9\n> \n>",
    "Exit code 1\ncheck-macos\tpass\t16m34s\thttps://example.test/actions/runs/1/job/2\n"
    "check-linux\tskipping\t0\thttps://example.test/actions/runs/1/job/3",
    # grep hits whose code happens to hold error words
    "Exit code 1\nharness/ceiling.py:24:    #: Set when a run was paused: cannot start more.\n"
    "harness/measure.py:837:        if str(progress.get(\"why\") or \"\").startswith(\"failed to\"):",
    "Exit code 1",
    "Exit code 2\n",
    # stock phrases inside ordinary output
    "Exit code 1\nCamera:\n\n    Model ID: UVC Camera VendorID_10522\n    Status: device not found in registry",
]

NO_SUBJECT = [
    # the shell names nothing searchable once the path is gone
    "Exit code 1\n(eval):1: no matches found: /Users/someone/projects/*tsatd*",
    "Exit code 1\nls: .venv/lib/python3.12/site-packages: No such file or directory",
]

HARNESS = [
    "The user doesn't want to proceed with this tool use. The tool use was rejected (eg. if it was "
    "a file edit, the new_string was NOT written to the file).",
    "The server-side auto mode classifier gave no verdict for Bash: another call in this response "
    "is still under review.",
]

VALIDATION = [
    "Error executing tool get_entry: 1 validation error for get_entryArguments\nentry_id\n"
    "  Field required [type=missing, input_value={'entity_type': 'rule', 'entity_id': '758'}, "
    "input_type=dict]\n    For further information visit https://errors.pydantic.dev/2.14/v/missing",
    "Error executing tool add_rule: 1 validation error for add_ruleArguments\nkeywords\n"
    "  Field required [type=missing, input_value={'title': 'Use uv', 'content': 'x'}, input_type=dict]",
    "Error executing tool report_error: 1 validation error for report_errorArguments\nerror_text\n"
    "  Field required [type=missing, input_value={'error_message': 'make ...python3.12)'}, "
    "input_type=dict]\n\nThis tool's input schema was not in your prompt when you called it. "
    "The input schema is: {\"type\":\"object\",\"properties\":{\"error_text\":{\"title\":\"Error Text\"}}}",
]

GATES = [
    "Error executing tool report_error: ESCALATED BLOCK: 'checkpoint' nudge ignored 3 times. "
    "You MUST call one of: save_snapshot, session_handoff before any other tool.",
    "Error executing tool search: ESCALATED BLOCK: 'hyper_focus' nudge ignored 3 times. "
    "You MUST call one of: add_knowledge, add_rule, session_handoff before any other tool.",
    "Error executing tool add_rule: MANDATORY STOP: 330 tool calls without a handoff.",
    "Error executing tool add_rule: BLOCKED: 65 tool calls without checkpoint, so this call was not run.",
]


@pytest.mark.parametrize("text", STDOUT_ONLY)
def test_a_failed_command_with_no_error_text_is_not_searched(text):
    assert terms.failure_term(text, "Bash") == ("", "no_error")


@pytest.mark.parametrize("text", NO_SUBJECT)
def test_a_shell_error_with_no_subject_is_not_searched(text):
    assert terms.failure_term(text, "Bash") == ("", "no_term")


@pytest.mark.parametrize("text", HARNESS)
def test_a_refusal_from_the_harness_is_not_searched(text):
    assert terms.failure_term(text, "Edit") == ("", "harness")


@pytest.mark.parametrize("text", VALIDATION)
def test_an_argument_validation_error_is_not_searched(text):
    assert terms.failure_term(text, "mcp__mcm-engine__get_entry") == ("", "validation")


@pytest.mark.parametrize("text", GATES)
def test_the_servers_own_gate_message_is_not_searched(text):
    assert terms.failure_term(text, "mcp__mcm-engine__search") == ("", "gate")


@pytest.mark.parametrize("text,want", [
    # the error line is found below echoed output
    ("Exit code 1\nok fetched\nrunning Qwen3.6-27B-Q4_K_M\n\n"
     "zsh: command not found: pdftotext", "pdftotext"),
    ("Exit code 1\n== listing desktop_tti_remove_v8_cache_clear\n"
     "error: pathspec 'nosuchbranch' did not match any file(s) known to git", "nosuchbranch"),
    # a traceback is read at its last line, not at the frames
    ("Exit code 1\nTraceback (most recent call last):\n"
     "  File \"/Users/someone/proj/very_long_module_name_here.py\", line 3, in <module>\n"
     "    import psycopg\nModuleNotFoundError: No module named 'psycopg'", "psycopg"),
    ("Exit code 1\nsome_long_stdout_identifier_1234 ok\nTraceback (most recent call last):\n"
     "  File \"x.py\", line 9, in run\n    go()\nsqlite3.OperationalError: database is locked",
     "operationalerror"),
    # a compiler-style line is an error although it starts like a grep hit
    ("Exit code 2\nsrc/main.c:12:5: error: use of undeclared identifier 'frobnicate'",
     "frobnicate"),
    # paths and ids on the error line are not the term
    ("Exit code 1\n(eval):1: permission denied: /Users/someone/projects/extremely_long_dir/run.sh",
     "permission"),
    ("Exit code 1\nerror: job toolu_01Rd4B4Le8bTzFkzUKDJfaqn failed with a8f08b92083aaa618: "
     "connection refused", "connection"),
])
def test_the_term_comes_from_the_error_line(text, want):
    assert terms.failure_term(text, "Bash")[0] == want


def test_a_tool_that_is_not_a_shell_is_read_whole():
    text = "Error executing tool link_knowledge: UniqueViolation on relations"
    assert terms.failure_term(text, "mcp__kb__link_knowledge") == ("uniqueviolation", "")


def test_a_failure_term_is_never_a_tool_name_or_an_opaque_id():
    text = ("Exit code 1\nerror: add_knowledge rejected by session_013bd2afege3uausxqrf1v8w "
            "after ae6ff22838c048fb0")
    assert terms.failure_term(text, "Bash")[0] == "rejected"


def test_query_from_error_keeps_its_old_answers_on_plain_errors():
    assert ptf.query_from_error("ModuleNotFoundError: No module named 'psycopg'") == "psycopg"
    assert ptf.query_from_error("Raised PermissionError while opening") == "permissionerror"
    assert ptf.query_from_error("ugh no") == ""


# ---- #205: prompts ----------------------------------------------------------------

HEARTBEAT = (
    "Unattended check-in (scheduled 2026-12-06). Continue the queue as before. Steps: "
    "1. Read job 0176 under /Users/someone/harness/logs/jobs. 2. Store findings with "
    "add_knowledge. 3. Remove the timer with CronDelete when the sweep is done. "
    "4. Send a PushNotification only when a decision is needed."
)


def test_the_heartbeat_prompt_does_not_select_a_tool_name():
    term = terms.prompt_term(HEARTBEAT)[0]
    assert term not in terms.TOOL_NAMES
    assert term == "unattended"


@pytest.mark.parametrize("prompt,want", [
    ("we changed the save_snapshot behavior again", "behavior"),
    ("remember the MCM_PORT value we used", "mcm_port"),
    ("we discussed the healthcheck before", "healthcheck"),
    # a file or module name beats a longer generic identifier
    ("continue with harness/revisit.py and the residency_fallback_s_per_gb knob", "revisit"),
    # an issue number beats generic snake_case
    ("resume #1556, the serving_lease_window part", "1556"),
    # opaque ids and paths are never the term
    ("continue the task toolu_01Rd4B4Le8bTzFkzUKDJfaqn in /Users/someone/projects/extremely_long_dir "
     "about deploys", "deploys"),
    ("as before, see session_013bd2afege3uausxqrf1v8w and a97b15f8cf622d325 for the lease", "lease"),
    # markup is not a word
    ("<pasted_content id=\"x\">we decided on the quarantine table</pasted_content>", "quarantine"),
    ("continue https://example.test/some_very_long_identifier_in_a_url the migration", "migration"),
])
def test_the_prompt_term_is_a_project_word(prompt, want):
    assert terms.prompt_term(prompt)[0] == want


@pytest.mark.parametrize("prompt", [
    "<task-notification>\n<task-id>a8f08b92083aaa618</task-id>\n<tool-use-id>toolu_01Rd4B4Le8bTzFkzUKDJfaqn"
    "</tool-use-id>\n<output>continue as before with test_fetch_lock_wait_1238</output></task-notification>",
    "Another Claude session sent a message:\n<agent-message from=\"aa68ef9ce09723e55\">\n"
    "[Subagent hand-back] The text before was tests/test_whisper_group_1024.py</agent-message>",
    "[Cross-session idle notice] \"other\", which you asked to be notified about before, is idle.",
    "<bash-stdout>deploy guard: check passed again for terminal_reason_coherent</bash-stdout>",
])
def test_a_message_the_harness_wrote_is_not_a_request(prompt):
    assert terms.prompt_term(prompt) == ("", "machine")
    assert ups.classify(prompt) == (False, "")


def test_pick_keyword_delegates(monkeypatch):
    assert ups._pick_keyword("we did it again") == ""
    assert ups._pick_keyword(HEARTBEAT) == "unattended"


# ---- the tool-name list is the server's ---------------------------------------------

def test_every_tool_this_server_registers_is_a_stop_term(tmp_path):
    from mcm_engine.config import MCMConfig
    from mcm_engine.server import MCMServer

    server = MCMServer(MCMConfig(project_name="t", db_path=str(tmp_path / "t.db")),
                       project_root=tmp_path)
    registered = {t.name for t in server.mcp._tool_manager.list_tools()}
    assert registered - terms.TOOL_NAMES == set()
    assert {"bash", "read", "edit", "crondelete", "pushnotification"} <= terms.TOOL_NAMES


# ---- both hooks log what they chose ---------------------------------------------------

def _run(mod, monkeypatch, capsys, event, tmp_path, found="[RULE #1] a hit\n  body"):
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(dict(event, cwd=str(tmp_path)))))
    calls = []

    def search(query, cwd):
        calls.append(query)
        return found

    assert mod.main(search=search) == 0
    return calls, capsys.readouterr().out


def _events(tmp_path):
    p = tmp_path / ".claude" / "mcp-enforcement-events.jsonl"
    return [json.loads(x) for x in p.read_text().splitlines()] if p.exists() else []


def test_a_skipped_failure_makes_no_search_and_is_logged(monkeypatch, capsys, tmp_path):
    (tmp_path / ".git").mkdir()
    calls, out = _run(ptf, monkeypatch, capsys,
                      {"tool_name": "Bash", "error": STDOUT_ONLY[0], "session_id": "s"}, tmp_path)
    assert calls == [] and out == ""
    ev = [e for e in _events(tmp_path) if e["action"] == "failure_lookup"]
    assert [(e["status"], e["query"], e["tool"]) for e in ev] == [("no_error", "", "Bash")]


def test_a_searched_failure_is_logged_with_its_term(monkeypatch, capsys, tmp_path):
    (tmp_path / ".git").mkdir()
    event = {"tool_name": "Bash", "session_id": "s",
             "error": "Exit code 1\nlots of output\nzsh: command not found: pdftotext"}
    calls, out = _run(ptf, monkeypatch, capsys, event, tmp_path)
    assert calls == ["pdftotext"] and "pdftotext" in out
    calls, out = _run(ptf, monkeypatch, capsys, event, tmp_path)
    assert calls == [] and out == ""
    ev = [e for e in _events(tmp_path) if e["action"] == "failure_lookup"]
    assert [(e["status"], e["query"]) for e in ev] == [("injected", "pdftotext"), ("dedup", "")]


def test_a_prompt_lookup_is_logged(monkeypatch, capsys, tmp_path):
    (tmp_path / ".git").mkdir()
    calls, _ = _run(ups, monkeypatch, capsys, {"prompt": HEARTBEAT, "session_id": "s"}, tmp_path)
    assert calls == ["unattended"]
    _run(ups, monkeypatch, capsys, {"prompt": "what is 2+2", "session_id": "s"}, tmp_path)
    _run(ups, monkeypatch, capsys,
         {"prompt": "Another Claude session sent a message:\ncontinue as before", "session_id": "s"},
         tmp_path)
    ev = [e for e in _events(tmp_path) if e["action"] == "prompt_lookup"]
    assert [(e["status"], e["query"]) for e in ev] == [("injected", "unattended"), ("machine", "")]


def test_terms_report_counts_by_hook_and_status(tmp_path, capsys, monkeypatch):
    from mcm_engine import cli

    p = tmp_path / "events.jsonl"
    rows = [
        {"ts": 10.0, "action": "failure_lookup", "status": "no_error", "query": "", "tool": "Bash"},
        {"ts": 10.0, "action": "failure_lookup", "status": "injected", "query": "psycopg", "tool": "Bash"},
        {"ts": 10.0, "action": "failure_lookup", "status": "none", "query": "psycopg", "tool": "Bash"},
        {"ts": 10.0, "action": "prompt_lookup", "status": "machine", "query": ""},
        {"ts": 10.0, "action": "lessons", "status": "none", "query": "x"},
    ]
    p.write_text("".join(json.dumps(r) + "\n" for r in rows) + "not json\n")
    monkeypatch.setattr(sys, "argv", ["mcm-engine", "terms-report", "--events", str(p), "--json"])
    cli.main()
    rep = json.loads(capsys.readouterr().out)
    assert rep["failure_lookup"]["n"] == 3
    assert rep["failure_lookup"]["by_status"] == {"injected": 1, "no_error": 1, "none": 1}
    assert rep["failure_lookup"]["searched"] == 2
    assert rep["failure_lookup"]["terms"] == [["psycopg", 2]]
    assert rep["prompt_lookup"]["by_status"] == {"machine": 1}
    monkeypatch.setattr(sys, "argv", ["mcm-engine", "terms-report", "--events", str(p)])
    cli.main()
    text = capsys.readouterr().out
    assert "failure_lookup" in text and "psycopg" in text and "no_error" in text
