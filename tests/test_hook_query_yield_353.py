"""#353: which lookup query words pay off, read from the hook's events log."""
from __future__ import annotations

import json
import os
import random
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

from mcm_engine.eval import query_yield as qy

from .test_hook_prepared_297 import _project, _run, binary, needs_go, store  # noqa: F401

REPO = Path(__file__).resolve().parents[1]
T0 = 1_800_000_000.0
GET = "mcp__mcm-engine__get_entry"


def prep(session, ts, queries, fresh=None, found=None, src=None, counts=None, status="ok", ms=100, asked=None,
         deferred=None):
    """A prepare row of the new shape; ``found`` maps a fresh query to the ids it returned."""
    fresh = list(queries) if fresh is None else fresh
    row = {"ts": T0 + ts, "session_id": session, "action": "prepare", "queries": queries,
           "asked": len(fresh) if asked is None else asked, "ms": ms, "status": status,
           "src": src or ["ask"] * len(queries), "fresh": [queries.index(q) for q in fresh]}
    if deferred is not None:
        row["deferred"] = [queries.index(q) for q in deferred]
    if status == "ok":
        got = [list((found or {}).get(q, [])) for q in fresh]
        row["found"] = got
        row["counts"] = [len(g) for g in got] if counts is None else counts
        row["entries"] = len({i for g in got for i in g})
    return row


def old(session, ts, queries, asked, status="ok", ms=100):
    row = {"ts": T0 + ts, "session_id": session, "action": "prepare", "queries": queries, "asked": asked, "ms": ms,
           "status": status}
    if status == "ok":
        row["entries"] = 3
    return row


def lesson(session, ts, ids, status="injected"):
    return {"ts": T0 + ts, "session_id": session, "tool": "Write", "action": "lessons", "status": status,
            "query": "x", "ids": ids, "ms": 1}


def log(path: Path, rows, extra: str = "") -> Path:
    path.write_text("".join(json.dumps(r) + "\n" for r in rows) + extra, encoding="utf-8", newline="\n")
    return path


def measure(*paths, transcripts=()):
    rows, stats = qy.load(paths)
    return qy.measure(rows, stats, qy.transcript_facts(transcripts) if transcripts else None)


def by(rep, table, name):
    (row,) = [r for r in rep[table] if r["name"] == name]
    return row


SESSION = [
    prep("s1", 0, ["dockerfile", "json", "uploader"], found={"dockerfile": ["r7", "k31"], "json": ["k31"]}),
    prep("s1", 60, ["dockerfile", "compose"], fresh=["compose"], found={"compose": ["n4"]}),
    lesson("s1", 90, ["rule:7"]),
    lesson("s1", 95, [], status="none"),
]


def test_sent_returned_and_paid_off_are_counted_per_query(tmp_path):
    rep = measure(log(tmp_path / "e.jsonl", SESSION))
    assert rep["lookups"] == 2 and rep["sessions"] == 1 and rep["with_results"] == 2 and rep["sent_only"] == 0
    d = by(rep, "queries", "dockerfile")
    assert (d["listed"], d["sent"], d["measured"], d["returned"], d["distinct"], d["empty"]) == (2, 1, 1, 2, 2, 0)
    assert d["admitted"] == 1, "an entry a reused query found earlier is still that query's when it is admitted"
    j = by(rep, "queries", "json")
    assert (j["listed"], j["sent"], j["returned"], j["distinct"], j["admitted"]) == (1, 1, 1, 1, 0)
    u = by(rep, "queries", "uploader")
    assert (u["sent"], u["returned"], u["empty"], u["admitted"]) == (1, 0, 1, 0)
    assert by(rep, "queries", "compose")["admitted"] == 0
    assert rep["paid"]["admitted"] == {"events": 1, "credited": 1, "lookups": 1, "unlinked": {}}
    words = by(rep, "classes", "word")
    assert (words["queries"], words["sent"], words["returned"], words["distinct"], words["admitted"]) == (4, 4, 4, 3, 1)
    assert words["share"] == 1.0
    assert by(rep, "sources", "ask")["sent"] == 4
    assert "shown" not in d and rep["transcripts"] is False


