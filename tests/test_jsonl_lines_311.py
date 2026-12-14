"""#311: a JSON-lines record that holds a Unicode line separator is read as one record."""
from __future__ import annotations

import ast
import json
from pathlib import Path

import pytest

from mcm_engine import jsonl

REPO = Path(__file__).resolve().parents[1]
ODD = "a b c\x0bd\x0ce\x1cf\x1dg\x1eh\x85i"
PARSERS = {"loads", "_parse_stdout"}


def _dump(*records) -> str:
    return "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records)


def _write(path: Path, *records) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(_dump(*records).encode("utf-8"))
    return path


@pytest.mark.parametrize("ch", list("  \x0b\x0c\x1c\x1d\x1e\x85"))
def test_split_keeps_a_record_whole_for_each_character_python_calls_a_line_break(ch):
    text = _dump({"k": f"x{ch}y"}, {"k": 2})
    assert [json.loads(l) for l in jsonl.lines(text)] == [{"k": f"x{ch}y"}, {"k": 2}]
    assert len(text.splitlines()) == (3 if ch in "\u2028\u2029\x85" else 2)


def test_split_drops_blank_lines_and_carriage_returns_and_takes_a_last_line_with_no_newline():
    assert jsonl.lines('{"a": 1}\r\n\r\n  \n{"b": 2}') == ['{"a": 1}', '{"b": 2}']
    assert jsonl.lines("") == []


def test_no_function_that_parses_json_per_line_splits_with_splitlines():
    bad = []
    for path in sorted((REPO / "src").rglob("*.py")):
        for fn in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            calls = {n.func.attr if isinstance(n.func, ast.Attribute) else getattr(n.func, "id", "")
                     for n in ast.walk(fn) if isinstance(n, ast.Call)}
            if "splitlines" in calls and calls & PARSERS:
                bad.append(f"{path.relative_to(REPO)}:{fn.lineno} {fn.name}")
    assert not bad, bad


def _tool_use(tid="toolu_1", name="Bash", **inp):
    return {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": tid, "name": name, "input": inp}]}}


def test_trace_transcript_reads_the_record(tmp_path):
    from mcm_engine.eval.trace_transcript import load_transcript
    path = _write(tmp_path / "t.jsonl", _tool_use(command=f"echo {ODD}"), _tool_use("toolu_2", command="ls"))
    assert [e.tool for e in load_transcript(path)] == ["Bash", "Bash"]


def test_replay_extract_reads_the_record(tmp_path):
    from mcm_engine.replay_queries import extract
    path = _write(tmp_path / "t.jsonl", _tool_use(name="mcp__mcm-engine__search", query=ODD))
    (q,) = extract([path]).queries
    assert q.args["query"] == ODD


def test_click_labels_load_reads_the_record(tmp_path):
    from mcm_engine.eval import click_labels
    path = _write(tmp_path / "l.jsonl", {"query": ODD, "scope": "", "clicked": [["rule", 1]]})
    (lab,) = click_labels.load(path)
    assert lab.query == ODD


def test_paired_stream_rows_and_hook_events_read_the_record(tmp_path):
    from mcm_engine.eval import paired
    out = paired.read_stream(_dump(_tool_use(command=ODD), _tool_use("toolu_2", command="x")))
    assert out["tool_calls"] == 2
    rows = paired._load_rows(_write(tmp_path / "rows.jsonl", {"task": ODD, "arm": "A", "rep": 0}))
    assert list(rows) == [(ODD, "A", 0)]
    _write(tmp_path / ".claude" / "mcp-enforcement-events.jsonl", {"action": "lessons", "query": ODD},
           {"action": "gate"})
    assert sum(paired._hook_events(tmp_path).values()) == 2


def test_paired_grade_reads_a_verdict_that_holds_a_separator(tmp_path):
    from mcm_engine.eval import paired
    check = tmp_path / "check.py"
    check.write_text("import json, sys\nsys.stdout.reconfigure(encoding='utf-8')\n"
                     "print('noise')\nprint(json.dumps({'success': True, 'why': 'a\\u2028b'}, ensure_ascii=False))\n",
                     encoding="utf-8")
    assert paired.grade(paired.Task(id="t", prompt="", check=check), tmp_path)["success"] is True


def test_hook_event_summaries_read_the_record(tmp_path):
    from mcm_engine.hooks import lessons, terms
    log = _write(tmp_path / "e.jsonl", {"action": "lessons", "status": "hit", "ms": 3, "ts": 5, "query": ODD},
                 {"action": terms.ACTIONS[0], "status": "x", "ts": 5, "query": ODD})
    assert lessons.summarize_events(log)["total"] == 1
    assert terms.summarize_events(log)[terms.ACTIONS[0]]["n"] == 1


def test_adjudicate_reads_the_record():
    from mcm_engine.ingest.adjudicate import _parse_jsonl
    assert _parse_jsonl(_dump({"id": 1, "why": ODD}, {"id": 2})) == [{"id": 1, "why": ODD}, {"id": 2}]
