"""#419: rumination through the server. The tools hold the store side; a client only asks the model."""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from mcm_engine import ruminate, ruminate_judge as rj, ruminate_links as rl
from mcm_engine.replay_queries import open_context
from mcm_engine.tools.ruminate import register_ruminate_tools

from .test_cognition_301 import _FakeMCP
from .test_entries_only_193 import BACKENDS, _new_store
from .test_ruminate_404 import err, filler, know, rule

REPO = Path(__file__).resolve().parents[1]
ME = "local:fake"


def _open(backend, tmp_path, name="new"):
    sub = tmp_path / name
    sub.mkdir(exist_ok=True)
    store = _new_store(backend, sub)
    c = open_context(store)
    c.store, c.backend = store, backend
    return c


@pytest.fixture(params=BACKENDS)
def ctx(request, tmp_path):
    return _open(request.param, tmp_path)


def tools_of(c) -> dict:
    mcp = _FakeMCP()
    register_ruminate_tools(mcp, c)
    return mcp.tools


@pytest.fixture
def tools(ctx):
    return tools_of(ctx)


def call(tools, name, **kw) -> dict:
    return json.loads(tools[name](**kw))


def pair(s, n=0):
    old = err(s, f"w{n}_widget crashed", days=n + 1)
    later = rule(s, f"w{n}", f"w{n}_widget needs care", days=60)
    return old, later


def says(user: str) -> str:
    """The fixed answers of the fake judge: odd-numbered widgets are fixed by their note."""
    return "YES" if re.search(r"w[13]_widget", json.loads(user)["PROBLEM"]) else "NO"


def client(tools, judge=ME, answer=says, *, limit=0) -> dict:
    """What a client does: fetch questions, answer each, post them, until none is left; then the no-model pass."""
    run_id, asked, rounds = "", 0, 0
    while True:
        got = call(tools, "ruminate_questions", judge=judge, limit=limit, run_id=run_id)
        assert "error" not in got, got
        if not got["questions"]:
            break
        rounds += 1
        assert rounds < 50, "the questions never ran out"
        answers = [{"source": q["source"], "target": q["target"], "source_rev": q["source_rev"],
                    "target_rev": q["target_rev"],
                    "verdict": {True: "yes", False: "no", None: "unclear"}[rj.verdict(answer(q["user"]))]}
                   for q in got["questions"]]
        asked += len(answers)
        out = call(tools, "ruminate_answers", judge=judge, answers=answers, question_rev=got["question_rev"],
                   run_id=run_id)
        assert "error" not in out, out
        run_id = out["run_id"]
    out = call(tools, "ruminate_marks", judge=judge, run_id=run_id)
    assert "error" not in out, out
    return {"run_id": out["run_id"], "asked": asked, "rounds": rounds}


def fixture(s) -> None:
    filler(s, 30)
    for n in range(4):
        pair(s, n)
    for i in range(3):
        know(s, f"quux_gateway.go zorblax_handshake notes {i}", f"part {i}")
    err(s, "frob_relay.py snark_buffer overflowed", days=9)
    rule(s, "frob", "frob_relay.py snark_buffer is sized at start", days=61)


def held(s) -> dict:
    """What a store holds of the ruminator's work, without run ids, row ids or times."""
    return {
        "links": sorted((o.source_type, o.source_id, o.target_type, o.target_id, o.relation, o.origin,
                         o.source_rev, o.target_rev) for o in s.list_relation_origins() if not o.ended_reason),
        "relations": sorted((x.source_type.value, x.source_id, x.target_type.value, x.target_id, x.relation, x.note)
                            for x in s.iter_relations()),
        "verdicts": sorted((v.source_type, v.source_id, v.target_type, v.target_id, v.judge, v.verdict,
                            v.source_rev, v.target_rev) for v in s.list_verdicts()),
    }


class _Judge(BaseHTTPRequestHandler):
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        reply = json.dumps({"choices": [{"message": {"content": says(body["messages"][1]["content"])}}]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(reply)))
        self.end_headers()
        self.wfile.write(reply)

    def log_message(self, *args):
        pass


