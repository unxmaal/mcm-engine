"""#424: the native API serves every registered capability over HTTP JSON, from the one tool registration."""
from __future__ import annotations

import asyncio
import inspect
import json
import logging
import re
import sqlite3

import pytest
from mcp.server.fastmcp.exceptions import ToolError
from starlette.routing import Route
from starlette.testclient import TestClient

from mcm_engine.config import MCMConfig, NudgeConfig
from mcm_engine.server import MCMServer
from mcm_engine.transport import _configure_transport_security, build_asgi_app

PLANTED = "sk-planted-424-do-not-echo"
RULE = {"title": "Bind port zero in tests", "keywords": "port, tests",
        "content": "Ask the system for a free port; a fixed one collides when two suites run."}
RULE_2 = {"title": "Quote globs in zsh", "keywords": "zsh, glob",
          "content": "An unquoted star with no match stops the command in zsh."}
JUDGE = "local:fake"

# Every capability, in an order where the ids each step names already exist. A capability with no step fails
# test_every_capability_has_a_step, so a new one cannot skip the comparison.
STEPS = [
    ("session_start", {"workspace": "parity"}),
    ("add_knowledge", {"topic": "port-zero", "summary": "Tests bind port zero.", "detail": "Fixed ports collide."}),
    ("add_knowledge", {"topic": "zsh-globs", "summary": "Quote globs in zsh.", "kind": "decision"}),
    ("add_negative", {"category": "testing", "what_failed": "A fixed port in two suites",
                      "why_failed": "Both bound 49221", "correct_approach": "Bind port zero"}),
    ("report_error", {"error_text": "OSError: [Errno 48] Address already in use", "context": "services tests"}),
    ("add_rule", RULE),
    ("add_rule", RULE_2),
    ("import_rules", {"rules": [{"title": "Log to a file", "keywords": "logs", "content": "Long output goes to a file."}]}),
    ("report_error", {"error_text": "w1_widget crashed on start", "context": "widget service"}),
    ("add_rule", {"title": "Warm the widget", "keywords": "w1", "content": "w1_widget needs a warm cache before start."}),
    ("add_rule", {"title": "pool sockets", "keywords": "pool",
                  "content": "Reuse sockets: conftest_pool.py opened one per worker until ports ran out"}),
    ("add_rule", {"title": "ephemeral ports", "keywords": "pool",
                  "content": "Workers must share the socket that conftest_pool.py hands out"}),
    ("search", {"query": "port", "limit": 5}),
    ("search", {"query": "port", "limit": 5, "detail": "full"}),
    ("ruminate_survey", {}),
    ("ruminate_questions", {"judge": JUDGE}),
    ("ruminate_answers", lambda seen: {
        "judge": JUDGE, "question_rev": seen["ruminate_questions"]["question_rev"],
        "answers": [{**{k: q[k] for k in ("source", "target", "source_rev", "target_rev")},
                     "verdict": "yes" if "w1_widget" in q["user"] else "no"}
                    for q in seen["ruminate_questions"]["questions"]]}),
    ("ruminate_marks", lambda seen: {"judge": JUDGE, "run_id": seen["ruminate_answers"]["run_id"]}),
    ("ruminate_links", {}),
    ("ruminate_recall", {"pairs": 5}),
    ("ruminate_undo", lambda seen: {"run_id": seen["ruminate_answers"]["run_id"]}),
    ("ruminate_links", {"settle": True}),
    ("ruminate_report", {"as_of": "2031-01-01", "days": 30}),
    ("ruminate_report", {"judge": JUDGE, "as_of": "2031-01-01"}),
    ("ruminate_report", lambda seen: {
        "judge": JUDGE, "as_of": "2031-01-01", "final": True, "question_rev": seen["ruminate_report"]["question_rev"],
        "answers": [{**{k: q[k] for k in ("a", "b", "a_rev", "b_rev")}, "verdict": "yes"}
                    for q in seen["ruminate_report"]["questions"]]}),
    ("get_entry", {"entity_type": "knowledge", "entry_id": 1}),
    ("scroll_entries", {"entity_type": "knowledge", "limit": 5}),
    ("read_rule", {"file_path": "rules/none.md"}),
    ("list_rules", {}),
    ("export_rules", {}),
    ("list_triggers", {}),
    ("reinforce_knowledge", {"entry_id": 1}),
    ("reinforce_rule", {"rule_id": 1}),
    ("pin_item", {"entry_type": "knowledge", "entry_id": 1}),
    ("unpin_item", {"entry_type": "knowledge", "entry_id": 1}),
    ("set_rule_metadata", {"rule_id": 1, "importance": 1}),
    ("promote_to_rule", {"source_type": "knowledge", "source_id": 2, "title": "Quote every glob"}),
    ("link_knowledge", {"source_type": "rule", "source_id": 1, "target_type": "error", "target_id": 1,
                        "relation": "fixes", "note": "the rule answers the error"}),
    ("get_related", {"entry_type": "error", "entry_id": 1}),
    ("trace_chain", {"entry_type": "rule", "entry_id": 1}),
    ("unlink_knowledge", {"source_type": "rule", "source_id": 1, "target_type": "error", "target_id": 1,
                          "relation": "fixes"}),
    ("record_decision", {"topic": "ports", "scenario": "two suites at once", "reasoning": "fixed ports collide",
                         "outcome": "bind port zero", "based_on": ["knowledge#1"]}),
    ("supersede_knowledge", {"old_id": 1, "new_id": 2}),
    ("unsupersede_knowledge", {"knowledge_id": 1}),
    ("supersede_rule", {"old_id": 1, "new_id": 2}),
    ("unsupersede_rule", {"rule_id": 1}),
    ("report_outcome", {"rule_ids": [1], "passed": True}),
    ("find_duplicate_rules", {}),
    ("find_conflicting_rules", {}),
    ("find_duplicate_entries", {"entity_type": "knowledge"}),
    ("find_conflicting_entries", {"entity_type": "knowledge"}),
    ("sift_candidates", {"candidates": [RULE]}),
    ("consolidation_report", {}),
    ("sanitize_corpus", {"dry_run": True}),
    ("sanitize_knowledge", {"dry_run": True}),
    ("kb_recall", {"claim_id": 2, "reason": "parity"}),
    ("recall_entry", {"entity_type": "negative", "entry_id": 1, "reason": "parity"}),
    ("list_quarantine", {}),
    ("mark_quarantine_filed", {"entity_type": "negative", "entry_id": 1, "issue_ref": "#424"}),
    ("restore_entry", {"entity_type": "negative", "entry_id": 1}),
    ("recall_events", {}),
    ("restore_rule", {}),
    ("sync_rules", {}),
    ("record_session_metrics", {"cc_session_id": "parity-1", "in_tokens": 10, "out_tokens": 20}),
    ("session_metrics_report", {}),
    ("cognition_candidates", {"workspace": "parity"}),
    ("save_snapshot", {"goal": "parity", "progress": "half", "workspace": "parity"}),
    ("get_resume_context", {"workspace": "parity"}),
    ("session_summary", {}),
    ("response_sizes_report", {"as_json": True}),
    ("response_sizes_report", {}),
    ("session_handoff", {"status": "parity done", "workspace": "parity"}),
]