def test_each_place_in_the_query_list_is_counted_with_the_entries_it_alone_added(tmp_path):
    rep = measure(log(tmp_path / "e.jsonl", SESSION))
    cols = ("name", "queries", "listed", "sent", "measured", "returned", "new", "admitted")
    assert [tuple(r[c] for c in cols) for r in rep["positions"]] == [
        ("1", 1, 2, 1, 1, 2, 2, 1), ("2", 2, 2, 2, 2, 2, 1, 0), ("3", 1, 1, 1, 1, 0, 0, 0)]
    text = qy.format_report(rep)
    assert re.search(r"^place\s+queries\s+listed\s+sent\s+share\s+measured\s+returned\s+new\b", text, re.M), text
    assert re.search(r"^2\s+2\s+2\s+2\s+50%\s+2\s+2\s+1\b", text, re.M), text
    assert all("new" not in r for r in rep["classes"] + rep["queries"])


def test_an_admission_is_credited_only_to_candidates_that_were_live_in_its_session(tmp_path):
    rows = [
        lesson("s1", -5, ["rule:7"]),
        prep("s1", 0, ["dockerfile"], found={"dockerfile": ["r7"]}),
        lesson("s2", 10, ["rule:7"]),
        lesson("s1", 20, ["knowledge:99"]),
        lesson("s1", qy.FRESH_SECONDS + 30, ["rule:7"]),
    ]
    rep = measure(log(tmp_path / "e.jsonl", rows))
    assert by(rep, "queries", "dockerfile")["admitted"] == 0
    assert rep["paid"]["admitted"]["events"] == 3, "a session with no lookup is not in the count"
    assert rep["paid"]["admitted"]["credited"] == 0
    assert rep["paid"]["admitted"]["unlinked"] == {"no live lookup": 2, "not among the candidates": 1}


@pytest.mark.parametrize("query,want", [
    ("headRefOid", "identifier"), ("session_id", "identifier"), ("PreToolUse", "identifier"), ("csv2json", "identifier"),
    ("hook-outcomes", "identifier"), ("353", "number"), ("#353", "number"), ("5.0.1", "number"),
    ("src/app/main.py", "path"), ("ledger.py", "path"), (".gitignore", "path"), ("C:\\tmp\\x", "path"),
    ("dockerfile", "word"), ("README", "word"), ("Dockerfile", "word"), ("naïve", "word"),
    ("docker image scan user", "phrase"), ("two words", "phrase"),
    ("don't", "other"), ("a=b", "other"), ("@owner", "other"), ("", "other"), ("foo()", "other"), ("--force", "other"),
])
def test_a_query_is_put_in_one_of_a_closed_set_of_shapes(query, want):
    assert qy.classify(query) == want and want in qy.CLASSES


@pytest.mark.gauntlet("a-closed-table-fronting-an-open-set", site="src/mcm_engine/eval/query_yield.py:KINDS")
def test_a_shape_nobody_listed_is_reported_as_other_and_never_dropped(tmp_path):
    rows = [prep("s1", 0, ["a=b", "→", "dockerfile"], found={"a=b": ["r1"], "→": ["r2", "x9", "plugin:3"]},
                 src=["ask", "telepathy", "ask"])]
    rep = measure(log(tmp_path / "e.jsonl", rows))
    other = by(rep, "classes", "other")
    assert (other["queries"], other["sent"], other["returned"], other["distinct"]) == (2, 2, 4, 4)
    assert sum(c["sent"] for c in rep["classes"]) == sum(q["sent"] for q in rep["queries"]) == 3
    assert [c["name"] for c in rep["classes"]] == list(qy.CLASSES)
    assert by(rep, "sources", "other")["sent"] == 1, "a source the reader does not know is counted, under other"
    rows.append(lesson("s1", 5, ["x:9"]))
    rows.append(lesson("s1", 6, ["plugin:3"]))
    rep = measure(log(tmp_path / "e.jsonl", rows))
    assert by(rep, "queries", "→")["admitted"] == 1, "an unknown kind letter is not read as a known kind"