@pytest.fixture
def judge_url():
    server = HTTPServer(("127.0.0.1", 0), _Judge)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}/v1"
    server.shutdown()
    server.server_close()


@pytest.mark.parametrize("backend", BACKENDS)
def test_a_run_through_the_tools_writes_what_the_command_writes(backend, tmp_path, judge_url):
    direct = _open(backend, tmp_path, "direct")
    fixture(direct.storage)
    env = {**os.environ, "MCM_RUMINATE_JUDGE_URL": judge_url, "MCM_RUMINATE_JUDGE_MODEL": "fake"}
    run = subprocess.run([sys.executable, "-m", "mcm_engine.cli", "ruminate", "run", "--judge", "local", "--write",
                          "--store", direct.store, "--json"], capture_output=True, text=True, cwd=REPO, env=env)
    assert run.returncode == 0, run.stderr
    doc = json.loads(run.stdout)
    want = held(open_context(direct.store, ensure=False).storage)
    assert doc["asked"] == 5 and len(want["verdicts"]) == 5
    assert {x[4] for x in want["links"]} == {"fixes", "related"}

    served = _open(backend, tmp_path, "served")
    fixture(served.storage)
    out = client(tools_of(served))
    assert out["asked"] == 5
    assert held(served.storage) == want


def test_the_no_model_pass_writes_what_the_command_writes_with_no_judge(ctx, tmp_path):
    fixture(ctx.storage)
    want = rj.run(ruminate.reads_of(ctx.storage), None, "none")["findings"]
    assert want
    t = tools_of(ctx)
    assert call(t, "ruminate_questions", judge="none")["questions"] == []
    out = call(t, "ruminate_marks", judge="none")
    assert out["written"] == len(want)
    assert {(o.source_type, o.source_id, o.target_type, o.target_id) for o in ctx.storage.list_relation_origins()} == \
        {(*rl._ref(f["source"]), *rl._ref(f["target"])) for f in want}


def test_questions_carry_what_the_model_is_sent_and_change_nothing(ctx, tools):
    s = ctx.storage
    old, later = pair(s, 1)

    def state():
        reads = ruminate.reads_of(s)
        return ([(e.kind, e.id, e.hit_count, e.last_hit_at, e.reinforcement_count) for e in ruminate.corpus(reads)],
                list(s.iter_relations()), s.list_relation_origins(), s.list_verdicts())
    before = state()
    got = call(tools, "ruminate_questions", judge=ME)
    assert state() == before
    assert got["system"] == rj.SYSTEM and got["question_rev"] == rj.question_rev() and got["more"] is False
    (q,) = got["questions"]
    assert (q["source"], q["target"]) == (f"rule#{later[1]}", f"error#{old[1]}")
    assert set(json.loads(q["user"])) == {"PROBLEM", "NOTE"}
    by_ref = {(e.kind, e.id): e for e in ruminate.corpus(ruminate.reads_of(s))}
    assert (q["source_rev"], q["target_rev"]) == (rj.revision(by_ref[later]), rj.revision(by_ref[old]))


def test_questions_are_bounded_by_count_and_by_size(ctx, tools, monkeypatch):
    from mcm_engine import ruminate_steps as steps
    s = ctx.storage
    for n in range(6):
        pair(s, n)
    got = call(tools, "ruminate_questions", judge=ME, limit=2)
    assert len(got["questions"]) == 2 and got["more"] is True
    monkeypatch.setattr(steps, "QUESTIONS_BATCH", 4)
    assert len(call(tools, "ruminate_questions", judge=ME)["questions"]) == 4
    assert len(call(tools, "ruminate_questions", judge=ME, limit=500)["questions"]) == 6
    monkeypatch.setattr(steps, "QUESTIONS_MAX", 3)
    assert len(call(tools, "ruminate_questions", judge=ME, limit=500)["questions"]) == 3
    one = len(got["questions"][0]["user"].encode("utf-8"))
    monkeypatch.setattr(steps, "QUESTIONS_BYTES", one + 1)
    small = call(tools, "ruminate_questions", judge=ME, limit=500)
    assert len(small["questions"]) == 1 and small["more"] is True