# What may differ between two stores given the same calls: the clock, where the store is, and a run's minted id.
_RUN = re.compile(r"rum-\d{8}T\d{6}Z-[0-9a-f]{8}")
_CLOCK = re.compile(r"\d{4}-\d\d-\d\d[T ]\d\d:\d\d(:\d\d(\.\d+)?)?([+-]\d\d:\d\d|Z)?")
_AGO = re.compile(r"\b\d+(\.\d+)?\s*(ms|s|sec|secs|seconds?|m|min|minutes?)\b( ago)?")


def _server(tmp_path, name="a", **nudges):
    root = tmp_path / name
    root.mkdir()
    config = MCMConfig(project_name="parity", db_path=str(root / "kb.db"), nudges=NudgeConfig(**nudges))
    return MCMServer(config, project_root=root), root


def _app(server):
    return build_asgi_app(server, transport="streamable-http")


def _client(app, **kw):
    return TestClient(app, base_url="http://127.0.0.1:8080", **kw)


def _norm(value, root):
    text = value if isinstance(value, str) else json.dumps(value, sort_keys=True, default=str)
    return _AGO.sub("<dur>", _CLOCK.sub("<ts>", _RUN.sub("<run>", text.replace(str(root), "<dir>"))))


def _mcp_text(result) -> str:
    blocks = result[0] if isinstance(result, tuple) else result
    return "".join(b.text for b in blocks)