def test_rows_from_before_the_change_give_the_sent_columns_only(tmp_path):
    rows = [
        old("s1", 0, ["dockerfile", "json"], asked=2),
        old("s1", 60, ["dockerfile", "compose", "uploader"], asked=2),
        old("s1", 120, ["dockerfile", "compose", "uploader", "ledger", "refunds"], asked=1),
        old("s1", 180 + qy.FRESH_SECONDS, ["dockerfile"], asked=1),
        lesson("s1", 200 + qy.FRESH_SECONDS, ["rule:7"]),
    ]
    rep = measure(log(tmp_path / "e.jsonl", rows))
    assert rep["lookups"] == 4 and rep["with_results"] == 0 and rep["sent_only"] == 4
    assert rep["asked_worked_out"] == 3 and rep["asked_unknown"] == 1
    d = by(rep, "queries", "dockerfile")
    assert (d["listed"], d["sent"], d["measured"], d["returned"], d["distinct"], d["admitted"]) == (4, 2, 0, None, None, None)
    assert by(rep, "queries", "compose")["sent"] == 1
    assert by(rep, "queries", "ledger") == {**by(rep, "queries", "ledger"), "listed": 1, "sent": 0, "measured": 0}
    assert by(rep, "sources", qy.NOT_LOGGED)["listed"] == 11
    assert rep["paid"]["admitted"]["unlinked"] == {"results not in the log": 1}
    text = qy.format_report(rep)
    assert "4 logged before the row carried results" in text and "sent columns only" in text


def test_old_and_new_rows_in_one_session_do_not_guess(tmp_path):
    rows = [
        old("s1", 0, ["dockerfile", "json"], asked=2),
        prep("s1", 60, ["dockerfile", "compose"], fresh=["compose"], found={"compose": ["r7"]}),
        lesson("s1", 70, ["rule:7"]),
        lesson("s1", 71, ["rule:8"]),
    ]
    rep = measure(log(tmp_path / "e.jsonl", rows))
    assert by(rep, "queries", "compose")["admitted"] == 1
    d = by(rep, "queries", "dockerfile")
    assert d["measured"] == 0 and d["admitted"] is None
    assert rep["paid"]["admitted"]["unlinked"] == {"results not in the log": 1}


def test_malformed_and_misshapen_rows_are_counted_and_skipped(tmp_path):
    good = prep("s1", 0, ["dockerfile"], found={"dockerfile": ["r7"]})
    bad = [
        {**good, "ts": T0 + 1, "queries": "dockerfile"},
        {**good, "ts": T0 + 2, "session_id": ""},
        {**good, "ts": "soon"},
        {**good, "ts": T0 + 4, "fresh": [3]},
        {**good, "ts": T0 + 5, "found": []},
        {**good, "ts": T0 + 6, "src": ["ask", "ask"]},
        {**good, "ts": T0 + 7, "counts": ["many"]},
    ]
    path = tmp_path / "e.jsonl"
    path.write_bytes(b"".join(json.dumps(r).encode() + b"\n" for r in [good, *bad])
                     + b"not json\n[1, 2]\n\n\xff\xfe{\n" + b'{"action": "prepare", "torn": ')
    rep = measure(path)
    assert rep["malformed"] == 4 and rep["bad_shape"] == 7 and rep["lookups"] == 1
    assert [q["name"] for q in rep["queries"]] == ["dockerfile"] and by(rep, "queries", "dockerfile")["sent"] == 1
    assert "malformed 4" in qy.format_report(rep) and "bad shape 7" in qy.format_report(rep)


