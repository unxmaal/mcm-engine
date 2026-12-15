"""hook-fit: what the prepared hook's admission would do at the calls two readers already labelled (#339)."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from mcm_engine import cli, hookbin
from mcm_engine.eval import fit

from .test_hook_lesson_labels_336 import HEAD, lesson, res, use
from .test_hook_prepared_297 import _project, binary, needs_go, store  # noqa: F401

FAKE_HOOK = r'''
import json, sys
ev = json.loads(sys.stdin.read())
assert sys.argv[-1] == "x-fit"
cuts = [p["upto"] for p in ev["points"]]
assert cuts == sorted(cuts), "one pass needs the cuts in order"
out = []
for p in ev["points"]:
    title = p["entry"]["title"]
    r = {"admissible": p["tool_name"] != "Read", "queries": ["q"], "candidates": 3, "set": 4, "shown": [],
         "admitted": False, "path": "", "score": 0.0, "rank": 0, "why": {}, "stands": False, "by_kind": False,
         "terms": [], "source": "line", "lookup_failed": "", "lookup_full": "PAGE" in title}
    if "DEADSTORE" in title:
        r["lookup_failed"] = "store"
    if "INSTORE" in title:
        r["source"] = "store"
    if "HELD" in title:
        r["source"], r["set"] = "candidates", 3
    if r["admissible"] and "KIND" in title:
        r.update(admitted=True, path="kind", score=2.5, rank=1, by_kind=True,
                 terms=[{"term": "dockerfile", "from": "kind", "where": "title", "generic": False},
                        {"term": "build", "from": "action", "where": "body", "generic": True}])
    if r["admissible"] and "STAND" in title:
        r.update(admitted=True, path="stand-out", score=4.0, rank=1, stands=True,
                 terms=[{"term": "build", "from": "action", "where": "title", "generic": True}])
    if r["admitted"] and r["source"] == "candidates":
        r["shown"] = [{"key": "rule:1", "title": title}]
    elif "OTHER" in title:
        r["shown"] = [{"key": "rule:99", "title": "something else"}]
    r["open"] = {k: r[k] for k in ("admitted", "path", "score", "rank", "why", "stands", "by_kind", "terms", "shown")}
    if not r["admissible"] and "KIND" in title:
        r["open"].update(admitted=True, path="kind", score=2.5, rank=1, by_kind=True,
                         terms=[{"term": "dockerfile", "from": "kind", "where": "title", "generic": False}])
    out.append(r)
print(json.dumps({"results": out}))
'''


@pytest.fixture
def fake_hook(tmp_path):
    script = tmp_path / "fake_hook.py"
    script.write_text(FAKE_HOOK, encoding="utf-8")
    return [sys.executable, str(script)]


def ask(text):
    return {"type": "user", "message": {"content": text}}


def line(kind, num, title, fix=""):
    tail = f" | Fix: {fix}" if fix else ""
    return f"- {kind.upper()} #{num}: {title}{tail} (get_entry('{kind}', {num}))"


def write(path, records):
    lines = [json.dumps(r) for r in records]
    path.write_text("".join(x + "\n" for x in lines), encoding="utf-8", newline="\n")
    return [len((x + "\n").encode("utf-8")) for x in lines]


WINDOWS = [
    ("t1", "Bash", {"command": "docker build ."}, "rule:1", "HELD KIND one", ["not_applicable", "not_applicable"]),
    ("t2", "Bash", {"command": "docker build ."}, "rule:2", "STAND two", ["not_applicable", "not_applicable"]),
    ("t3", "Bash", {"command": "git push"}, "rule:3", "INSTORE quiet OTHER three", ["not_applicable", "not_applicable"]),
    ("t4", "Read", {"file_path": "/p/a"}, "negative:4", "KIND four", ["not_applicable", "not_applicable"]),
    ("t5", "Bash", {"command": "git push"}, "rule:5", "quiet five", ["not_applicable", "not_applicable"]),
    ("t6", "Bash", {"command": "docker build ."}, "rule:6", "HELD KIND six", ["followed", "followed"]),
    ("t7", "Bash", {"command": "git push"}, "rule:7", "quiet seven", ["followed", "followed"]),
    ("t8", "Bash", {"command": "docker build ."}, "rule:8", "KIND eight", ["followed", "not_applicable"]),
]


def session(tmp_path, windows=WINDOWS, name="s"):
    records = [ask("build the image")]
    for tid, tool, inp, entry, title, _ in windows:
        kind, num = entry.split(":")
        records += [use(tid, tool, **inp), lesson(tid, line(kind, num, title, "do it right")), res(tid)]
    path = tmp_path / f"{name}.jsonl"
    sizes = write(path, records)
    labels = [{"session": name, "tool_use_id": tid, "entry": entry, "labels": pair}
              for tid, _, _, entry, _, pair in windows]
    return path, labels, sizes


def test_a_point_is_the_hooked_call_cut_where_the_hook_last_ran_with_the_entry_shown(tmp_path):
    path, labels, sizes = session(tmp_path)
    labels.append({"session": "s", "tool_use_id": "gone", "entry": "rule:1", "labels": ["followed", "followed"]})
    labels.append({"session": "elsewhere", "tool_use_id": "t1", "entry": "rule:1", "labels": ["followed", "followed"]})
    pts = fit.points([path], labels)
    assert len(pts) == len(labels)
    first, second = pts[0], pts[1]
    assert (first["tool_name"], first["tool_input"]) == ("Bash", {"command": "docker build ."})
    assert first["title"] == "HELD KIND one" and first["fix"] == "do it right" and first["transcript"] == str(path)
    assert first["upto"] == sizes[0] and first["last"] is None, "before the first call only the ask has been seen"
    assert second["upto"] == sum(sizes[:4]), "the cut is the end of the last result before the call"
    assert second["last"] == {"tool_name": "Bash", "tool_input": {"command": "docker build ."}}
    assert [p.get("missing") for p in pts[-2:]] == ["window", "window"]
    assert all("missing" not in p for p in pts[:-2])


def test_the_shares_and_their_denominators(tmp_path, fake_hook):
    path, labels, _ = session(tmp_path)
    rep = fit.report(fit.replay(fit.points([path], labels), fake_hook))
    assert rep["labels"] == 8 and rep["replayed"] == 8 and rep["disagreed"] == 1
    assert rep["answers"] == {"followed": 2, "ignored": 0, "not_applicable": 5, "cannot_tell": 0}
    na = rep["not_applicable"]
    assert (na["windows"], na["silent"], na["admitted"]) == (5, 3, 2) and na["share"] == pytest.approx(0.6)
    assert na["not_admissible"] == 1 and na["turned_down"] == 2
    assert na["by_path"] == {"kind": 1, "stand-out": 1}
    assert na["by_source"] == {"candidates": {"windows": 1, "admitted": 1}, "store": {"windows": 1, "admitted": 0},
                               "line": {"windows": 3, "admitted": 1}}
    assert na["by_term"] == [{"from": "action", "term": "build", "windows": 2, "generic": True},
                             {"from": "kind", "term": "dockerfile", "windows": 1, "generic": False}]
    assert na["end_to_end"] == {"same": 1, "other": 1, "nothing": 3}
    kept = rep["followed"]
    assert (kept["windows"], kept["kept"]) == (2, 1) and kept["share"] == pytest.approx(0.5)
    assert rep["sources"] == {"candidates": 2, "store": 1, "line": 5}
    text = fit.format_report(rep)
    assert "3 of 5 (60%)" in text and "1 of 2 (50%)" in text and "kind 1" in text and "stand-out 1" in text
    assert "built from its lesson line" in text and "action build" in text


def test_the_same_shares_with_the_gate_on_which_calls_count_set_aside(tmp_path, fake_hook):
    path, labels, _ = session(tmp_path)
    rep = fit.report(fit.replay(fit.points([path], labels), fake_hook))
    wide = rep["open"]
    na = wide["not_applicable"]
    assert (na["windows"], na["silent"], na["admitted"]) == (5, 2, 3) and na["share"] == pytest.approx(0.4)
    assert na["by_path"] == {"kind": 2, "stand-out": 1}
    assert na["by_source"]["line"] == {"windows": 3, "admitted": 2}
    assert na["by_term"][0] == {"from": "action", "term": "build", "windows": 2, "generic": True}
    assert na["by_term"][1] == {"from": "kind", "term": "dockerfile", "windows": 2, "generic": False}
    assert wide["followed"] == {"windows": 2, "kept": 1, "share": 0.5}
    text = fit.format_report(rep)
    assert "gate set aside" in text and "2 of 5 (40%)" in text and "kind 2, stand-out 1" in text
    none = fit.report([])["open"]
    assert none["not_applicable"]["share"] is None and none["followed"]["share"] is None


def test_a_rate_over_nothing_is_unavailable(tmp_path, fake_hook):
    path, labels, _ = session(tmp_path, WINDOWS[:5])
    rep = fit.report(fit.replay(fit.points([path], labels), fake_hook))
    assert rep["followed"] == {"windows": 0, "kept": 0, "share": None, "end_to_end_same": 0}
    assert "followed, admission keeps the entry: unavailable (no such window)" in fit.format_report(rep)
    empty = fit.report([])
    assert empty["not_applicable"]["share"] is None and "unavailable" in fit.format_report(empty)


def test_a_label_with_no_window_or_a_hook_that_does_not_answer_is_counted_not_scored(tmp_path, fake_hook):
    path, labels, _ = session(tmp_path)
    labels.append({"session": "s", "tool_use_id": "gone", "entry": "rule:1", "labels": ["not_applicable"] * 2})
    rep = fit.report(fit.replay(fit.points([path], labels), fake_hook))
    assert rep["labels"] == 9 and rep["replayed"] == 8 and rep["not_replayed"] == {"window": 1, "hook": 0, "store": 0}
    assert rep["not_applicable"]["windows"] == 5
    dead = fit.report(fit.replay(fit.points([path], labels), [sys.executable, "-c", "print('no')"]))
    assert dead["replayed"] == 0 and dead["not_replayed"] == {"window": 1, "hook": 8, "store": 0}
    assert "8 got no answer from the hook" in fit.format_report(dead)


def test_a_window_whose_store_lookup_failed_is_counted_not_scored_as_absent(tmp_path, fake_hook):
    extra = [("t9", "Bash", {"command": "git push"}, "rule:9", "DEADSTORE nine", ["not_applicable"] * 2),
             ("t10", "Bash", {"command": "git push"}, "rule:10", "PAGE ten", ["not_applicable"] * 2)]
    path, labels, _ = session(tmp_path, WINDOWS + extra)
    rows = fit.replay(fit.points([path], labels), fake_hook)
    assert rows[8]["missing"] == "store" and "missing" not in rows[9]
    rep = fit.report(rows)
    assert rep["replayed"] == 9 and rep["not_replayed"] == {"window": 0, "hook": 0, "store": 1}
    assert rep["not_applicable"]["windows"] == 6 and rep["sources"]["line"] == 6 and rep["line_page_full"] == 1
    text = fit.format_report(rep)
    assert "1 could not be looked up in the store" in text
    assert "for 1 of them the lookup filled its page" in text


REAL_KEYS = {"admissible", "queries", "candidates", "source", "set", "lookup_failed", "lookup_full", "open",
             "shown", "admitted", "path", "score", "rank", "why", "stands", "by_kind", "terms"}


def test_the_stand_in_hook_answers_with_the_keys_the_report_reads(tmp_path, fake_hook):
    path, labels, _ = session(tmp_path)
    pts = fit.points([path], labels)
    for row, pt in zip(fit.replay(pts, fake_hook), pts):
        assert set(row) - set(pt) == REAL_KEYS


@needs_go
def test_the_real_hook_answers_with_the_keys_and_values_the_report_reads(binary, store, tmp_path):  # noqa: F811
    from mcm_engine.hooks.mcp_http import call_tools

    docker = "Every Dockerfile sets USER 65532 before CMD"
    call_tools(store, [("add_rule", {"title": docker, "keywords": "Dockerfile, docker, image",
                                     "content": "A Dockerfile that ends as root fails the scan. Fix: add USER 65532."})],
               timeout=30)
    root = _project(tmp_path, "proj")
    records = [ask("tidy the uploader")]
    calls = [("w1", "Bash", {"command": "terraform apply -auto-approve"}), ("w2", "Write", {
        "file_path": (root / "Dockerfile").as_posix(), "content": "FROM scratch\n"}), ("w3", "Read", {"file_path": "/p/a"})]
    for tid, tool, inp in calls:
        records += [use(tid, tool, **inp), lesson(tid, line("rule", 1, docker)), res(tid)]
    path = tmp_path / "s.jsonl"
    write(path, records)
    labels = [{"session": "s", "tool_use_id": tid, "entry": "rule:1", "labels": ["not_applicable"] * 2} for tid, _, _ in calls]
    pts = fit.points([path], labels)
    rows = fit.replay(pts, [str(binary)], kb_url=store)
    for row, pt in zip(rows, pts):
        assert set(row) - set(pt) == REAL_KEYS
        assert set(row["open"]) == {"shown", "admitted", "path", "score", "rank", "why", "stands", "by_kind", "terms"}
        assert row["source"] in fit.SOURCES and row["path"] in ("", *fit.PATHS) and row["lookup_failed"] == ""
        for t in row["terms"] + row["open"]["terms"]:
            assert set(t) == {"term", "from", "where", "generic"}
    assert "terraform" not in rows[0]["queries"] and "terraform" in rows[1]["queries"], \
        "the call whose result came last is in play when the next one is prepared for"
    assert rows[1]["admitted"] and not rows[2]["admissible"] and rows[2]["open"]["admitted"] is not None
    rep = fit.report(rows)
    assert sum(rep["sources"].values()) == rep["replayed"] == 3
    dead = fit.replay(pts, [str(binary)], kb_url="http://127.0.0.1:1/mcp")
    assert [r.get("missing") for r in dead] == ["store"] * 3, "a store that does not answer is not an empty store"


def run(argv, monkeypatch, capsys):
    monkeypatch.setattr("sys.argv", ["mcm-engine", "hook-fit"] + [str(a) for a in argv])
    with pytest.raises(SystemExit) as e:
        cli.main()
    return e.value.code, capsys.readouterr().out


def test_cli_prints_the_same_report_each_time_and_writes_rows(tmp_path, monkeypatch, capsys, fake_hook):
    d = tmp_path / "proj"
    d.mkdir()
    _, labels, _ = session(d)
    lab = tmp_path / "labels.jsonl"
    lab.write_text("".join(json.dumps(r) + "\n" for r in labels), encoding="utf-8", newline="\n")
    cmd = " ".join(f'"{p}"' for p in fake_hook)
    out = tmp_path / "out"
    code, first = run([d, "--labels", lab, "--hook-cmd", cmd, "--out", out], monkeypatch, capsys)
    assert code == 0 and "3 of 5 (60%)" in first
    assert "no store: every entry is built from its lesson line" in first
    rows = [json.loads(x) for x in (out / "rows.jsonl").read_text(encoding="utf-8").split("\n") if x.strip()]
    assert [r["tool_use_id"] for r in rows] == [w[0] for w in WINDOWS]
    assert rows[0]["admitted"] and rows[0]["path"] == "kind" and rows[0]["labels"] == ["not_applicable"] * 2
    assert rows[0]["terms"][0]["term"] == "dockerfile" and rows[0]["tool_input"] == {"command": "docker build ."}
    assert json.loads((out / "report.json").read_text(encoding="utf-8"))["not_applicable"]["silent"] == 3
    code, again = run([d, "--labels", lab, "--hook-cmd", cmd], monkeypatch, capsys)
    assert again == first
    code, raw = run([d, "--labels", lab, "--hook-cmd", cmd, "--json"], monkeypatch, capsys)
    assert code == 0 and json.loads(raw)["not_applicable"]["share"] == pytest.approx(0.6)
    code, served = run([d, "--labels", lab, "--hook-cmd", cmd, "--store", "http://127.0.0.1:1/mcp", "--json"],
                       monkeypatch, capsys)
    assert json.loads(served)["store"] == "http://127.0.0.1:1/mcp" and json.loads(raw)["store"] == ""
    assert run([d, "--labels", tmp_path / "none.jsonl", "--hook-cmd", cmd], monkeypatch, capsys)[0] == 2
    assert run([d, "--labels", lab], monkeypatch, capsys)[0] == 2


def test_no_installed_hook_runs_a_debug_command():
    for prepared in (False, True):
        snippet = json.dumps(hookbin.settings_snippet(Path("/opt/mcm-hook"), prepared=prepared))
        assert " x-" not in snippet and "x-fit" not in snippet


@needs_go
def test_with_the_real_hook_an_entry_that_fits_is_admitted_and_one_that_does_not_is_silent(binary, store, tmp_path):  # noqa: F811
    from mcm_engine.hooks.mcp_http import call_tools

    docker = "Every Dockerfile sets USER 65532 before CMD"
    uv = "Use uv for all Python invocations"
    call_tools(store, [("add_rule", {"title": docker, "keywords": "Dockerfile, docker, image, container",
                                     "content": "A Dockerfile that ends as root fails the scan. Fix: add USER 65532."}),
                       ("add_rule", {"title": uv, "keywords": "python, uv, tooling",
                                     "content": "Never call bare python. Fix: uv run."})], timeout=30)
    root = _project(tmp_path, "proj")
    target = {"file_path": (root / "Dockerfile").as_posix(), "content": "FROM scratch\n"}
    records = [ask("Write a Dockerfile for the uploader")]
    shown = [("w1", "rule", 1, docker), ("w2", "rule", 2, uv), ("w3", "negative", 9, "ran apt-get without a pin and the layer drifted")]
    for tid, kind, num, title in shown:
        records += [use(tid, "Write", **target), lesson(tid, line(kind, num, title)), res(tid)]
    path = tmp_path / "s.jsonl"
    write(path, records)
    labels = [{"session": "s", "tool_use_id": "w1", "entry": "rule:1", "labels": ["followed", "followed"]},
              {"session": "s", "tool_use_id": "w2", "entry": "rule:2", "labels": ["not_applicable"] * 2},
              {"session": "s", "tool_use_id": "w3", "entry": "negative:9", "labels": ["not_applicable"] * 2}]
    rows = fit.replay(fit.points([path], labels), [str(binary)], kb_url=store)
    fits, unfit, absent = rows
    assert fits["admitted"] and fits["source"] == "candidates" and fits["shown"][0]["title"].startswith(docker)
    assert any(t["term"] == "dockerfile" for t in fits["terms"])
    assert not unfit["admitted"] and unfit["source"] == "store" and unfit["score"] < fits["score"]
    assert not absent["admitted"] and absent["source"] == "line"
    rep = fit.report(rows)
    assert rep["followed"]["kept"] == 1 and rep["not_applicable"]["silent"] == 2 and rep["not_applicable"]["share"] == 1.0
    assert rep["sources"] == {"candidates": 1, "store": 1, "line": 1}
    assert rep["not_applicable"]["end_to_end"] == {"same": 0, "other": 2, "nothing": 0}
    assert fit.report(fit.replay(fit.points([path], labels), [str(binary)], kb_url=store)) == rep