def _args(args, seen):
    return args(seen) if callable(args) else args


def _note(seen, name, value):
    """Keep a step's reply, as an object when it is one, for a later step whose arguments depend on it."""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            pass
    seen[name] = value


async def _through_mcp(server, steps):
    out, seen = [], {}
    for name, args in steps:
        try:
            out.append(("ok", _mcp_text(await server.mcp.call_tool(name, _args(args, seen)))))
            _note(seen, name, out[-1][1])
        except ToolError as e:
            out.append(("failed", str(e)))
    return out


def _through_api(client, steps, session):
    seen = {}
    for name, args in steps:
        reply = client.post(f"/api/v1/call/{name}", json=_args(args, seen), headers={"Mcm-Session": session})
        _note(seen, name, reply.json())
        yield name, reply


def _as_mcp_text(name, status, body) -> tuple:
    """What an MCP client would have been shown for this API reply."""
    if status >= 400:
        return "failed", f"Error executing tool {name}: {body['detail']}"
    if set(body) <= {"text", "nudge"} and "text" in body:
        return "ok", body["text"] + (f"\n\n---\n{body['nudge']}" if body.get("nudge") else "")
    return "ok", body


def _assert_same(name, reply, over_mcp, root_api, root_mcp):
    kind, text = over_mcp
    got_kind, got = _as_mcp_text(name, reply.status_code, reply.json())
    assert got_kind == kind, (name, reply.status_code, reply.json(), text)
    want = json.loads(text) if isinstance(got, dict) else text
    assert _norm(got, root_api) == _norm(want, root_mcp), name


def _dump(path, root):
    con = sqlite3.connect(path)
    shadow = ("_data", "_idx", "_config", "_docsize", "_content")
    tables = [r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")
              if not r[0].endswith(shadow) and r[0] != "link_use"]  # how many requests came, not what they did (#455)
    return {t: sorted(_norm(list(row), root) for row in con.execute(f'SELECT * FROM "{t}"')) for t in tables}


def test_every_capability_has_a_step(tmp_path):
    server, _ = _server(tmp_path)
    registered = {t.name for t in asyncio.run(server.mcp.list_tools())}
    assert registered - {n for n, _ in STEPS} == set(), "a capability with no step in STEPS is not compared"
    assert {n for n, _ in STEPS} - registered == set()

    @server.mcp.tool()
    def planted_424() -> str:
        return "x"

    again = {t.name for t in asyncio.run(server.mcp.list_tools())}
    assert again - {n for n, _ in STEPS} == {"planted_424"}


def test_a_call_through_the_api_matches_the_call_through_mcp_for_every_capability(tmp_path):
    never_blocked = {"nudge_escalation_threshold": 10_000}
    over_mcp, root_a = _server(tmp_path, "a", **never_blocked)
    over_api, root_b = _server(tmp_path, "b", **never_blocked)
    steps = STEPS
    want = asyncio.run(_through_mcp(over_mcp, steps))
    client = _client(_app(over_api))
    assert [(n, t) for (n, _), (k, t) in zip(steps, want) if k != "ok"] == [], "every step must be a valid call"
    for (name, r), over in zip(_through_api(client, steps, "parity"), want):
        _assert_same(name, r, over, root_b, root_a)
    asked = json.loads(want[[n for n, _ in steps].index("ruminate_questions")][1])["questions"]
    wrote = json.loads(want[[n for n, _ in steps].index("ruminate_answers")][1])
    assert asked and wrote["written"] >= 1, "the rumination steps must ask a real question and write a real link"
    reports = [json.loads(t) for (n, _), (_, t) in zip(steps, want) if n == "ruminate_report"]
    assert reports[1]["questions"] and reports[2]["duplicates"]["pairs"], "the report steps must ask and propose"
    assert _dump(root_b / "kb.db", root_b) == _dump(root_a / "kb.db", root_a)