def test_an_empty_log_gives_an_empty_table(tmp_path):
    rep = measure(log(tmp_path / "e.jsonl", []))
    assert rep["lookups"] == 0 and rep["queries"] == [] and rep["cost"]["ms"] is None
    assert all(c["sent"] == 0 for c in rep["classes"]) and rep["cost"]["not_ok_share"] is None
    assert "0 lookups" in qy.format_report(rep)


def test_two_logs_are_merged_and_a_row_in_both_counts_once(tmp_path):
    other = [prep("s2", 30, ["dockerfile"], found={"dockerfile": ["r7", "r8"]}), lesson("s2", 40, ["rule:8"])]
    a = log(tmp_path / "a.jsonl", SESSION)
    b = log(tmp_path / "b.jsonl", SESSION[:2] + other)
    rep = measure(a, b)
    assert rep["lookups"] == 3 and rep["sessions"] == 2 and rep["repeated"] == 2
    d = by(rep, "queries", "dockerfile")
    assert (d["listed"], d["sent"], d["returned"], d["distinct"], d["admitted"]) == (3, 2, 4, 3, 2)
    assert measure(a, a)["queries"] == measure(a)["queries"]


def test_the_report_does_not_depend_on_the_order_of_logs_or_rows(tmp_path):
    rows = SESSION + [prep("s2", 30, ["zeta", "alpha", "json"], found={"alpha": ["r1"]}),
                      prep("s3", 30, ["beta", "353"], found={"353": ["r2"]})]
    a = log(tmp_path / "a.jsonl", rows[:4])
    b = log(tmp_path / "b.jsonl", rows[4:])
    first = measure(a, b)
    shuffled = rows[:]
    random.Random(3).shuffle(shuffled)
    c = log(tmp_path / "c.jsonl", shuffled)
    again = measure(b, a)
    assert {**first, "logs": 0} == {**again, "logs": 0} == {**measure(c), "logs": 0}
    names = [q["name"] for q in first["queries"]]
    assert names[:3] == ["json", "dockerfile", "353"]
    assert names == sorted(names, key=lambda n: (-by(first, "queries", n)["sent"], -by(first, "queries", n)["listed"], n))


def test_cost_is_the_spread_of_time_and_query_count_per_lookup(tmp_path):
    rows = [prep("s1", i, [f"word{chr(97 + i)}{chr(97 + j)}" for j in range(1 + i % 4)], ms=10 * (i + 1)) for i in range(18)]
    rows.append(prep("s1", 50, ["slow"] * 1, status="timeout", ms=8500))
    rows.append(prep("s1", 51, ["gone", "away"], status="error", ms=3))
    rep = measure(log(tmp_path / "e.jsonl", rows))
    assert rep["cost"]["ms"] == {"median": 90, "p95": 180, "max": 8500}
    assert rep["cost"]["queries"] == {"median": 2, "p95": 4, "max": 4}
    assert rep["cost"]["status"] == {"error": 1, "ok": 18, "timeout": 1}
    assert rep["cost"]["not_ok"] == 2 and rep["cost"]["not_ok_share"] == 0.1
    assert rep["cost"]["by_asked"] == [
        {"asked": 1, "lookups": 6, "ms": {"median": 90, "p95": 8500, "max": 8500}},
        {"asked": 2, "lookups": 6, "ms": {"median": 60, "p95": 180, "max": 180}},
        {"asked": 3, "lookups": 4, "ms": {"median": 70, "p95": 150, "max": 150}},
        {"asked": 4, "lookups": 4, "ms": {"median": 80, "p95": 160, "max": 160}}]
    assert "ms by queries asked (median, lookups): 1: 90 (6), 2: 60 (6), 3: 70 (4), 4: 80 (4)" in qy.format_report(rep)
    slow = by(rep, "queries", "slow")
    assert slow["sent"] == 1 and slow["measured"] == 0 and slow["returned"] is None, "a failed round returned nothing to count"