def test_a_stale_answer_is_refused(ctx, tools):
    s = ctx.storage
    old, later = pair(s)
    got = call(tools, "ruminate_questions", judge=ME)
    (q,) = got["questions"]
    s.update_entry("rule", later[1], body="w0_widget needs care, and a flush first")
    out = call(tools, "ruminate_answers", judge=ME, question_rev=got["question_rev"],
               answers=[{**{k: q[k] for k in ("source", "target", "source_rev", "target_rev")}, "verdict": "yes"}])
    assert out["written"] == 0 and out["recorded"] == 0 and out["refused"] == {"changed": 1}
    assert list(s.iter_relations()) == [] and s.list_verdicts() == []
    again = call(tools, "ruminate_questions", judge=ME)["questions"]
    assert len(again) == 1 and again[0]["source_rev"] != q["source_rev"]


def test_an_answer_to_an_older_wording_is_refused(ctx, tools, monkeypatch):
    s = ctx.storage
    pair(s)
    got = call(tools, "ruminate_questions", judge=ME)
    (q,) = got["questions"]
    monkeypatch.setattr(rj, "SYSTEM", rj.SYSTEM + " Count a workaround as a fix.")
    out = call(tools, "ruminate_answers", judge=ME, question_rev=got["question_rev"],
               answers=[{**{k: q[k] for k in ("source", "target", "source_rev", "target_rev")}, "verdict": "yes"}])
    assert out["error"] == "question_changed"
    assert list(s.iter_relations()) == [] and s.list_verdicts() == []


def test_an_answer_nobody_asked_for_is_refused(ctx, tools):
    s = ctx.storage
    old, later = pair(s)
    a, b = know(s, "alpha topic", "alpha"), know(s, "beta topic", "beta")
    by_ref = {(e.kind, e.id): e for e in ruminate.corpus(ruminate.reads_of(s))}
    out = call(tools, "ruminate_answers", judge=ME, question_rev=rj.question_rev(), answers=[
        {"source": f"knowledge#{a[1]}", "target": f"knowledge#{b[1]}", "verdict": "yes",
         "source_rev": rj.revision(by_ref[a]), "target_rev": rj.revision(by_ref[b])},
        {"source": "rule#99999", "target": f"error#{old[1]}", "verdict": "yes", "source_rev": "x", "target_rev": "y"},
        {"source": "nonsense", "target": 7, "verdict": "yes"},
        {"source": f"rule#{later[1]}", "target": f"error#{old[1]}", "verdict": "maybe",
         "source_rev": rj.revision(by_ref[later]), "target_rev": rj.revision(by_ref[old])}])
    assert out["written"] == 0 and out["recorded"] == 0
    assert out["refused"] == {"not_pending": 2, "bad": 2}
    assert list(s.iter_relations()) == []


def test_a_second_run_asks_only_what_is_left(ctx, tools):
    s = ctx.storage
    for n in range(4):
        pair(s, n)
    first = client(tools)
    assert first["asked"] == 4
    assert call(tools, "ruminate_questions", judge=ME)["questions"] == []
    assert client(tools)["asked"] == 0
    assert len(call(tools, "ruminate_questions", judge="local:other")["questions"]) == 2


def test_a_stopped_client_picks_up_where_it_left_off(ctx, tools):
    s = ctx.storage
    for n in range(4):
        pair(s, n)
    got = call(tools, "ruminate_questions", judge=ME, limit=1)
    (q,) = got["questions"]
    out = call(tools, "ruminate_answers", judge=ME, question_rev=got["question_rev"],
               answers=[{**{k: q[k] for k in ("source", "target", "source_rev", "target_rev")}, "verdict": "no"}])
    rest = client(tools)
    assert rest["asked"] == 3 and out["run_id"] != rest["run_id"]