def test_a_session_that_ignores_the_nudges_is_refused_through_the_api_as_through_mcp(tmp_path):
    over_mcp, _ = _server(tmp_path, "a")
    over_api, _ = _server(tmp_path, "b")
    steps = [s for s in STEPS if not callable(s[1])]
    want = asyncio.run(_through_mcp(over_mcp, steps))
    client = _client(_app(over_api))
    statuses = []
    for (name, r), over in zip(_through_api(client, steps, "heedless"), want):
        _assert_same(name, r, over, tmp_path / "b", tmp_path / "a")
        statuses.append(r.status_code)
    assert set(statuses) == {200, 403} and statuses.count(403) > 5
    fresh = client.post("/api/v1/call/list_rules", json={}, headers={"Mcm-Session": "another"})
    assert fresh.status_code == 200, "one session's block is not another's"


def test_capabilities_are_the_registered_tools_with_their_schemas(tmp_path):
    server, _ = _server(tmp_path)
    body = _client(_app(server)).get("/api/v1/capabilities")
    assert body.status_code == 200
    listed = {c["name"]: c for c in body.json()["capabilities"]}
    tools = {t.name: t for t in asyncio.run(server.mcp.list_tools())}
    assert set(listed) == set(tools) and len(tools) > 40
    for name, tool in tools.items():
        assert listed[name]["arguments"] == tool.inputSchema, name
        assert listed[name]["description"] == (tool.description or ""), name
    assert body.json()["api"] == "v1"


def _one_sided(server, app, listed) -> dict:
    tools = {t.name for t in asyncio.run(server.mcp.list_tools())}
    under_api = [r.path for r in app.routes if isinstance(r, Route) and r.path.startswith("/api")]
    return {"only_mcp": tools - set(listed), "only_api": set(listed) - tools,
            "own_routes": [p for p in under_api if p != "/api{rest:path}"]}


def test_a_capability_on_one_surface_only_is_caught(tmp_path, monkeypatch):
    from mcm_engine import api

    server, _ = _server(tmp_path)
    app = _app(server)
    names = lambda: [c["name"] for c in _client(app).get("/api/v1/capabilities").json()["capabilities"]]
    assert _one_sided(server, app, names()) == {"only_mcp": set(), "only_api": set(), "own_routes": []}

    real = api.capabilities
    monkeypatch.setattr(api, "capabilities", lambda mcp: real(mcp)[1:] + [{"name": "api_only", "description": "",
                                                                         "arguments": {}}])
    found = _one_sided(server, app, names())
    assert found["only_api"] == {"api_only"} and len(found["only_mcp"]) == 1
    monkeypatch.undo()

    app.routes.insert(0, Route("/api/v1/extra", lambda request: None))
    assert _one_sided(server, app, names())["own_routes"] == ["/api/v1/extra"]


@pytest.mark.parametrize("path, body, status, error", [
    ("/api/v1/call/no_such_capability", {}, 404, "unknown_capability"),
    ("/api/v1/call/search", {"query": "port", "limit": "many"}, 422, "bad_arguments"),
    ("/api/v1/call/search", {}, 422, "bad_arguments"),
    ("/api/v1/call/search", {"query": "port", "limt": 3}, 422, "bad_arguments"),
    ("/api/v1/call/search", ["port"], 422, "bad_arguments"),
    ("/api/v1/nothing", {}, 404, "not_found"),
])
def test_a_bad_call_is_refused_with_its_status_and_a_json_body(tmp_path, path, body, status, error):
    server, _ = _server(tmp_path)
    r = _client(_app(server)).post(path, json=body)
    assert (r.status_code, r.json()["error"]) == (status, error)
    assert r.headers["content-type"].startswith("application/json")