def test_an_admitted_entry_past_the_id_cap_is_reported_and_not_read_as_no_pay_off(tmp_path):
    rows = [prep("s1", 0, ["dockerfile", "json"], found={"dockerfile": ["r1", "r2"], "json": ["r3"]}, counts=[40, 1]),
            lesson("s1", 5, ["rule:39"]), lesson("s1", 6, ["rule:2"])]
    rep = measure(log(tmp_path / "e.jsonl", rows))
    d = by(rep, "queries", "dockerfile")
    assert (d["returned"], d["distinct"], d["capped"], d["admitted"]) == (40, 2, 1, 1)
    assert rep["paid"]["admitted"]["unlinked"] == {"past the id cap": 1}
    assert "past the id cap" in qy.format_report(rep)


def stamp(ts):
    return datetime.fromtimestamp(T0 + ts, tz=timezone.utc).isoformat().replace("+00:00", "Z")


def use(tid, ts, name="Bash", **inp):
    return {"type": "assistant", "timestamp": stamp(ts), "sessionId": "s1",
            "message": {"content": [{"type": "tool_use", "id": tid, "name": name, "input": inp}]}}


def res(tid, ts):
    return {"type": "user", "timestamp": stamp(ts), "sessionId": "s1",
            "message": {"content": [{"type": "tool_result", "tool_use_id": tid, "content": "ok"}]}}


def said(tid, ts, refs):
    lines = "\n".join(f"- {r.split(':')[0].upper()} #{r.split(':')[1]}: a title" for r in refs)
    return {"type": "attachment", "timestamp": stamp(ts), "sessionId": "s1", "attachment": {
        "type": "hook_additional_context", "hookEvent": "PreToolUse", "toolUseID": tid,
        "content": ["[mcm-engine] Lessons matching this action (verify relevance):\n" + lines]}}


def test_with_a_transcript_shown_opened_and_fetched_are_counted(tmp_path):
    events = log(tmp_path / "e.jsonl", SESSION)
    d = tmp_path / "t"
    d.mkdir()
    records = [
        use("g0", -10, GET, entity_type="knowledge", entry_id=31), res("g0", -9),
        use("w1", 91, "Write", file_path="/x"), said("w1", 91, ["rule:7", "negative:4"]), res("w1", 92),
        use("g1", 93, GET, entity_type="rule", entry_id=7), res("g1", 94),
        use("g2", 95, GET, entity_type="knowledge", entry_id=31), res("g2", 96),
        use("g3", 97, GET, entity_type="rule", entry_id=555), res("g3", 98),
        use("g3", 97, GET, entity_type="rule", entry_id=555),
    ]
    (d / "s1.jsonl").write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8", newline="\n")
    rep = measure(events, transcripts=[d])
    assert rep["transcripts"] is True
    dk = by(rep, "queries", "dockerfile")
    assert (dk["admitted"], dk["shown"], dk["opened"], dk["fetched"]) == (1, 1, 1, 2)
    c = by(rep, "queries", "compose")
    assert (c["shown"], c["opened"], c["fetched"]) == (1, 0, 0)
    assert by(rep, "queries", "json")["fetched"] == 0, "json is no longer among the candidates when knowledge:31 is fetched"
    assert rep["paid"]["fetched"] == {"events": 4, "credited": 2, "lookups": 1,
                                      "unlinked": {"no live lookup": 1, "not among the candidates": 1}}
    assert rep["paid"]["shown"]["events"] == 2 and rep["paid"]["opened"]["events"] == 1
    text = qy.format_report(rep)
    assert "shown" in text and "fetched" in text
    assert "transcripts not given" in qy.format_report(measure(events))