def test_an_unclear_or_failed_answer_writes_nothing_and_is_asked_again(ctx, tools):
    s = ctx.storage
    err(s, "frob_relay.py snark_buffer overflowed", days=9)
    rule(s, "frob", "frob_relay.py snark_buffer is sized at start", days=61)
    for word in ("failed", "unclear"):
        got = call(tools, "ruminate_questions", judge=ME)
        (q,) = got["questions"]
        out = call(tools, "ruminate_answers", judge=ME, question_rev=got["question_rev"],
                   answers=[{**{k: q[k] for k in ("source", "target", "source_rev", "target_rev")}, "verdict": word}])
        assert out["written"] == 0 and out[word] == 1 and out["refused"] == {}
        assert out["recorded"] == (word == "unclear")
        marks = call(tools, "ruminate_marks", judge=ME, run_id=out["run_id"])
        assert marks["written"] == 0 and marks["waiting"] == 1
        assert list(s.iter_relations()) == []
        assert [v.verdict for v in s.list_verdicts()] == ["unclear"] * (word == "unclear")
    assert len(call(tools, "ruminate_questions", judge=ME)["questions"]) == 1
    assert call(tools, "ruminate_marks", judge="none")["written"] == 1


def test_a_model_that_never_gives_a_yes_or_no_does_not_keep_the_client_on_the_same_pairs(ctx, tools):
    s = ctx.storage
    for n in range(5):
        pair(s, n)
    out = client(tools, answer=lambda user: "perhaps", limit=2)
    assert out["asked"] == 5 and out["rounds"] == 3
    assert list(s.iter_relations()) == []
    again = client(tools, answer=lambda user: "NO", limit=2)
    assert again["asked"] == 5 and again["run_id"] != out["run_id"]
    assert client(tools)["asked"] == 0
    assert call(tools, "ruminate_questions", judge=ME, run_id="mine")["error"] == "bad_run"


@pytest.mark.gauntlet("a-fact-about-the-harness-recorded-as-a-verdict-on-the-subject",
                      site="src/mcm_engine/ruminate_judge.py:_Asker.reply")
def test_a_judge_that_failed_leaves_the_pair_for_the_next_run(ctx):
    s = ctx.storage
    err(s, "frob_relay.py snark_buffer overflowed", days=9)
    rule(s, "frob", "frob_relay.py snark_buffer is sized at start", days=61)

    def down(q):
        raise rj.JudgeError("timed out")
    for ask in (down, lambda q: "perhaps"):
        doc = rj.run(ruminate.reads_of(s), ask, ME, skip=rl.settled(s))
        assert doc["findings"] == [] and doc["failed"] + doc["unclear"] == 1
        assert rl.write(s, doc, rl.new_run_id())["written"] == 0
    doc = rj.run(ruminate.reads_of(s), lambda q: "NO", ME, skip=rl.settled(s))
    assert [f["relation"] for f in doc["findings"]] == ["related"] and doc["asked"] == 1


def test_the_server_names_the_run_and_keeps_another_judges_run_apart(ctx, tools):
    s = ctx.storage
    for n in range(2):
        pair(s, n)
    got = call(tools, "ruminate_questions", judge=ME, limit=1)
    (q,) = got["questions"]
    answer = [{**{k: q[k] for k in ("source", "target", "source_rev", "target_rev")}, "verdict": "no"}]
    for bad in ("mine", "rum-20260101T000000Z-zzzzzzzz", "run-a"):
        out = call(tools, "ruminate_answers", judge=ME, question_rev=got["question_rev"], answers=answer, run_id=bad)
        assert out["error"] == "bad_run", bad
    assert s.list_verdicts() == []
    out = call(tools, "ruminate_answers", judge=ME, question_rev=got["question_rev"], answers=answer)
    assert re.fullmatch(r"rum-\d{8}T\d{6}Z-[0-9a-f]{8}", out["run_id"]) and out["recorded"] == 1
    other = call(tools, "ruminate_questions", judge="local:other", limit=1)
    (q2,) = other["questions"]
    theirs = [{**{k: q2[k] for k in ("source", "target", "source_rev", "target_rev")}, "verdict": "yes"}]
    out2 = call(tools, "ruminate_answers", judge="local:other", question_rev=other["question_rev"], answers=theirs,
                run_id=out["run_id"])
    assert out2["error"] == "bad_run" and list(s.iter_relations()) == []
    assert call(tools, "ruminate_marks", judge="local:other", run_id=out["run_id"])["error"] == "bad_run"
    assert "error" not in call(tools, "ruminate_marks", judge=ME, run_id=out["run_id"])