def test_an_unknown_argument_names_itself_and_changes_nothing(tmp_path):
    server, root = _server(tmp_path)
    client = _client(_app(server))
    r = client.post("/api/v1/call/add_knowledge", json={"topic": "t", "summary": "s", "sumary": "typo"})
    assert r.status_code == 422 and "sumary" in json.dumps(r.json()["detail"])
    assert sqlite3.connect(root / "kb.db").execute("SELECT count(*) FROM knowledge").fetchone() == (0,)


def test_other_bad_requests_are_json_too(tmp_path):
    server, _ = _server(tmp_path)
    client = _client(_app(server))
    r = client.post("/api/v1/call/search", content=b"{not json", headers={"content-type": "application/json"})
    assert (r.status_code, r.json()["error"]) == (400, "bad_json")
    r = client.get("/api/v1/call/search")
    assert (r.status_code, r.json()["error"]) == (405, "method_not_allowed")
    r = client.post("/api/v1/capabilities", json={})
    assert (r.status_code, r.json()["error"]) == (405, "method_not_allowed")
    r = client.post("/api/v1/call/search", json={"query": "port"}, headers={"Mcm-Session": "bad id!"})
    assert (r.status_code, r.json()["error"]) == (400, "bad_session")
    r = client.post("/api/v1/call/search", json={"query": "port"}, headers={"Mcm-Session": "x" * 129})
    assert (r.status_code, r.json()["error"]) == (400, "bad_session")


def test_a_body_over_the_limit_is_refused_whole(tmp_path, monkeypatch):
    from mcm_engine import api

    monkeypatch.setattr(api, "BODY_MAX", 200)
    server, root = _server(tmp_path)
    r = _client(_app(server)).post("/api/v1/call/add_knowledge",
                                      json={"topic": "t", "summary": "s" * 400})
    assert (r.status_code, r.json()["error"]) == (413, "too_large")
    assert sqlite3.connect(root / "kb.db").execute("SELECT count(*) FROM knowledge").fetchone() == (0,)


def test_a_version_the_server_does_not_serve_names_the_ones_it_does(tmp_path):
    server, _ = _server(tmp_path)
    client = _client(_app(server))
    r = client.get("/api/v2/capabilities")
    assert r.status_code == 404 and r.json() == {"error": "unknown_version", "versions": ["v1"]}
    assert client.get("/api").json() == {"versions": ["v1"]}


@pytest.mark.gauntlet("a-fact-about-the-harness-recorded-as-a-verdict-on-the-subject",
                      site="src/mcm_engine/api.py:_call")
def test_a_failure_in_a_capability_is_a_500_with_the_reason_and_no_trace(tmp_path):
    server, _ = _server(tmp_path)

    @server.mcp.tool()
    def breaks_424(n: int) -> str:
        raise RuntimeError(f"broke on {n}")

    @server.mcp.tool()
    def refuses_424() -> str:
        raise PermissionError("not for you")

    client = _client(_app(server), raise_server_exceptions=False)
    r = client.post("/api/v1/call/breaks_424", json={"n": 3})
    assert r.status_code == 500 and r.json() == {"error": "failed", "detail": "broke on 3"}
    assert "Traceback" not in r.text
    r = client.post("/api/v1/call/refuses_424", json={})
    assert r.status_code == 403 and r.json() == {"error": "refused", "detail": "not for you"}


def test_the_result_is_an_object_when_the_capability_returns_one_and_text_otherwise(tmp_path):
    from mcm_engine import api

    assert api.result_of('{"a": 1}') == {"a": 1}
    assert api.result_of("plain words") == {"text": "plain words"}
    assert api.result_of("[1, 2]") == {"text": "[1, 2]"}
    assert api.result_of("7") == {"text": "7"}
    assert api.result_of({"a": 1}) == {"a": 1}
    assert api.result_of(None) == {"text": ""}
    assert api.result_of("answer\n\n---\nRULES CHECK: stored?") == {"text": "answer", "nudge": "RULES CHECK: stored?"}
    assert api.result_of("a\n\n---\nnot a nudge") == {"text": "a\n\n---\nnot a nudge"}

    server, _ = _server(tmp_path)
    client = _client(_app(server))
    sizes = client.post("/api/v1/call/response_sizes_report", json={"as_json": True}).json()
    assert "tools" in sizes and "text" not in sizes
    assert set(client.post("/api/v1/call/list_rules", json={}).json()) <= {"text", "nudge"}


