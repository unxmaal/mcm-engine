"""#168: a search followed by get_entry on a hit it showed is a relevance label."""
from __future__ import annotations

import io
import json

from mcm_engine.eval.click_labels import Label, dump, load, mine

S = "mcp__mcm-engine__search"
G = "mcp__mcm-engine__get_entry"


def _use(tid, name, **inp):
    return {"type": "assistant", "sessionId": "sess", "timestamp": "2026-12-01T00:00:00Z",
            "message": {"content": [{"type": "tool_use", "id": tid, "name": name, "input": inp}]}}


def _res(tid, text):
    return {"type": "user", "message": {"content": [
        {"type": "tool_result", "tool_use_id": tid, "content": [{"type": "text", "text": text}]}]}}


def _write(tmp_path, records, name="s.jsonl"):
    p = tmp_path / name
    p.write_text("\n".join(json.dumps(r) for r in records) + "\nnot json\n")
    return p


HITS = ("[KNOWLEDGE/FINDING #26] FastMCP state: body mentions [RULE #999] inline\n"
        "  Tags: x\n\n[RULE #118] FastMCP runs sync tools (mcm-engine)\n  see RULE #7\n\n"
        "[RULE #724] healthz liveness (mcm-engine)")


def test_a_fetch_of_a_shown_hit_labels_the_search(tmp_path):
    p = _write(tmp_path, [
        _use("a", S, query="FastMCP loop", scope="rules"), _res("a", HITS),
        _use("b", G, entity_type="rule", entry_id=724), _res("b", "body"),
    ])
    assert mine([p]) == [Label(query="FastMCP loop", scope="rules", clicked=(("rule", 724),),
                               session="sess", ts="2026-12-01T00:00:00Z")]


def test_an_id_the_search_did_not_list_is_no_label(tmp_path):
    p = _write(tmp_path, [
        _use("a", S, query="FastMCP"), _res("a", HITS),
        _use("b", G, entity_type="rule", entry_id=999), _res("b", "x"),   # only inside a body
        _use("c", G, entity_type="rule", entry_id=7), _res("c", "x"),
        _use("d", G, entity_type="error", entry_id=724), _res("d", "x"),  # wrong kind
    ])
    assert mine([p]) == []


def test_the_click_goes_to_the_latest_search_that_showed_it(tmp_path):
    p = _write(tmp_path, [
        _use("a", S, query="first"), _res("a", HITS),
        _use("b", S, query="second"), _res("b", HITS),
        _use("c", S, query="third"), _res("c", "[RULE #5] other"),
        _use("d", G, entry_type="knowledge", entry_id=26), _res("d", "x"),
        _use("e", G, type="rule", id=118), _res("e", "x"),
    ])
    got = mine([p])
    assert [(l.query, l.clicked) for l in got] == [
        ("second", (("knowledge", 26), ("rule", 118)))]


def test_a_search_more_than_five_lookups_back_is_not_credited(tmp_path):
    recs = [_use("a", S, query="old"), _res("a", HITS)]
    for i in range(5):
        recs += [_use(f"n{i}", S, query=f"q{i}"), _res(f"n{i}", "[RULE #5] other")]
    recs += [_use("g", G, entity_type="rule", entry_id=724), _res("g", "x")]
    assert mine([_write(tmp_path, recs)]) == []


def test_the_same_label_in_two_files_counts_once_and_bad_files_are_skipped(tmp_path):
    recs = [_use("a", S, query="FastMCP"), _res("a", HITS),
            _use("b", G, entity_type="rule", entry_id=724), _res("b", "x")]
    a, b = _write(tmp_path, recs, "a.jsonl"), _write(tmp_path, recs, "b.jsonl")
    assert len(mine([a, b, tmp_path / "missing.jsonl"])) == 1


def test_labels_round_trip_through_jsonl(tmp_path):
    labels = [Label("q", "all", (("rule", 1), ("error", 2)), "s", "t")]
    buf = io.StringIO()
    dump(labels, buf)
    f = tmp_path / "l.jsonl"
    f.write_text(buf.getvalue())
    assert load(f) == labels


def test_a_result_wrapped_in_json_is_read(tmp_path):
    wrapped = json.dumps({"result": HITS + "\n\n---\nCHECKPOINT: [RULE #5] not a hit"})
    p = _write(tmp_path, [
        _use("a", S, query="FastMCP"), _res("a", wrapped),
        _use("b", G, entity_type="rule", entry_id=118), _res("b", "x"),
        _use("c", G, entity_type="rule", entry_id=5), _res("c", "x"),
    ])
    assert [l.clicked for l in mine([p])] == [(("rule", 118),)]