@pytest.mark.parametrize("judge", ["", "fake", "local:", "hosted:model", "local:a b", "none:x"])
def test_a_judge_name_the_server_cannot_read_is_refused(ctx, tools, judge):
    pair(ctx.storage)
    assert call(tools, "ruminate_questions", judge=judge)["error"] == "bad_judge"
    assert call(tools, "ruminate_answers", judge=judge, question_rev=rj.question_rev(), answers=[])["error"] == \
        "bad_judge"
    assert call(tools, "ruminate_marks", judge=judge)["error"] == "bad_judge"


def test_a_run_can_be_taken_back_and_counted_through_the_tools(ctx, tools):
    s = ctx.storage
    fixture(s)
    out = client(tools)
    audit = call(tools, "ruminate_links")
    want = rl.audit(s, ruminate.reads_of(s))
    assert audit == {**want, "text": rl.format_audit(want)} and audit["links"] == audit["standing"] > 0
    assert audit["by_run"][out["run_id"]]["links"] == audit["links"]
    want = ruminate.survey(ruminate.reads_of(s))
    assert call(tools, "ruminate_survey") == {**want, "text": ruminate.format_survey(want)}
    recall = call(tools, "ruminate_recall", pairs=1)
    assert recall["pairs"] == 1 and recall["shown_with_links"] >= recall["shown_without_links"]
    assert recall["text"] == rl.format_recall(recall)
    gone = call(tools, "ruminate_undo", run_id=out["run_id"])
    assert gone == {"run_id": out["run_id"], "removed": audit["links"],
                    "text": f"Run {out['run_id']}: {audit['links']} links removed"}
    assert list(s.iter_relations()) == []
    assert call(tools, "ruminate_undo", run_id="nonsense")["error"] == "bad_run"


def test_settling_ends_the_stale_links_only_when_asked(ctx, tools):
    s = ctx.storage
    old, later = pair(s, 1)
    client(tools)
    s.update_entry("rule", later[1], body="w1_widget needs care, and a flush first")
    assert call(tools, "ruminate_links")["stale"] == 1 and len(list(s.iter_relations())) == 1
    out = call(tools, "ruminate_links", settle=True)
    assert out["settled"] == 1 and out["stale"] == 0 and list(s.iter_relations()) == []
    assert out["text"].startswith("Ended 1 stale link\nLinks the ruminator made")


def test_a_writing_step_says_what_it_did_in_a_line_a_client_can_print(ctx, tools):
    s = ctx.storage
    fixture(s)
    got = call(tools, "ruminate_questions", judge=ME)
    answers = [{**{k: q[k] for k in ("source", "target", "source_rev", "target_rev")},
                "verdict": says(q["user"]).lower()} for q in got["questions"]]
    out = call(tools, "ruminate_answers", judge=ME, question_rev=got["question_rev"], answers=answers)
    assert out["text"] == (f"Run {out['run_id']}, judge {ME}: 5 answers taken; 2 fixes links written; "
                           "5 remembered; unclear 0; failed 0; refused 0")
    marks = call(tools, "ruminate_marks", judge=ME, run_id=out["run_id"])
    assert marks["text"] == (f"Run {out['run_id']}: {marks['written']} related links written from shared file names "
                             "and identifiers; 0 pairs wait for the model")
    assert "text" not in call(tools, "ruminate_questions", judge=ME)
    assert set(call(tools, "ruminate_undo", run_id="nonsense")) == {"error", "detail"}