def _calls(client, session=None) -> int:
    headers = {"Mcm-Session": session} if session else {}
    text = client.post("/api/v1/call/session_summary", json={}, headers=headers).json()["text"]
    return int(re.search(r"Tool calls: (\d+)", text).group(1))


def test_two_api_sessions_do_not_share_session_state(tmp_path):
    server, _ = _server(tmp_path)
    client = _client(_app(server))
    for _ in range(4):
        client.post("/api/v1/call/search", json={"query": "port"}, headers={"Mcm-Session": "one"})
    one, two = _calls(client, "one"), _calls(client, "two")
    assert one >= 4 and two < one
    for _ in range(3):
        client.post("/api/v1/call/search", json={"query": "port"})
    assert _calls(client) < 3, "a call with no session id starts from nothing and leaves nothing behind"
    assert _calls(client, "one") > one, "the same id is the same session"


def test_the_oldest_api_session_is_dropped_past_the_cap(tmp_path, monkeypatch):
    from mcm_engine import api

    monkeypatch.setattr(api, "SESSIONS", 2)
    server, _ = _server(tmp_path)
    client = _client(_app(server))
    for _ in range(3):
        client.post("/api/v1/call/search", json={"query": "port"}, headers={"Mcm-Session": "old"})
    before = _calls(client, "old")
    for sid in ("b", "c"):
        client.post("/api/v1/call/search", json={"query": "port"}, headers={"Mcm-Session": sid})
    assert _calls(client, "old") < before


def _mcp_post(client, headers=None):
    return client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
                       headers={"accept": "application/json, text/event-stream", **(headers or {})})


def test_what_the_mcp_endpoint_refuses_for_auth_the_api_refuses(tmp_path, monkeypatch):
    server, _ = _server(tmp_path)
    monkeypatch.setenv("MCM_AUTH_REQUIRED", "true")
    with _client(_app(server)) as client:
        for headers in ({}, {"authorization": "Basic abc"}, {"authorization": f"Bearer {PLANTED}"}):
            mcp = _mcp_post(client, headers)
            assert mcp.status_code == 401
            for r in (client.get("/api/v1/capabilities", headers=headers),
                      client.post("/api/v1/call/search", json={"query": "port"}, headers=headers),
                      client.get("/api", headers=headers)):
                assert (r.status_code, r.json()) == (mcp.status_code, mcp.json())
        assert client.get("/healthz").status_code == 200


def test_a_host_the_mcp_endpoint_refuses_the_api_refuses(tmp_path):
    server, _ = _server(tmp_path)
    _configure_transport_security(server, host="127.0.0.1")
    with _client(_app(server)) as client:
        assert client.get("/api/v1/capabilities").status_code == 200
        bad = {"host": "evil.example:8080"}
        assert _mcp_post(client, bad).status_code == 421
        r = client.get("/api/v1/capabilities", headers=bad)
        assert (r.status_code, r.json()["error"]) == (421, "bad_host")
        r = client.post("/api/v1/call/search", json={"query": "port"}, headers=bad)
        assert (r.status_code, r.json()["error"]) == (421, "bad_host")
        r = client.post("/api/v1/call/search", json={"query": "port"}, headers={"origin": "http://evil.example"})
        assert (r.status_code, r.json()["error"]) == (403, "bad_origin")
        r = client.post("/api/v1/call/search", content=b'{"query": "port"}', headers={"content-type": "text/plain"})
        assert (r.status_code, r.json()["error"]) == (415, "bad_content_type")


def _has_secret(*texts) -> bool:
    return any(PLANTED in t for t in texts)


