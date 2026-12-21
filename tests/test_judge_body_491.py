"""#491: extra request fields for the judge, the model that answered, and a structured answer."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer, ThreadingHTTPServer
from pathlib import Path

import pytest

from mcm_engine import ruminate, ruminate_judge as rj, ruminate_links as rl
from mcm_engine.replay_queries import open_context

from .test_entries_only_193 import BACKENDS
from .test_judge_table_458 import TABLE, env_of
from .test_mcp_adapter_439 import _url, binary  # noqa: F401
from .test_ruminate_client_419 import hook, served, started  # noqa: F401
from .test_ruminate_server_419 import ME, _open, call, fixture, says, tools_of

REPO = Path(__file__).resolve().parents[1]
BODY = "MCM_RUMINATE_JUDGE_BODY"
HEADER = "MCM_RUMINATE_JUDGE_MODEL_HEADER"
THINKING = {"chat_template_kwargs": {"enable_thinking": False}}


class Fake(HTTPServer):
    """A chat endpoint whose reply is made from the request, and that keeps every request."""

    def __init__(self, reply):
        super().__init__(("127.0.0.1", 0), _Handler)
        self.reply, self.seen = reply, []
        threading.Thread(target=self.serve_forever, daemon=True).start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server_port}/v1"

    def stop(self) -> None:
        self.shutdown()
        self.server_close()


class _Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        body = json.loads(raw)
        self.server.seen.append(body)
        doc, headers = self.server.reply(body)
        out = json.dumps(doc).encode("utf-8")
        self.send_response(200)
        for k, v in headers:
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    def log_message(self, *args):
        pass


def chat(content, **more) -> dict:
    return {**more, "choices": [{"message": {"content": content}}]}


@pytest.fixture
def fake():
    made = []

    def make(reply) -> Fake:
        made.append(Fake(reply))
        return made[-1]
    yield make
    for f in made:
        f.stop()


def needs_the_field(body: dict):
    """A reasoning model behind llama.cpp: an empty reply unless thinking is switched off at the top level."""
    if body.get("chat_template_kwargs") == THINKING["chat_template_kwargs"]:
        return chat("YES"), []
    return chat(""), []


def test_a_judge_that_answers_empty_without_the_field_answers_with_it(fake):
    server = fake(needs_the_field)
    ask, _ = rj.make_judge("local", env_of(server.url))
    assert rj.reading(ask({"A": 1})) == "failed"
    ask, _ = rj.make_judge("local", env_of(server.url, **{BODY: json.dumps(THINKING)}))
    assert rj.reading(ask({"A": 1})) == "yes"
    sent = server.seen[-1]
    assert sent["chat_template_kwargs"] == {"enable_thinking": False} and sent["model"] == "m1"
    assert sent["temperature"] == 0 and sent["max_tokens"] == 16 and [m["role"] for m in sent["messages"]] == ["system", "user"]
    assert "stream" not in sent and set(sent) == {"model", "temperature", "max_tokens", "messages", "chat_template_kwargs"}


def test_the_body_may_replace_the_numbers_but_not_the_question(fake):
    server = fake(lambda body: (chat("YES"), []))
    ask, _ = rj.make_judge("local", env_of(server.url, **{BODY: '{"max_tokens": 64, "temperature": 0.5, "seed": 3}'}))
    ask({"A": 1})
    assert server.seen[0]["max_tokens"] == 64 and server.seen[0]["temperature"] == 0.5 and server.seen[0]["seed"] == 3
    assert server.seen[0]["model"] == "m1" and len(server.seen[0]["messages"]) == 2


@pytest.mark.parametrize("row", TABLE["extras"], ids=lambda r: repr(r["text"])[:40])
def test_the_body_setting_is_read_by_the_table(row):
    fields, why = rj.parse_extra(row["text"])
    assert why == row["why"] and fields == (row["fields"] if not why else {})


@pytest.mark.parametrize("row", TABLE["header_names"], ids=lambda r: repr(r["text"])[:40])
def test_the_header_setting_is_read_by_the_table(row):
    got = rj.header_name(row["text"])
    assert got == (row["name"] if row["ok"] else None)


@pytest.mark.parametrize("text", ['{"model": "planted-zz"}', '{"messages": "planted-zz"}', '{"stream": "planted-zz"}', '["planted-zz"]',
                                  '{"planted-zz"', '{"a":"planted-zz' + "x" * 5000 + '"}'])
def test_a_body_the_judge_may_not_send_stops_the_run_before_any_request_and_names_the_setting(text, fake):
    server = fake(lambda body: (chat("YES"), []))
    with pytest.raises(rj.JudgeError) as e:
        rj.make_judge("local", env_of(server.url, **{BODY: text}))
    assert BODY in str(e.value) and "planted-zz" not in str(e.value)
    assert server.seen == []


def test_a_bad_header_name_stops_the_run_and_names_the_setting(fake):
    server = fake(lambda body: (chat("YES"), []))
    with pytest.raises(rj.JudgeError) as e:
        rj.make_judge("local", env_of(server.url, **{HEADER: "X Model"}))
    assert HEADER in str(e.value) and server.seen == []


def test_the_command_refuses_a_bad_body_with_the_settings_exit_and_no_request(fake, tmp_path):
    server = fake(lambda body: (chat("YES"), []))
    secret = "planted-body-text-do-not-echo"
    env = {**os.environ, "MCM_RUMINATE_JUDGE_URL": server.url, "MCM_RUMINATE_JUDGE_MODEL": "m1",
           BODY: json.dumps({"model": secret})}
    ran = subprocess.run([sys.executable, "-m", "mcm_engine.cli", "ruminate", "run", "--judge", "local", "--store", str(tmp_path / "t.db")],
                         capture_output=True, text=True, cwd=REPO, env=env, timeout=120)
    assert ran.returncode == 2 and BODY in ran.stderr and secret not in ran.stdout + ran.stderr and server.seen == []


@pytest.mark.parametrize("row", TABLE["models"], ids=lambda r: f"{r['header'] or 'none'}-{r['model'][:12]}-{len(r['headers'])}")
def test_the_model_that_answered_reads_by_the_table(row, fake):
    server = fake(lambda body: (json.loads(row["body"]), [tuple(h) for h in row["headers"]]))
    env = env_of(server.url, **({HEADER: row["header"]} if row["header"] else {}))
    ask, _ = rj.make_judge("local", env)
    got = ask({"A": 1})
    assert rj.reading(got) == "yes" and got.model == row["model"]


def test_an_empty_reply_is_failed_and_never_no_and_stops_the_run_after_three(tmp_path):
    ctx = _open("sqlite", tmp_path)
    fixture(ctx.storage)
    asked = []
    doc = rj.run(ruminate.reads_of(ctx.storage), lambda q: asked.append(q) or "", ME)
    assert doc["verdicts"] == [] and doc["failed"] == 3 and doc["unclear"] == 0 and doc["stopped"] == "judge_failed"
    assert len(asked) == 3 and not [f for f in doc["findings"] if f["relation"] == "fixes"]


def test_a_reply_whose_content_is_a_structured_answer_is_the_answer(tmp_path):
    ctx = _open("sqlite", tmp_path)
    fixture(ctx.storage)
    says = lambda q: json.dumps({"answer": "yes" if "w1_widget" in q["PROBLEM"] else "no"})
    doc = rj.run(ruminate.reads_of(ctx.storage), says, ME)
    assert doc["failed"] == 0 and doc["unclear"] == 0 and {v["verdict"] for v in doc["verdicts"]} == {"yes", "no"}


class Said(str):
    model = ""


def test_the_model_that_answered_goes_with_the_verdict_and_the_fixes_link_of_a_run(tmp_path):
    ctx = _open("sqlite", tmp_path)
    fixture(ctx.storage)

    def ask(q) -> str:
        said = Said("YES" if "w1_widget" in q["PROBLEM"] else "NO")
        said.model = "alias-7"
        return said
    doc = rj.run(ruminate.reads_of(ctx.storage), ask, ME)
    fixes = [f for f in doc["findings"] if f["relation"] == "fixes"]
    assert fixes and {f["answered_by"] for f in fixes} == {"alias-7"}
    assert {v["answered_by"] for v in doc["verdicts"]} == {"alias-7"}
    assert {f["answered_by"] for f in doc["findings"] if f["relation"] == "related"} <= {None, ""}


def posting(tools, *, judge=ME, model="alias-7", more=None, verdict="yes", run_id=""):
    got = call(tools, "ruminate_questions", judge=judge, run_id=run_id)
    assert got["questions"]
    rows = [{"source": q["source"], "target": q["target"], "source_rev": q["source_rev"], "target_rev": q["target_rev"],
             "verdict": verdict, **({"answered_by": model} if model is not None else {}), **(more or {})} for q in got["questions"]]
    return call(tools, "ruminate_answers", judge=judge, answers=rows, question_rev=got["question_rev"], run_id=run_id), rows


@pytest.fixture(params=BACKENDS)
def ctx(request, tmp_path):
    c = _open(request.param, tmp_path)
    fixture(c.storage)
    return c


def test_the_model_that_answered_is_stored_with_each_answer_and_each_fixes_link(ctx):
    tools = tools_of(ctx)
    out, rows = posting(tools)
    assert "error" not in out and out["written"] >= 1 and not out.get("refused")
    verdicts = ctx.storage.list_verdicts()
    assert len(verdicts) == len(rows) and {v.answered_by for v in verdicts} == {"alias-7"}
    call(tools, "ruminate_marks", judge=ME, run_id=out["run_id"])
    made = ctx.storage.list_relation_origins()
    assert {o.answered_by for o in made if o.relation == "fixes"} == {"alias-7"}
    assert {o.answered_by for o in made if o.relation == "related"} <= {None}


def test_two_answers_in_one_call_keep_each_their_own_model(ctx):
    tools = tools_of(ctx)
    got = call(tools, "ruminate_questions", judge=ME)
    rows = [{"source": q["source"], "target": q["target"], "source_rev": q["source_rev"], "target_rev": q["target_rev"],
             "verdict": "no", "answered_by": f"m{i % 2}"} for i, q in enumerate(got["questions"])]
    call(tools, "ruminate_answers", judge=ME, answers=rows, question_rev=got["question_rev"])
    by = {(v.source_type, v.source_id): v.answered_by for v in ctx.storage.list_verdicts()}
    assert set(by.values()) == {"m0", "m1"}


def test_an_older_client_that_sends_no_model_is_taken_and_nothing_is_guessed(ctx):
    out, rows = posting(tools_of(ctx), model=None)
    assert "error" not in out and out["recorded"] == len(rows) and not out.get("refused")
    assert {v.answered_by for v in ctx.storage.list_verdicts()} == {None}
    assert {o.answered_by for o in ctx.storage.list_relation_origins()} <= {None}


def test_an_older_server_ignores_a_field_it_does_not_know_so_a_newer_client_works_against_it(ctx):
    out, rows = posting(tools_of(ctx), more={"a_field_from_a_later_release": {"x": 1}})
    assert "error" not in out and out["recorded"] == len(rows) and not out.get("refused")


def test_a_model_name_is_cut_and_cleaned_before_it_is_kept_and_is_never_a_decision(ctx):
    nasty = "m\x1b[31m\x00\n" + "y" * 400 + "\u202e"
    out, rows = posting(tools_of(ctx), model=nasty)
    assert not out.get("refused")
    kept = {v.answered_by for v in ctx.storage.list_verdicts()}
    assert len(kept) == 1
    (name,) = kept
    assert name.startswith("m[31m") and len(name) <= 128 and all(" " <= c <= "~" for c in name)


@pytest.mark.parametrize("bad", [7, ["a"], {"a": 1}, True])
def test_an_answer_with_a_model_that_is_not_text_is_refused_as_bad(ctx, bad):
    out, rows = posting(tools_of(ctx), model=bad)
    assert out["refused"] == {"bad": len(rows)} and out["recorded"] == 0 and ctx.storage.list_verdicts() == []


def test_ruminate_links_shows_which_model_answered(ctx):
    tools = tools_of(ctx)
    out, _ = posting(tools)
    call(tools, "ruminate_marks", judge=ME, run_id=out["run_id"])
    doc = call(tools, "ruminate_links")
    assert doc["by_model"]["alias-7"]["links"] >= 1 and doc["by_model"][rl.NOT_RECORDED]["links"] >= 1
    assert "alias-7" in doc["text"] and rl.NOT_RECORDED in doc["text"]


def test_a_store_of_the_schema_before_this_one_gains_the_columns_and_the_older_inserts_still_work(tmp_path):
    from mcm_engine.schema import CORE_VERSION
    assert CORE_VERSION == 32
    ctx = _open("sqlite", tmp_path)
    db = ctx.storage._db
    for table in ("relation_origins", "ruminate_verdicts"):
        cols = {r["name"] for r in db.execute(f"PRAGMA table_info({table})").fetchall()}
        assert "answered_by" in cols
    db.execute_write("INSERT INTO relation_origins (source_type, source_id, target_type, target_id, relation, origin, run_id, "
                     "source_rev, target_rev) VALUES ('rule', 1, 'error', 1, 'fixes', 'ruminator:x', 'r', 'a', 'b')")
    db.execute_write("INSERT INTO ruminate_verdicts (source_type, source_id, target_type, target_id, judge, verdict, source_rev, "
                     "target_rev, run_id) VALUES ('rule', 1, 'error', 1, 'x', 'no', 'a', 'b', 'r')")
    assert {o.answered_by for o in ctx.storage.list_relation_origins()} == {None}
    assert {v.answered_by for v in ctx.storage.list_verdicts()} == {None}


def test_a_store_made_at_the_schema_before_gets_the_columns_when_this_release_opens_it(tmp_path):
    from mcm_engine import schema
    path = tmp_path / "old.db"
    ctx = open_context(str(path))
    db = ctx.storage._db
    for table in ("relation_origins", "ruminate_verdicts"):
        cols = [r["name"] for r in db.execute(f"PRAGMA table_info({table})").fetchall() if r["name"] != "answered_by"]
        db.execute_write(f"ALTER TABLE {table} RENAME TO {table}_new")
        db.execute_write(f"CREATE TABLE {table} AS SELECT {', '.join(cols)} FROM {table}_new")
        db.execute_write(f"DROP TABLE {table}_new")
    db.execute_write("UPDATE _mcm_versions SET version = 31 WHERE component = 'core'")
    db.commit()
    del ctx, db
    again = open_context(str(path)).storage._db
    for table in ("relation_origins", "ruminate_verdicts"):
        assert "answered_by" in {r["name"] for r in again.execute(f"PRAGMA table_info({table})").fetchall()}
    assert again.execute("SELECT version FROM _mcm_versions WHERE component = 'core'").fetchone()["version"] == schema.CORE_VERSION


def test_a_report_names_the_model_that_answered_its_questions(ctx):
    tools = tools_of(ctx)
    first = call(tools, "ruminate_report", judge=ME)
    assert first["questions"]
    rows = [{"a": q["a"], "b": q["b"], "a_rev": q["a_rev"], "b_rev": q["b_rev"], "verdict": "no", "answered_by": "alias-7"}
            for q in first["questions"]]
    second = call(tools, "ruminate_report", judge=ME, answers=rows, question_rev=first["question_rev"])
    assert "error" not in second and second["duplicates"]["answered_by"] == {"alias-7": len(rows)}
    assert "answered by alias-7" in second["text"]
    older = call(tools, "ruminate_report", judge=ME, answers=[{k: v for k, v in r.items() if k != "answered_by"} for r in rows],
                 question_rev=first["question_rev"])
    assert "answered_by" not in older["duplicates"] and "answered by" not in older["text"]


class Naming(ThreadingHTTPServer):
    """A chat endpoint that names the model that answered, in the reply body and in a header."""
    daemon_threads = True

    def __init__(self, body_model="", header_model="", header="X-Served-By", answer=says):
        super().__init__(("127.0.0.1", 0), _NamingHandler)
        self.body_model, self.header_model, self.header, self.answer, self.seen = body_model, header_model, header, answer, []
        threading.Thread(target=self.serve_forever, daemon=True).start()

    @property
    def env(self) -> dict:
        return {"MCM_RUMINATE_JUDGE_URL": f"http://127.0.0.1:{self.server_port}/v1", "MCM_RUMINATE_JUDGE_MODEL": "configured-alias"}

    def stop(self) -> None:
        self.shutdown()
        self.server_close()


class _NamingHandler(BaseHTTPRequestHandler):
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.seen.append(body)
        doc = chat(self.server.answer(body["messages"][1]["content"]), **({"model": self.server.body_model} if self.server.body_model else {}))
        out = json.dumps(doc).encode()
        self.send_response(200)
        if self.server.header_model:
            self.send_header(self.server.header, self.server.header_model)
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    def log_message(self, *args):
        pass


@pytest.mark.parametrize("settings,named", [({}, "from-body"), ({"MCM_RUMINATE_JUDGE_MODEL_HEADER": "x-served-by"}, "from-header"),
                                            ({"MCM_RUMINATE_JUDGE_MODEL_HEADER": "X-Not-Sent"}, "from-body")])
def test_the_hook_stores_the_model_that_answered_with_each_answer_and_each_fixes_link(binary, tmp_path, started, settings, named):
    up, store = served(tmp_path, started)
    judge = started(Naming("from-body", "from-header"))
    ran = hook(binary, tmp_path / "home", _url(up), "run", "--json", judge=judge, **settings)
    assert ran.returncode == 0, ran.stderr
    assert json.loads(ran.stdout)["answered_by"] == [named]
    s = open_context(str(store), ensure=False).storage
    assert {v.answered_by for v in s.list_verdicts()} == {named} and len(s.list_verdicts()) == 5
    made = s.list_relation_origins()
    assert {o.answered_by for o in made if o.relation == "fixes"} == {named}
    assert {o.answered_by for o in made if o.relation == "related"} == {None}
    links = hook(binary, tmp_path / "home", _url(up), "links")
    assert links.returncode == 0 and named in links.stdout and rl.NOT_RECORDED in links.stdout


def test_a_model_that_names_no_model_leaves_the_answers_with_none_and_the_server_takes_them(binary, tmp_path, started):
    up, store = served(tmp_path, started)
    judge = started(Naming())
    ran = hook(binary, tmp_path / "home", _url(up), "run", "--json", judge=judge, MCM_RUMINATE_JUDGE_MODEL_HEADER="X-Served-By")
    assert ran.returncode == 0, ran.stderr
    assert "answered_by" not in json.loads(ran.stdout)
    s = open_context(str(store), ensure=False).storage
    assert {v.answered_by for v in s.list_verdicts()} == {None} and len(s.list_verdicts()) == 5


def test_a_reply_with_nothing_in_it_is_failed_and_never_recorded_as_no_through_the_real_server(binary, tmp_path, started):
    up, store = served(tmp_path, started)
    judge = started(Naming(answer=lambda user: ""))
    ran = hook(binary, tmp_path / "home", _url(up), "run", "--json", judge=judge)
    assert ran.returncode == 4 and json.loads(ran.stdout)["failed"] == 3
    s = open_context(str(store), ensure=False).storage
    assert s.list_verdicts() == [] and [o for o in s.list_relation_origins() if o.relation == "fixes"] == []


def test_a_body_that_names_the_model_is_refused_by_the_hook_before_any_request(binary, tmp_path, started):
    up, store = served(tmp_path, started)
    judge = started(Naming())
    secret = "planted-body-text-do-not-echo"
    ran = hook(binary, tmp_path / "home", _url(up), "run", judge=judge, MCM_RUMINATE_JUDGE_BODY=json.dumps({"model": secret}))
    assert ran.returncode == 3 and BODY in ran.stderr and secret not in ran.stdout + ran.stderr and judge.seen == []


def test_a_report_judge_that_answers_nothing_is_failed_and_stops_the_run_after_three(tmp_path):
    from .test_ruminate_report_404 import Judge, filler, report, rule
    ctx = _open("sqlite", tmp_path)
    s = ctx.storage
    filler(s)
    for i in range(rj.MAX_FAILURES + 3):
        rule(s, f"a{i}", f"w{i}_loader.py must close w{i}_widget handles", days=1)
        rule(s, f"b{i}", f"close every w{i}_widget handle in w{i}_loader.py", days=2)
    judge = Judge(reply=" \n")
    dup = report(s, judge)["duplicates"]
    assert dup["pairs"] == [] and dup["failed"] == rj.MAX_FAILURES == len(judge.seen) and dup["unclear"] == 0
    assert dup["stopped"] == "judge_failed"
