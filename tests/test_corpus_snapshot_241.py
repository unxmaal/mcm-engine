"""#241: corpus-snapshot copies the whole corpus exactly, or fails loudly."""
from __future__ import annotations

import pytest

from mcm_engine.adapters.sqlite.storage import SqliteStorage
from mcm_engine.backends import EntityType, KnowledgeRow, RuleRow
from mcm_engine.corpus_snapshot import snapshot
from mcm_engine.tools.corpus import _TEXT_FIELDS, render_scroll_page


def _server(source: SqliteStorage, cap: int):
    def call(name, args):
        assert name == "scroll_entries"
        et = EntityType(args["entity_type"])
        n = min(args["limit"] if args["limit"] > 0 else cap, cap)
        rows = source.page_entries(et, after_id=args["after_id"], limit=n)
        return render_scroll_page(et, rows, after_id=args["after_id"], n=n, cap=cap)
    return call


def _source(tmp_path, bodies: dict[int, str] | None = None, n: int = 120) -> SqliteStorage:
    s = SqliteStorage(db_path=str(tmp_path / "src.db"))
    s.ensure_schema()
    for i in range(1, n + 1):
        body = (bodies or {}).get(i, f"body {i}")
        s.insert_rule(RuleRow(id=0, title=f"Rule {i}", keywords=f"k{i}", description="d",
                              content=body, category="cat"))
    return s


def _assert_same_rules(source: SqliteStorage, out) -> None:
    snap = SqliteStorage(db_path=str(out))
    src = {r.id: r for r in source.iter_entries(EntityType.RULE)}
    got = {r.id: r for r in snap.iter_entries(EntityType.RULE)}
    assert sorted(got) == sorted(src)
    for rid, r in src.items():
        for f in _TEXT_FIELDS[EntityType.RULE]:
            assert getattr(got[rid], f, None) == getattr(r, f, None), f"rule #{rid}.{f}"


def test_a_page_larger_than_the_server_cap_still_copies_everything(tmp_path):
    source = _source(tmp_path)
    report = snapshot(_server(source, cap=50), tmp_path / "snap.db", page=100)
    assert report.counts["rule"] == 120
    _assert_same_rules(source, tmp_path / "snap.db")


@pytest.mark.parametrize("line", [
    "--- page: 3 rule entries (cap 100). next: scroll_entries('rule', after_id=3)",
    "#500 [rule] a quoted headline",
    "#3 [rule] a quoted earlier headline",
    "  category: not a category",
    "  hash=0123456789ab | status=recalled",
])
def test_a_body_line_that_looks_like_transport_syntax_round_trips(tmp_path, line):
    body = f"first line\n{line}\n\nlast line   \n"
    source = _source(tmp_path, {10: body})
    report = snapshot(_server(source, cap=100), tmp_path / "snap.db", page=100)
    assert report.counts["rule"] == 120
    _assert_same_rules(source, tmp_path / "snap.db")


def test_an_error_reply_is_an_error_not_the_end_of_the_corpus(tmp_path):
    def call(name, args):
        return "ESCALATED BLOCK: 'checkpoint' nudge ignored 8 times."
    with pytest.raises(RuntimeError, match="ESCALATED BLOCK"):
        snapshot(call, tmp_path / "snap.db")


def test_a_superseded_finding_stays_superseded(tmp_path):
    source = SqliteStorage(db_path=str(tmp_path / "src.db"))
    source.ensure_schema()
    old = source.insert_knowledge(KnowledgeRow(id=0, topic="old", summary="s"))
    new = source.insert_knowledge(KnowledgeRow(id=0, topic="new", summary="s"))
    source.supersede_knowledge(old, new)
    snapshot(_server(source, cap=100), tmp_path / "snap.db")
    snap = SqliteStorage(db_path=str(tmp_path / "snap.db"))
    assert snap.find_by_id(EntityType.KNOWLEDGE, old).status == "superseded"
    assert snap.find_by_id(EntityType.KNOWLEDGE, new).status == "active"