def test_the_kept_shortlists_follow_every_change_to_the_entries(ctx, tools, monkeypatch):
    from mcm_engine import ruminate_steps as steps
    s = ctx.storage
    _, later = pair(s, 0)
    built = []
    real = ruminate.shortlisting
    monkeypatch.setattr(ruminate, "shortlisting", lambda entries, **kw: built.append(1) or real(entries, **kw))
    steps._KEPT.clear()
    assert len(call(tools, "ruminate_questions", judge=ME)["questions"]) == 1
    assert len(call(tools, "ruminate_questions", judge=ME)["questions"]) == 1
    assert len(built) == 1
    pair(s, 1)
    assert len(call(tools, "ruminate_questions", judge=ME)["questions"]) == 2 and len(built) == 2
    s.update_entry("rule", later[1], body="nothing shared any more")
    assert len(call(tools, "ruminate_questions", judge=ME)["questions"]) == 1 and len(built) == 3
    monkeypatch.setattr(ruminate, "PER_ANCHOR", ruminate.PER_ANCHOR + 1)
    call(tools, "ruminate_questions", judge=ME)
    assert len(built) == 4


def test_a_store_that_cannot_hold_origins_says_so(ctx, tools, monkeypatch):
    from mcm_engine.backends import Capability
    pair(ctx.storage)
    caps = set(ctx.storage.capabilities) - {Capability.RELATION_ORIGIN}
    monkeypatch.setattr(type(ctx.storage), "capabilities", frozenset(caps), raising=False)
    for name, kw in (("ruminate_questions", dict(judge=ME)), ("ruminate_marks", dict(judge="none")),
                     ("ruminate_links", {}), ("ruminate_undo", dict(run_id=rl.new_run_id()))):
        out = call(tools, name, **kw)
        assert out["error"] == "store" and "cannot record who made a relation" in out["detail"], name


def test_recall_leaves_the_environment_alone(ctx, tools, monkeypatch):
    from mcm_engine.tools import search as search_mod
    pair(ctx.storage, 1)
    client(tools)
    real, during = search_mod._search_all_scopes, []

    def watched(*a, **kw):
        during.append((os.environ.get("MCM_SEARCH_LINKED_CAP"), kw.get("linked_cap")))
        return real(*a, **kw)
    monkeypatch.setattr(search_mod, "_search_all_scopes", watched)
    for held_in_env, cap in (("7", 7), (None, 3)):
        during.clear()
        if held_in_env is None:
            monkeypatch.delenv("MCM_SEARCH_LINKED_CAP", raising=False)
        else:
            monkeypatch.setenv("MCM_SEARCH_LINKED_CAP", held_in_env)
        doc = rl.recall(ctx)
        assert doc["pairs"] == 1 and (doc["shown_without_links"], doc["shown_with_links"]) == (0, 1)
        assert during == [(held_in_env, 0), (held_in_env, 0), (held_in_env, cap)]
        assert os.environ.get("MCM_SEARCH_LINKED_CAP") == held_in_env


def test_a_search_that_starts_inside_another_keeps_its_own_link_cap(ctx, tools, monkeypatch):
    from mcm_engine.tools import search as search_mod
    s = ctx.storage
    old, later = pair(s, 1)
    client(tools)
    first_inside, second_done, real, out = threading.Event(), threading.Event(), search_mod._inferred_links, {}

    def held(*a, **kw):
        if threading.current_thread().name == "first" and not first_inside.is_set():
            first_inside.set()
            assert second_done.wait(20)
        return real(*a, **kw)
    monkeypatch.setattr(search_mod, "_inferred_links", held)

    def go(cap):
        out[cap] = search_mod._search_all_scopes(ctx.search, s, rl._Still(ctx.counters), "crashed", 10, [],
                                                 min_rank=0.0, project="", linked_cap=cap)
    first = threading.Thread(target=go, args=(0,), name="first")
    first.start()
    assert first_inside.wait(20)
    go(3)
    second_done.set()
    first.join(30)
    assert f"[RULE #{later[1]}]" not in out[0] and f"#{old[1]}]" in out[0]
    assert f"[may answer ERROR #{old[1]}]" in out[3]


def test_a_client_is_sent_every_candidate_of_a_problem_not_only_the_first_packet(ctx, tools):
    s = ctx.storage
    err(s, "w0_widget crashed", days=1)
    for i in range(11):
        rule(s, f"note {i}", f"w0_widget needs care, part {i}", days=60 + i)
    assert client(tools, answer=lambda user: "NO")["asked"] == 11
