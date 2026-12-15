"""#353 steps 2 and 3: the #297 replay run lookup by lookup, so a cap on what one lookup asks can be seen."""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import pytest

from mcm_engine.eval import prepared as prep

from .test_hook_prepared_297 import FOUND, SEARCH, _cli, ask, binary, needs_go, res, store, use, write  # noqa: F401

REPO = Path(__file__).resolve().parents[1]
WIDE = "Write csv2json.py: it reads the uploader ledger and prints refunds as json with a Dockerfile beside the compose manifest"


def _session(path):
    return write(path, [
        ask(WIDE),
        use("a", "Edit", file_path="/p/src/ledger.py", old_string="x" * 5000, new_string="y"), res("a"),
        use("b", "Bash", command="make build"), res("b"),
        {"type": "user", "isSidechain": True, "message": {"content": "a subagent's turn"}},
        use("c", SEARCH, query="dockerfile user"), res("c", FOUND),
        use("d", "Read", file_path="/p/notes.md"), use("e", "Bash", command="ls"),
        {"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": "d", "content": "ok"},
            {"type": "tool_result", "tool_use_id": "e", "content": "ok"}]}},
    ])


def test_a_firing_is_each_user_record_with_the_call_it_answers(tmp_path):
    t = tmp_path / "s.jsonl"
    sizes = _session(t)
    ends = [sum(sizes[:n]) for n in (1, 3, 5, 8, 11)]
    got = prep.firings(t)
    assert [f["upto"] for f in got] == ends, "one firing per user record of the main thread, at its end"
    assert got[0] == {"upto": ends[0]}, "a prompt answers no call"
    assert got[1] == {"upto": ends[1], "tool_name": "Edit", "tool_input": {"file_path": "/p/src/ledger.py"}}, \
        "only the fields the hook reads terms from are passed"
    assert got[2]["tool_input"] == {"command": "make build"}
    assert got[4]["tool_name"] == "Bash" and got[4]["tool_input"] == {"command": "ls"}, "the last result of the record"
    assert {p["offset"] for p in prep.targets(t)} <= set(ends), "every cut is a firing"


ROUNDS_HOOK = r'''
import json, sys
ev = json.loads(sys.stdin.read())
def answer(pairs, queries):
    return {"queries": queries, "entries": [{"kind": k, "id": i, "title": "t"} for k, i in pairs]}
if ev.get("queries"):
    print(json.dumps(answer([["rule", "7"]], ev["queries"])))
else:
    open(sys.argv[0] + ".seen", "a").write(json.dumps(ev) + "\n")
    held = [["rule", "7"]] if ev.get("ask_max") == 0 else []
    out = {"results": [answer(held, ["q1"]) for _ in ev["uptos"]]}
    if "rounds" in ev:
        out["rounds"] = [[4, 1, 6, 11], [2, 0, 4, 11], [4, 2, 0, 12]][:len(ev["rounds"])]
    print(json.dumps(out))
'''


@pytest.fixture
def rounds_hook(tmp_path):
    script = tmp_path / "rounds_hook.py"
    script.write_text(ROUNDS_HOOK, encoding="utf-8")
    return [sys.executable, str(script)]


def _seen(hook):
    return [json.loads(x) for x in Path(hook[1] + ".seen").read_text(encoding="utf-8").split("\n") if x]


def test_score_by_rounds_sends_the_firings_before_each_cut_and_reports_what_they_cost(tmp_path, rounds_hook):
    t = tmp_path / "s.jsonl"
    sizes = _session(t)
    points = prep.targets(t)
    assert len(points) == 1 and points[0]["offset"] == sum(sizes[:5])
    plain = prep.score(points, rounds_hook, kb_url="http://unused/mcp")
    assert "rounds" not in _seen(rounds_hook)[-1] and plain["rounds"] is None and plain["hits"] == 0

    rep = prep.score(points, rounds_hook, kb_url="http://unused/mcp", rounds=2)
    sent = _seen(rounds_hook)[-1]
    assert [r["upto"] for r in sent["rounds"]] == [sum(sizes[:3]), sum(sizes[:5])], "the two firings up to the cut"
    assert sent["rounds"][1]["tool_name"] == "Bash" and sent["uptos"] == [sum(sizes[:5])] and "ask_max" not in sent
    assert rep["rounds"] == {
        "per_cut": 2, "ask_max": None, "lookups": 2,
        "asked": {"median": 2, "p95": 4, "max": 4}, "loose": {"median": 0, "p95": 1, "max": 1},
        "waiting": {"median": 4, "p95": 6, "max": 6}, "trips": {"median": 2, "p95": 4 + prep.LOOSE_SCOPES, "max": 4 + prep.LOOSE_SCOPES}}
    text = prep.format_report(rep)
    assert "2 lookups replayed" in text and "waiting" in text and "round trips" in text

    wide = prep.score(points, rounds_hook, kb_url="http://unused/mcp", rounds=50, ask_max=0)
    sent = _seen(rounds_hook)[-1]
    assert len(sent["rounds"]) == 3 and sent["ask_max"] == 0, "no more rounds than there were firings"
    assert wide["hits"] == 1 and wide["rounds"]["ask_max"] == 0 and wide["rounds"]["trips"]["max"] == 4 + 2 * prep.LOOSE_SCOPES


