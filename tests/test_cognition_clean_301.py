"""#301 part C: `cognition clean` shows what it would remove, and with --yes removes that and nothing else."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from .test_cognition_report_301 import EVENTS, T, _cli, opp, said, scan
from .test_cognition_status_301 import LEDGER, SCAN, tree

STATE = ".claude/mcp-enforcement-state.json"
OTHER = [
    json.dumps({"ts": T, "action": "gate", "note": "kept whole é"}, ensure_ascii=False).encode("utf-8"),
    b'{"ts":1797300001.000000,"action":"lessons","status":"hit"}\r',
    b"not json at all",
    b'{"action": "recognition_cognition_lookalike", "n": 1}',
    b'  {"ts": 5, "action": "terms"}  ',
]
MINE = [json.dumps(r).encode("utf-8") for r in (
    opp("c1", 0, "skipped", "no_scan"), scan("c2", 5, "ok", 12, 1),
    said("c3", 9, "AAAA", "changed_basis", "basis_replaced", 100),
    {"ts": T + 20, "action": "cognition_feedback", "v": 1, "notice": "AAAA", "label": "stale"},
    {"action": "cognition_from_a_later_version", "v": 9})]


def project(tmp_path, lines, tail=b"\n") -> Path:
    root = (tmp_path / "p").resolve()
    (root / ".git").mkdir(parents=True)
    (root / SCAN).parent.mkdir(parents=True)
    (root / EVENTS).write_bytes(b"\n".join(lines) + tail)
    (root / SCAN).write_text(json.dumps({"version": 1, "candidates": []}), encoding="utf-8")
    (root / LEDGER).write_text(json.dumps({"version": 1, "dismissed": {}}), encoding="utf-8")
    (root / (LEDGER + ".lock")).write_bytes(b"")
    (root / STATE).write_text("{}", encoding="utf-8")
    (root / ".claude" / "settings.json").write_text("{}", encoding="utf-8")
    (root / ".claude" / "mcm-picture" / "s.json").write_text('{"version": 1}', encoding="utf-8")
    (root / ".claude" / "mcm-picture" / "s.cand.json").write_text("{}", encoding="utf-8")
    return root


def mixed():
    return [OTHER[0], MINE[0], MINE[1], OTHER[1], MINE[2], OTHER[2], MINE[3], OTHER[3], MINE[4], OTHER[4]]


def clean(root, *args):
    return _cli("clean", "--cwd", str(root), *args)


def test_the_preview_lists_what_would_go_and_changes_nothing(tmp_path):
    root = project(tmp_path, mixed())
    before = tree(root)
    p = clean(root)
    assert p.returncode == 0, p.stderr
    for name in (SCAN, LEDGER, LEDGER + ".lock"):
        assert str(root / name) in p.stdout
    assert "5 cognition events" in p.stdout and "--yes" in p.stdout and "nothing was removed" in p.stdout
    assert STATE not in p.stdout and "mcm-picture/s." not in p.stdout and "settings.json" not in p.stdout
    assert tree(root) == before


def test_yes_removes_the_listed_files_and_only_the_cognition_events(tmp_path):
    root = project(tmp_path, mixed())
    kept = {name: (root / name).read_bytes() for name in (STATE, ".claude/settings.json", ".claude/mcm-picture/s.json",
                                                          ".claude/mcm-picture/s.cand.json")}
    p = clean(root, "--yes")
    assert p.returncode == 0 and "removed" in p.stdout, p.stderr
    assert (root / EVENTS).read_bytes() == b"\n".join(OTHER) + b"\n"
    assert {name: (root / name).read_bytes() for name in kept} == kept
    assert sorted(x.relative_to(root).as_posix() for x in (root / ".claude").rglob("*")) == sorted([
        ".claude/mcm-picture", ".claude/mcm-picture/s.cand.json", ".claude/mcm-picture/s.json",
        EVENTS, STATE, ".claude/settings.json"])
    again = clean(root, "--yes")
    assert again.returncode == 0 and "nothing to remove" in again.stdout


@pytest.mark.parametrize("tail", [b"\n", b"", b"\n\n"])
def test_the_events_that_stay_are_byte_for_byte_what_they_were(tmp_path, tail):
    root = project(tmp_path, mixed(), tail=tail)
    assert clean(root, "--yes").returncode == 0
    assert (root / EVENTS).read_bytes() == b"\n".join(OTHER) + tail


def test_an_events_file_with_no_cognition_events_is_not_rewritten(tmp_path):
    root = project(tmp_path, OTHER)
    stamp = (root / EVENTS).stat().st_mtime_ns, (root / EVENTS).stat().st_ino
    p = clean(root, "--yes")
    assert p.returncode == 0 and "0 cognition events" in p.stdout
    assert ((root / EVENTS).stat().st_mtime_ns, (root / EVENTS).stat().st_ino) == stamp
    assert not (root / SCAN).exists() and not (root / LEDGER).exists()


def test_an_events_file_of_only_cognition_events_is_left_empty(tmp_path):
    root = project(tmp_path, MINE)
    assert clean(root, "--yes").returncode == 0
    assert (root / EVENTS).read_bytes() == b""


def test_a_project_with_nothing_to_clean_is_left_as_it_is(tmp_path):
    root = (tmp_path / "bare").resolve()
    (root / ".git").mkdir(parents=True)
    for args in ((), ("--yes",)):
        p = clean(root, *args)
        assert p.returncode == 0 and "nothing to remove" in p.stdout
    assert not (root / ".claude").exists()


def test_the_windows_lock_marker_is_listed_too(tmp_path):
    root = project(tmp_path, OTHER)
    held = root / (LEDGER + ".lock.held")
    held.write_bytes(b"")
    assert str(held) in clean(root).stdout
    assert clean(root, "--yes").returncode == 0 and not held.exists()
