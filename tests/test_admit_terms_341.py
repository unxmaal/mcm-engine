"""hook-fit hands admission the working directory each call ran in (#341)."""
from __future__ import annotations

import json
import sys

from mcm_engine.eval import fit

from .test_hook_fit_339 import ask, line, write
from .test_hook_lesson_labels_336 import lesson, res, use
from .test_hook_prepared_297 import binary, needs_go  # noqa: F401

TITLE = "ledger-kit: release tags are cut from main only"
COMMAND = "rm -rf build; python3 /opt/tools/ledger-kit.py"

RECORDING_HOOK = r'''
import json, sys
ev = json.loads(sys.stdin.read())
open(sys.argv[1], "a").write(json.dumps([p.get("cwd") for p in ev["points"]]) + "\n")
print(json.dumps({"results": [{"lookup_failed": ""} for _ in ev["points"]]}))
'''


def _session(tmp_path, cwds):
    records = [ask("tidy the build directory")]
    for i, cwd in enumerate(cwds):
        call = use(f"t{i}", "Bash", command=COMMAND)
        if cwd is not None:
            call["cwd"] = cwd
        records += [call, lesson(f"t{i}", line("rule", 92, TITLE)), res(f"t{i}")]
    path = tmp_path / "s.jsonl"
    write(path, records)
    labels = [{"session": "s", "tool_use_id": f"t{i}", "entry": "rule:92", "labels": ["not_applicable"] * 2}
              for i in range(len(cwds))]
    return path, labels


def test_a_point_carries_the_working_directory_of_its_call(tmp_path):
    path, labels = _session(tmp_path, ["/work/acme/ledger-kit", None, 7])
    assert [p["cwd"] for p in fit.points([path], labels)] == ["/work/acme/ledger-kit", "", ""]


def test_the_hook_is_given_each_points_working_directory(tmp_path):
    path, labels = _session(tmp_path, ["/work/acme/ledger-kit", None])
    script, seen = tmp_path / "hook.py", tmp_path / "seen.jsonl"
    script.write_text(RECORDING_HOOK, encoding="utf-8")
    fit.replay(fit.points([path], labels), [sys.executable, str(script), str(seen)])
    assert [json.loads(x) for x in seen.read_text().splitlines()] == [["/work/acme/ledger-kit", ""]]


@needs_go
def test_the_real_hook_scopes_a_window_by_where_its_call_ran(binary, tmp_path):  # noqa: F811
    path, labels = _session(tmp_path, [None, "/work/acme/ledger-kit"])
    elsewhere, inside = fit.replay(fit.points([path], labels), [str(binary)])
    assert elsewhere["open"]["admitted"], "the control: with no working directory the project's name is a term"
    assert not inside["open"]["admitted"] and inside["open"]["terms"] == []
    rep = fit.report([elsewhere, inside])
    assert rep["open"]["not_applicable"]["silent"] == 1 and rep["open"]["not_applicable"]["windows"] == 2