def test_a_lesson_shown_to_a_subagent_counts_for_the_session_that_owns_it(tmp_path):
    events = log(tmp_path / "e.jsonl", SESSION)
    d = tmp_path / "t"
    (d / "s1" / "subagents").mkdir(parents=True)
    (d / "s1.jsonl").write_text(json.dumps(use("m1", 80)) + "\n", encoding="utf-8", newline="\n")
    records = [use("w1", 91, "Write", file_path="/x"), said("w1", 91, ["rule:7"]), res("w1", 92),
               use("g1", 93, GET, entity_type="rule", entry_id=7), res("g1", 94)]
    sub = d / "s1" / "subagents" / "agent-a1.jsonl"
    sub.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8", newline="\n")
    for given in ([d], [d / "s1.jsonl", sub]):
        dk = by(measure(events, transcripts=given), "queries", "dockerfile")
        assert (dk["shown"], dk["opened"], dk["fetched"]) == (1, 1, 1), given


def test_the_reader_and_the_go_hook_agree_on_sources_kind_letters_and_candidate_age():
    go = (REPO / "hook" / "prepare.go").read_text(encoding="utf-8")
    sources = re.search(r"prepSources = \[\]string\{([^}]*)\}", go).group(1)
    assert tuple(re.findall(r'"(\w+)"', sources)) == qy.SOURCES
    kinds = re.search(r"func foundIDs.*?case ([^:]*):\s*key = kind\[:1\] \+ id", go, re.S).group(1)
    assert sorted(re.findall(r'"(\w+)"', kinds)) == sorted(qy.KINDS.values())
    assert all(letter == kind[0] for letter, kind in qy.KINDS.items())
    minutes, seconds = re.search(r"candMaxAge\s*=\s*(\d+) \* ([\d.]+)", go).groups()
    assert float(minutes) * float(seconds) == qy.FRESH_SECONDS


def _cli(*args, cwd=None):
    env = {k: v for k, v in os.environ.items() if k != "CLAUDE_PROJECT_DIR"}
    return subprocess.run([sys.executable, "-m", "mcm_engine.cli", "hook-query-yield", *args], capture_output=True,
                          text=True, encoding="utf-8", cwd=str(cwd or REPO), env=env)


def test_the_command_prints_a_table_or_json_and_fails_only_on_input_it_cannot_read(tmp_path):
    events = log(tmp_path / "e.jsonl", SESSION, extra="not json\n")
    p = _cli(str(events))
    assert p.returncode == 0, p.stderr
    assert "2 lookups in 1 session" in p.stdout and "malformed 1" in p.stdout
    assert re.search(r"^word\s+4\s+5\s+4\s+100%", p.stdout, re.M), p.stdout
    assert re.search(r"^dockerfile\s+word\s+ask\s+2\s+1\s+1\s+2\s+2\s+0\s+1$", p.stdout, re.M), p.stdout
    j = _cli(str(events), "--json")
    assert j.returncode == 0 and json.loads(j.stdout)["lookups"] == 2
    assert _cli(str(events), "--json").stdout == j.stdout
    top = _cli(str(events), "--top", "1")
    assert "dockerfile" in top.stdout and "\ncompose" not in top.stdout and "3 more" in top.stdout

    empty = _cli(str(log(tmp_path / "none.jsonl", [])))
    assert empty.returncode == 0 and "0 lookups" in empty.stdout
    missing = _cli(str(tmp_path / "absent.jsonl"))
    assert missing.returncode == 2 and "cannot read" in missing.stderr and missing.stdout == ""
    assert _cli(str(events), "--transcripts", str(tmp_path / "absent")).returncode == 2
    assert _cli(str(tmp_path)).returncode == 2, "a directory is not a log"


def test_with_no_path_the_command_reads_the_projects_own_log(tmp_path):
    root = _project(tmp_path, "proj")
    (root / ".claude").mkdir()
    log(root / ".claude" / "mcp-enforcement-events.jsonl", SESSION)
    (root / "sub").mkdir()
    p = _cli(cwd=root / "sub")
    assert p.returncode == 0 and "2 lookups in 1 session" in p.stdout, p.stdout + p.stderr