def test_no_reply_or_log_line_carries_a_credential(tmp_path, monkeypatch, caplog):
    assert _has_secret("ok", f"Bearer {PLANTED}") and not _has_secret("ok", "Bearer other")
    server, root = _server(tmp_path)
    monkeypatch.setenv("MCM_AUTH_REQUIRED", "true")
    caplog.set_level(logging.DEBUG)
    client = _client(_app(server), raise_server_exceptions=False)
    auth = {"authorization": f"Bearer {PLANTED}"}
    replies = [client.get("/api/v1/capabilities", headers=auth),
               client.post("/api/v1/call/search", json={"query": "port"}, headers=auth)]
    monkeypatch.setenv("MCM_AUTH_REQUIRED", "false")
    replies += [client.post("/api/v1/call/search", json={"query": "port", "limit": PLANTED}, headers=auth),
                client.post("/api/v1/call/search", json={"query": "port"}, headers={**auth, "Mcm-Session": PLANTED + "!"}),
                client.post("/api/v1/call/no_such", json={"token": PLANTED}, headers=auth)]
    logs = [p.read_text(encoding="utf-8", errors="replace") for p in root.rglob("*.log")]
    assert not _has_secret(*(r.text for r in replies), *(str(dict(r.headers)) for r in replies), caplog.text, *logs)


def test_search_bench_times_a_search_through_the_api(tmp_path):
    from mcm_engine.eval import search_bench as sb

    server, _ = _server(tmp_path)
    asyncio.run(server.mcp.call_tool("add_knowledge", {"topic": "port-zero", "summary": "Tests bind port zero."}))
    rep = sb.run(server, ["port"], n=1, repeat=1)
    assert rep["http"]["api_one_ms"] > 0 and rep["http"]["one_ms"] > 0
    assert rep["http"]["api_in_flight"] == 1
    assert rep["http"]["api_same_ids"] is True and rep["http"]["api_serial_same_ids"] is True
    assert "through the API" in sb.format_report(rep)


def test_a_tool_that_calls_a_sibling_tool_gets_its_answer_not_a_coroutine(tmp_path):
    """#425: on a real server the decorator must hand back the function written, not its async wrapper."""
    server, root = _server(tmp_path)

    async def go():
        await server.mcp.call_tool("add_knowledge", {"topic": "zsh-globs", "summary": "Quote globs in zsh."})
        return _mcp_text(await server.mcp.call_tool(
            "promote_to_rule", {"source_type": "knowledge", "source_id": 1, "title": "Quote every glob"}))

    assert "coroutine" not in asyncio.run(go())
    assert sqlite3.connect(root / "kb.db").execute("SELECT title FROM rules").fetchall() == [("Quote every glob",)]
    tool = server.mcp._tool_manager.get_tool("add_rule")
    assert inspect.iscoroutinefunction(tool.fn) and not inspect.iscoroutinefunction(tool.fn.__wrapped__)


def test_the_same_session_id_from_two_principals_is_two_sessions():
    from mcm_engine import api

    sessions = api.Sessions()
    assert sessions.get("s", "alice") is sessions.get("s", "alice")
    assert sessions.get("s", "alice") is not sessions.get("s", "bob")
    assert sessions.get("", "alice") is not sessions.get("", "alice")


def test_a_result_that_is_not_json_and_a_fault_in_the_api_itself_are_json_500s(tmp_path, monkeypatch):
    from mcm_engine import api

    server, _ = _server(tmp_path)

    @server.mcp.tool()
    def odd_424():
        return {"when": object()}

    client = _client(_app(server), raise_server_exceptions=False)
    r = client.post("/api/v1/call/odd_424", json={})
    assert r.status_code == 500 and r.json()["error"] == "failed"
    monkeypatch.setattr(api, "capabilities", lambda mcp: 1 / 0)
    r = client.get("/api/v1/capabilities")
    assert (r.status_code, r.json()) == (500, {"error": "internal", "detail": "ZeroDivisionError"})


