"""Build the 4.1 fixture stores the #193 contract tests start from.

Run with the v4.1.0 code (a worktree of that tag), never with later code:

    uv run --extra postgres python tests/fixtures/make_store_4_1.py OUT.sqlite [POSTGRES_DSN]

Writes a SQLite store to OUT.sqlite and, with a DSN, seeds that (empty) database
the same way; dump it with ``pg_dump --inserts --no-owner --no-privileges`` and
drop the ``\\restrict`` lines. ``store_4_1.hashes.json`` holds ``entry_hash`` of every
entries row of both stores as that code read them.
"""
from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone

from mcm_engine.backends import (
    EntityType, ErrorRow, KnowledgeRow, NegativeRow, RelationRow, RuleRow,
)


def seed(s, counters) -> None:
    k1 = s.insert_knowledge(KnowledgeRow(
        id=0, topic="mahjong timer", summary="turn clock", detail="the body text",
        tags="mj,timer", kind="finding", project="p1", rationale="because",
        alternatives="a sand timer", references=[{"type": "file", "target": "x.py:1"}],
        source_classification="internal",
        valid_until=datetime(2031, 1, 2, 3, 4, 5, tzinfo=timezone.utc)))
    k2 = s.insert_knowledge(KnowledgeRow(id=0, topic="mahjong scoring", summary="old way",
                                         kind="decision"))
    k3 = s.insert_knowledge(KnowledgeRow(
        id=0, topic="claim about tiles", summary="tiles are 144", subject_keys=["tiles", "count"],
        governance_tags=["reviewed"], scope="team", provenance=[{"source": "doc", "at": "2026-01-01"}]))
    s.supersede_knowledge(k2, k1)
    s.set_pinned(EntityType.KNOWLEDGE, k1, True)
    n1 = s.insert_negative(NegativeRow(
        id=0, category="measurement", what_failed="counted sets", why_failed="zebra counts hide order",
        correct_approach="compare rankings", severity="high", project="p1"))
    n2 = s.insert_negative(NegativeRow(id=0, category="plain", what_failed="nothing else set"))
    s.set_pinned(EntityType.NEGATIVE, n2, True)
    e1 = s.insert_error(ErrorRow(
        id=0, pattern="database is locked", context="wal checkpoint",
        root_cause="giraffe contention", fix="retry once", tags="sqlite", project="p1"))
    e2 = s.insert_error(ErrorRow(id=0, pattern="bare error"))
    r1 = s.insert_rule(RuleRow(
        id=0, title="Nudge deadlock fix", keywords="nudge,deadlock", content="# body\ntext",
        description="desc", category="okapi", file_path="rules/x.md", content_hash="h1",
        created_by="alice", updated_by="alice", source_classification="public"))
    r2 = s.insert_rule(RuleRow(id=0, title="Archived nudge", keywords="nudge", content="b",
                               description="d", content_hash="h2"))
    s.soft_delete_rule(r2)
    r3 = s.insert_rule(RuleRow(id=0, title="Superseded nudge", keywords="nudge", content="b"))
    s.supersede_rule(r3, r1, "bob")
    r4 = s.insert_rule(RuleRow(id=0, title="Plain rule", keywords="plain"))
    s.set_pinned(EntityType.RULE, r1, True)
    s.record_outcome(r1, "judge", True)
    s.record_outcome(r1, "judge2", True)
    s.record_outcome(r1, "judge", False)
    s.record_outcome(r4, "alice", True, count=False)
    s.set_rule_metadata(r1, importance=2, scope="universal", kind="directive",
                        valid_until=datetime.now(timezone.utc) + timedelta(days=3650), actor="carol")
    s.insert_rule_event(r1, "created", "alice", content_hash="h1", note="first")
    s.insert_relation(RelationRow(id=0, source_type=EntityType.RULE, source_id=r1,
                                  target_type=EntityType.RULE, target_id=r4, relation="supports"))
    s.insert_relation(RelationRow(id=0, source_type=EntityType.KNOWLEDGE, source_id=k1,
                                  target_type=EntityType.ERROR, target_id=e1, relation="explains"))
    for _ in range(3):
        counters.increment(EntityType.KNOWLEDGE, k1, "hit_count")
    counters.increment(EntityType.KNOWLEDGE, k1, "last_hit_at")
    counters.increment(EntityType.KNOWLEDGE, k3, "reinforcement_count", 2)
    counters.increment(EntityType.RULE, r1, "hit_count", 5)
    counters.increment(EntityType.RULE, r4, "reinforcement_count")
    counters.flush()
    assert (k1, k2, k3, n1, n2, e1, e2, r1, r2, r3, r4) == (1, 2, 3, 1, 2, 1, 2, 1, 2, 3, 4)


def main(argv: list[str]) -> None:
    from mcm_engine.adapters.sqlite.counters import SqliteCounters
    from mcm_engine.adapters.sqlite.storage import SqliteStorage

    s = SqliteStorage(db_path=argv[1])
    s.ensure_schema()
    seed(s, SqliteCounters(db=s._db))
    s._db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    if len(argv) > 2:
        from mcm_engine.adapters.postgres._pool import make_pool
        from mcm_engine.adapters.postgres.counters import PostgresCounters
        from mcm_engine.adapters.postgres.storage import PostgresStorage

        pool = make_pool(argv[2])
        p = PostgresStorage(dsn=argv[2], pool=pool)
        p.ensure_schema()
        seed(p, PostgresCounters(argv[2], pool=pool))


if __name__ == "__main__":
    main(sys.argv)