@needs_go
def test_the_real_hook_writes_rows_the_command_can_trace_to_an_admission(binary, store, tmp_path):  # noqa: F811
    from mcm_engine.hooks.mcp_http import call_tools

    call_tools(store, [("add_rule", {"title": "Every Dockerfile sets USER 65532 before CMD",
                                     "keywords": "Dockerfile, docker, image, container",
                                     "content": "A Dockerfile that ends as root fails the scan. Fix: add USER 65532 before CMD."})],
               timeout=30)
    root = _project(tmp_path, "live")
    session = {"session_id": "s", "cwd": str(root)}
    _run(binary, ["prepare"], {**session, "hook_event_name": "UserPromptSubmit",
                               "prompt": "Write a Dockerfile for the uploader"}, {"MCM_MCP_URL": store})
    shown = _run(binary, ["prepared", "hook"], {**session, "tool_name": "Write", "tool_input": {
        "file_path": str(root / "Dockerfile"), "content": "FROM x\n"}}, {"MCM_MCP_URL": "http://127.0.0.1:1/mcp"})
    assert "USER 65532" in shown.stdout.decode("utf-8")
    _run(binary, ["prepare"], {**session, "hook_event_name": "UserPromptSubmit",
                               "prompt": "Now give the Dockerfile a healthcheck"}, {"MCM_MCP_URL": "http://127.0.0.1:1/mcp"})
    events = root / ".claude" / "mcp-enforcement-events.jsonl"
    made = [json.loads(x) for x in events.read_text(encoding="utf-8").split("\n") if '"prepare"' in x]
    assert [r["status"] for r in made] == ["ok", "error"] and all(len(x.encode()) < 2500 for x in map(json.dumps, made))
    rep = measure(events)
    assert rep["bad_shape"] == 0 and rep["lookups"] == 2 and rep["with_results"] == 2 and rep["sent_only"] == 0
    d = by(rep, "queries", "Dockerfile")
    assert (d["listed"], d["sent"], d["measured"], d["returned"], d["distinct"], d["admitted"]) == (2, 1, 1, 1, 1, 1)
    assert d["sources"] == {"ask": 2} and d["class"] == "word"
    assert rep["paid"]["admitted"] == {"events": 1, "credited": 1, "lookups": 1, "unlinked": {}}
    assert rep["cost"]["status"] == {"error": 1, "ok": 1}
    assert by(rep, "queries", "healthcheck")["sent"] == 1 and by(rep, "queries", "healthcheck")["returned"] is None


CAPPED = [
    prep("s1", 0, ["dockerfile", "json", "uploader", "ledger"], fresh=["dockerfile", "json"], deferred=["uploader", "ledger"],
         found={"dockerfile": ["r7"]}, src=["call", "ask", "words", "file"]),
    prep("s1", 60, ["dockerfile", "uploader", "ledger"], fresh=["uploader"], deferred=["ledger"],
         found={"uploader": ["n4"]}, src=["call", "words", "file"]),
    lesson("s1", 90, ["negative:4"]),
    prep("s1", 120, ["dockerfile", "uploader", "ledger"], fresh=["ledger"], deferred=[], found={"ledger": ["r9"]},
         src=["call", "words", "file"]),
]


def test_a_query_left_for_a_later_lookup_is_counted_as_deferred_and_not_as_sent(tmp_path):
    rep = measure(log(tmp_path / "e.jsonl", CAPPED))
    assert rep["bad_shape"] == 0 and rep["lookups"] == 3
    led = by(rep, "queries", "ledger")
    assert (led["listed"], led["sent"], led["deferred"], led["measured"], led["returned"]) == (3, 1, 2, 1, 1)
    up = by(rep, "queries", "uploader")
    assert (up["listed"], up["sent"], up["deferred"], up["admitted"]) == (3, 1, 1, 1)
    assert by(rep, "queries", "dockerfile")["deferred"] == 0
    assert by(rep, "sources", "file")["deferred"] == 2 and by(rep, "sources", "words")["deferred"] == 1
    assert by(rep, "sources", "call")["deferred"] == 0
    assert by(rep, "classes", "word")["deferred"] == 3
    assert [r["deferred"] for r in rep["positions"]] == [0, 0, 2, 1]
    assert rep["cost"]["deferred"] == {"median": 1, "p95": 2, "max": 2}
    assert rep["deferred_logged"] == 3
    text = qy.format_report(rep)
    assert "deferred per lookup: median 1, p95 2, max 2" in text
    assert re.search(r"^source\s.*\bdeferred$", text, re.M) and re.search(r"^file\s.*\s2$", text, re.M), text