def test_arguments_in_the_query_string_and_other_methods_are_refused_in_json(tmp_path):
    server, _ = _server(tmp_path)
    client = _client(_app(server))
    r = client.post("/api/v1/call/search?limit=1", json={"query": "port"})
    assert (r.status_code, r.json()["error"]) == (400, "bad_request")
    for method in ("PUT", "DELETE", "PATCH", "OPTIONS"):
        r = client.request(method, "/api/v1/call/search")
        assert (r.status_code, r.json()["error"]) == (405, "method_not_allowed"), method
    assert client.head("/api/v1/call/search").status_code == 405


@pytest.mark.parametrize("wrap", ["offloading", "recording", "both"])
def test_each_tool_wrapper_hands_back_the_function_as_written(wrap):
    from mcp.server.fastmcp import FastMCP

    from mcm_engine.offload import offloading
    from mcm_engine.response_sizes import ResponseSizes

    mcp = FastMCP("wrapped")
    if wrap in ("offloading", "both"):
        offloading(mcp)
    if wrap in ("recording", "both"):
        ResponseSizes().recording(mcp)

    @mcp.tool()
    def inner(n: int) -> str:
        return f"inner {n}"

    @mcp.tool()
    def outer(n: int) -> str:
        return "outer " + inner(n)

    assert not inspect.iscoroutinefunction(inner) and inner(2) == "inner 2"
    assert _mcp_text(asyncio.run(mcp.call_tool("outer", {"n": 3}))) == "outer inner 3"


def test_the_library_internals_the_api_leans_on_are_still_there(tmp_path):
    """The API has no registration of its own: it reads FastMCP's. If the library moves one of these, say which."""
    import inspect as _inspect

    from mcp.server.fastmcp.tools.base import Tool
    from mcp.server.transport_security import TransportSecurityMiddleware

    server, _ = _server(tmp_path)
    mcp = server.mcp
    why = "mcm_engine.api needs {} of the mcp library ({}); it moved, so the native API cannot {}"
    manager = getattr(mcp, "_tool_manager", None)
    assert manager is not None, why.format("FastMCP._tool_manager", "private", "find any capability")
    for name, use in (("list_tools", "list capabilities"), ("get_tool", "look one up")):
        assert callable(getattr(manager, name, None)), why.format(f"ToolManager.{name}", "private", use)
    tool = manager.get_tool("search")
    assert isinstance(tool, Tool) and manager.get_tool("no_such_tool") is None, \
        why.format("ToolManager.get_tool returning None for an unknown name", "private", "answer 404")
    assert isinstance(getattr(tool, "parameters", None), dict) and "properties" in tool.parameters, \
        why.format("Tool.parameters", "the JSON Schema", "publish schemas or refuse unknown arguments")
    meta = getattr(tool, "fn_metadata", None)
    assert hasattr(meta, "arg_model") and callable(getattr(meta, "pre_parse_json", None)), \
        why.format("Tool.fn_metadata.arg_model and .pre_parse_json", "private", "tell bad arguments (422) from a failure")
    assert list(_inspect.signature(Tool.run).parameters)[:3] == ["self", "arguments", "context"], \
        why.format("Tool.run(arguments, context)", "internal", "run a capability")
    with pytest.raises(ToolError) as caught:
        asyncio.run(Tool.from_function(lambda: 1 / 0, name="boom").run({}))
    assert isinstance(caught.value.__cause__, ZeroDivisionError), \
        why.format("ToolError.__cause__ carrying the tool's own exception", "internal", "tell refused (403) from failed")
    assert hasattr(mcp.settings, "transport_security"), \
        why.format("FastMCP.settings.transport_security", "public setting", "apply the MCP host check")
    check = _inspect.signature(TransportSecurityMiddleware.validate_request)
    assert list(check.parameters) == ["self", "request", "is_post"] and _inspect.iscoroutinefunction(
        TransportSecurityMiddleware.validate_request), \
        why.format("TransportSecurityMiddleware.validate_request(request, is_post)", "internal", "apply the MCP host check")
    assert callable(getattr(mcp, "get_context", None)) and callable(getattr(mcp, "tool", None)), \
        why.format("FastMCP.get_context and FastMCP.tool", "public", "pass a context or wrap registration (offload, sizes)")