def test_the_cli_takes_rounds_and_the_cap_to_replay(tmp_path, rounds_hook):
    t = tmp_path / "s.jsonl"
    _session(t)
    cmd = " ".join(f'"{c}"' for c in rounds_hook)
    p = _cli("hook-prepared", str(t), "--hook-cmd", cmd, "--kb-url", "http://unused/mcp", "--rounds", "2",
             "--ask-max", "0", "--json")
    assert p.returncode == 0, p.stderr
    rep = json.loads(p.stdout)
    assert rep["rounds"]["per_cut"] == 2 and rep["rounds"]["ask_max"] == 0 and rep["hits"] == 1
    assert _seen(rounds_hook)[-1]["ask_max"] == 0
    for bad in (["--ask-max", "0"], ["--rounds", "-1"], ["--rounds", "2", "--ask-max", "-3"]):
        p = _cli("hook-prepared", str(t), "--hook-cmd", cmd, "--kb-url", "http://unused/mcp", *bad)
        assert p.returncode == 2 and "--rounds" in p.stderr, f"{bad} is taken and does nothing: {p.stdout}{p.stderr}"


def test_the_replay_and_the_go_hook_agree_on_the_scopes_of_a_loose_query():
    go = (REPO / "hook" / "prepare.go").read_text(encoding="utf-8")
    scopes = re.search(r"looseMinWords \{\s*scopes = \[\]string\{([^}]*)\}", go).group(1)
    assert re.findall(r'"(\w+)"', scopes) == ["rules", "negative"] and prep.LOOSE_SCOPES == 2
    lessons = (REPO / "hook" / "lessons.go").read_text(encoding="utf-8")
    assert 'range []string{"rules", "negative"}' in lessons


@needs_go
def test_the_real_hook_replayed_by_rounds_holds_less_under_the_cap_and_says_what_waited(binary, store, tmp_path):  # noqa: F811
    from mcm_engine.hooks.mcp_http import call_tools

    call_tools(store, [("add_rule", {"title": "The compose manifest pins every image by digest",
                                     "keywords": "compose, manifest, digest",
                                     "content": "A compose manifest with a floating tag drifts. Fix: pin the digest."})],
               timeout=30)
    t = tmp_path / "s.jsonl"
    sizes = write(t, [ask(WIDE),
                      use("a", "Edit", file_path="/p/src/ledger_sync.py", old_string="retry_backoff = follow_type",
                          new_string="minItems = max_delay"), res("a"),
                      use("c", SEARCH, query="manifest"),
                      res("c", "[RULE #1] The compose manifest pins every image by digest (misc)")])
    points = prep.targets(t)
    assert [p["offset"] for p in points] == [sum(sizes[:3])]
    plain = prep.score(points, [str(binary)], kb_url=store)
    capped = prep.score(points, [str(binary)], kb_url=store, rounds=5)
    lifted = prep.score(points, [str(binary)], kb_url=store, rounds=5, ask_max=0)
    assert lifted["rounds"]["waiting"]["max"] == 0 and lifted["rounds"]["lookups"] == capped["rounds"]["lookups"] == 2
    assert capped["rounds"]["asked"]["max"] > 4, "the lookup the prompt sets off is not capped"
    assert capped["rounds"]["asked"]["median"] == 4 and capped["rounds"]["waiting"]["max"] > 0, "the one after a call is"
    assert capped["hits"] == 1, "the prompt's own lookup asked for the manifest"
    assert capped["rows"][0]["candidates"] <= lifted["rows"][0]["candidates"]
    assert len(capped["rows"][0]["queries"]) < len(lifted["rows"][0]["queries"]), "a waiting query is not among the answered"
    assert len(plain["rows"][0]["queries"]) >= len(capped["rows"][0]["queries"])


@needs_go
def test_the_first_lookup_of_a_prompt_can_be_scored_alone(binary, store, tmp_path):  # noqa: F811
    from types import SimpleNamespace

    from mcm_engine.hooks.mcp_http import call_tools

    seed = {"tool": "add_rule", "args": {"title": "The compose manifest pins every image by digest",
                                         "keywords": "compose, manifest, digest",
                                         "content": "A compose manifest with a floating tag drifts. Fix: pin the digest."}}
    call_tools(store, [(seed["tool"], seed["args"])], timeout=30)
    tasks = [SimpleNamespace(id="t1", prompt=WIDE, seed=[seed])]
    whole = prep.battery_recall(tasks, [str(binary)], kb_url=store)
    first = prep.battery_recall(tasks, [str(binary)], kb_url=store, first_lookup=True)
    lifted = prep.battery_recall(tasks, [str(binary)], kb_url=store, first_lookup=True, ask_max=0)
    assert whole["held"] == first["held"] == lifted["held"] == 1
    assert len(first["rows"][0]["queries"]) == len(lifted["rows"][0]["queries"]) == len(whole["rows"][0]["queries"]), \
        "the lookup a prompt sets off asks every term"