def test_an_entry_only_a_deferred_query_would_have_found_is_not_blamed_on_the_log(tmp_path):
    rows = [prep("s1", 0, ["dockerfile", "ledger"], fresh=["dockerfile"], deferred=["ledger"], found={"dockerfile": ["r7"]}),
            lesson("s1", 5, ["rule:9"])]
    rep = measure(log(tmp_path / "e.jsonl", rows))
    assert rep["paid"]["admitted"]["unlinked"] == {"not among the candidates": 1}


def test_rows_from_before_the_cap_do_not_claim_to_know_what_was_deferred(tmp_path):
    rep = measure(log(tmp_path / "e.jsonl", SESSION))
    assert by(rep, "queries", "dockerfile")["deferred"] is None and by(rep, "sources", "ask")["deferred"] is None
    assert rep["cost"]["deferred"] is None and rep["deferred_logged"] == 0
    text = qy.format_report(rep)
    assert "deferred per lookup" not in text and re.search(r"^ask\s.*\s-$", text, re.M), text
    mixed = measure(log(tmp_path / "m.jsonl", SESSION + [dict(r, session_id="s2") for r in CAPPED]))
    assert by(mixed, "queries", "dockerfile")["deferred"] == 0 and mixed["deferred_logged"] == 3


@pytest.mark.parametrize("bad", [[5], [0], [1, 1], ["1"], "1", [True]])
def test_a_deferred_list_that_does_not_fit_the_row_is_a_bad_shape(tmp_path, bad):
    row = prep("s1", 0, ["dockerfile", "json", "uploader"], fresh=["dockerfile"], deferred=["json"])
    row["deferred"] = bad
    rep = measure(log(tmp_path / "e.jsonl", [row]))
    assert rep["bad_shape"] == 1 and rep["lookups"] == 0


@needs_go
def test_the_real_hook_logs_what_waited_and_the_command_counts_it(binary, store, tmp_path):  # noqa: F811
    root = _project(tmp_path, "capped")
    event = {"session_id": "s", "cwd": str(root), "hook_event_name": "PostToolUse", "tool_name": "Read",
             "tool_input": {"file_path": str(root / "notes.md")},
             "prompt": "Write csv2json.py: it reads the uploader ledger and prints refunds as json with a Dockerfile "
                       "beside the compose manifest"}
    for _ in range(4):
        _run(binary, ["prepare"], event, {"MCM_MCP_URL": store})
    events = root / ".claude" / "mcp-enforcement-events.jsonl"
    made = [json.loads(x) for x in events.read_text(encoding="utf-8").split("\n") if '"prepare"' in x]
    assert 2 <= len(made) <= 3 and made[0]["deferred"] and made[-1]["deferred"] == []
    rep = measure(events)
    assert rep["bad_shape"] == 0 and rep["deferred_logged"] == len(made)
    assert rep["cost"]["asked"]["max"] <= 6 and rep["cost"]["deferred"]["max"] == len(made[0]["deferred"])
    assert all(q["sent"] == 1 for q in rep["queries"]), "each query was asked once, in its turn"
    assert sum(q["deferred"] for q in rep["queries"]) == sum(len(r["deferred"]) for r in made)
    go = (REPO / "hook" / "prepare.go").read_text(encoding="utf-8")
    assert int(re.search(r"prepAskMax = (\d+)", go).group(1)) == max(
        sum(len(r["queries"][i].split()) == 1 for i in r["fresh"]) for r in made)
