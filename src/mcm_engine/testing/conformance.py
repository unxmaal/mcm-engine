"""Reusable adapter conformance suites.

Third-party adapter packages import the relevant mixin class and provide
the fixture that constructs their implementation. The shared test bodies
then run against the adapter unchanged, giving every backend the same
guarantees the embedded SQLite reference passes.

Usage from an adapter test file::

    import pytest
    from mcm_engine.testing.conformance import StorageConformance

    class TestPostgresStorage(StorageConformance):
        @pytest.fixture
        def storage(self, postgres_conn):
            store = PostgresStorage(conn=postgres_conn)
            store.ensure_schema()
            return store

The mixins do not own a fixture — the subclass must provide one named
``storage`` / ``counters`` / ``search`` / ``session_store`` as appropriate.
Other fixtures the mixin relies on (e.g. ``store_db_path`` for
CounterConformance) are described in each mixin's docstring.

The shapes asserted here are deliberately backend-agnostic: counts,
existence, dataclass field round-trips, normalized score ordering. Bit-
identical orderings or vendor-specific behaviors must not appear in this
suite — they belong in the adapter's own tests.
"""
from __future__ import annotations

import pytest

from ..backends import (
    CONTRACT_VERSION,
    Capability,
    CounterStore,
    EntityType,
    ErrorRow,
    KnowledgeRow,
    NegativeRow,
    RelationRow,
    RuleRow,
    SearchBackend,
    SearchHit,
    SessionRow,
    SessionStore,
    SnapshotRow,
    StorageBackend,
)


# ---------------------------------------------------------------------------
# StorageBackend
# ---------------------------------------------------------------------------


class _TypedWriteConformance:
    """#193: every typed write lands in ``entries``, the only place a row
    lives. Mixed into StorageConformance below."""

    def test_every_typed_write_lands_in_entries(self, storage):
        k = storage.insert_knowledge(KnowledgeRow(id=0, topic="m", summary="s", kind="finding"))
        k2 = storage.insert_knowledge(KnowledgeRow(id=0, topic="m2", summary="s2", kind="finding"))
        n = storage.insert_negative(NegativeRow(id=0, category="c", what_failed="w"))
        e = storage.insert_error(ErrorRow(id=0, pattern="p"))
        r = storage.insert_rule(RuleRow(id=0, title="r", keywords="k", content="b"))
        r2 = storage.insert_rule(RuleRow(id=0, title="r2", keywords="k", content="b2"))
        storage.update_knowledge(k, summary="changed")
        assert storage.supersede_knowledge(k, k2) and storage.unsupersede_knowledge(k)
        storage.update_negative(n, why_failed="y")
        storage.update_error(e, fix="f")
        storage.update_rule(r, content="changed")
        storage.set_rule_metadata(r, importance=2, scope="universal", actor="t")
        storage.soft_delete_rule(r)
        storage.restore_rule(r)
        storage.record_outcome(r, "judge", True)
        storage.record_outcome(r, "judge", False, count=False)
        assert storage.supersede_rule(r, r2, "t") and storage.unsupersede_rule(r, "t")
        for et, i in ((EntityType.KNOWLEDGE, k), (EntityType.NEGATIVE, n),
                      (EntityType.ERROR, e), (EntityType.RULE, r)):
            storage.set_pinned(et, i, True)
        storage.set_pinned(EntityType.RULE, r, False)
        assert storage.count_entries() == 6
        got = storage.find_entry("knowledge", k)
        assert (got.summary, got.status, got.superseded_by, got.pinned) == ("changed", "active", None, True)
        assert storage.find_entry("negative", n).facets["why_failed"] == "y"
        assert storage.find_entry("error", e).facets["fix"] == "f"
        got = storage.find_entry("rule", r)
        assert (got.body, got.status, got.pinned, got.valid_until) == ("changed", "active", False, None)
        assert got.facets == {"importance": 2, "scope": "universal", "updated_by": "t",
                              "correct_count": 1}

    def test_a_row_that_breaks_a_rule_is_refused(self, storage):
        # Contract 2 (#272): the store itself refuses these, whatever the caller.
        r = storage.insert_rule(RuleRow(id=0, title="r", keywords="k"))
        for bad in ({"status": "bogus"}, {"superseded_by": r + 1000}):
            with pytest.raises(Exception):
                storage.update_entry("rule", r, touch=False, **bad)
        with pytest.raises(Exception):
            storage.insert_relation(RelationRow(
                id=0, source_type=EntityType.RULE, source_id=r,
                target_type=EntityType.KNOWLEDGE, target_id=r + 1000, relation="related"))
        got = storage.find_entry("rule", r)
        assert (got.status, got.superseded_by) == ("active", None)
        assert storage.count_relations() == 0

    def test_deleting_an_entry_takes_its_relations_and_pointers(self, storage):
        a, b, c = (storage.insert_rule(RuleRow(id=0, title=t, keywords="k")) for t in "abc")
        for src, tgt in ((a, b), (b, c), (a, c)):
            storage.insert_relation(RelationRow(
                id=0, source_type=EntityType.RULE, source_id=src,
                target_type=EntityType.RULE, target_id=tgt, relation="related"))
        assert storage.supersede_rule(a, b, "t")
        storage.delete_entry("rule", b)
        assert [(x.source_id, x.target_id) for x in storage.iter_relations()] == [(a, c)]
        got = storage.find_entry("rule", a)
        assert (got.status, got.superseded_by) == ("superseded", None)

    def test_quarantine_takes_an_entry_out_and_restore_puts_it_back(self, storage):
        # Contract 2 (#275): the adapter supplies _select, _exec and _mark.
        from ..entries import entry_hash
        a = storage.insert_rule(RuleRow(id=0, title="a", keywords="k", content="body"))
        b = storage.insert_rule(RuleRow(id=0, title="b", keywords="k"))
        storage.insert_relation(RelationRow(
            id=0, source_type=EntityType.RULE, source_id=b,
            target_type=EntityType.RULE, target_id=a, relation="related"))
        before = entry_hash(storage.find_entry("rule", a))
        assert storage.quarantine_entry("rule", a, by="t", reason="r") is not None
        assert storage.find_entry("rule", a) is None and storage.count_relations() == 0
        q = storage.find_quarantined("rule", a)
        assert entry_hash(q.entry) == before and (q.recalled_by, q.reason) == ("t", "r")
        assert [x.id for x in storage.list_quarantine(unfiled_only=True)] == [a]
        assert storage.restore_quarantined("rule", a) is not None
        assert entry_hash(storage.find_entry("rule", a)) == before
        assert storage.count_relations() == 1 and storage.find_quarantined("rule", a) is None
        storage.quarantine_entry("rule", a, by="t")
        assert storage.mark_quarantine_filed("rule", a, "x#1").entry is None
        with pytest.raises(ValueError):
            storage.restore_quarantined("rule", a)

    def test_insert_with_explicit_id_keeps_it_and_ids_advance(self, storage):
        storage.insert_rule(RuleRow(id=40, title="r", keywords="k", content="b"))
        assert storage.find_entry("rule", 40) is not None
        assert storage.next_entry_id("rule") == 41


class StorageConformance(_TypedWriteConformance):
    """Conformance tests for any StorageBackend implementation.

    Subclasses MUST provide a ``storage`` fixture returning a freshly
    schema'd StorageBackend instance.
    """

    # ---- Class-level contract -------------------------------------------

    def test_class_declares_contract_version(self, storage):
        assert storage.CONTRACT_VERSION == CONTRACT_VERSION

    def test_class_declares_capabilities_set(self, storage):
        assert hasattr(storage, "capabilities")
        assert isinstance(storage.capabilities, set)

    def test_protocol_runtime_check(self, storage):
        assert isinstance(storage, StorageBackend)

    # ---- Knowledge CRUD --------------------------------------------------

    def test_insert_then_find_knowledge_by_topic_kind(self, storage):
        row = KnowledgeRow(
            id=0,
            topic="test topic",
            summary="hello",
            kind="finding",
            detail="extended detail",
        )
        new_id = storage.insert_knowledge(row)
        assert new_id > 0

        fetched = storage.find_knowledge_by_topic_kind("test topic", "finding")
        assert fetched is not None
        assert fetched.id == new_id
        assert fetched.topic == "test topic"
        assert fetched.summary == "hello"
        assert fetched.detail == "extended detail"
        assert fetched.kind == "finding"

    def test_find_knowledge_by_topic_kind_returns_none_when_absent(self, storage):
        assert storage.find_knowledge_by_topic_kind("nope", "finding") is None

    def test_find_similar_knowledge_returns_top_match(self, storage):
        storage.insert_knowledge(KnowledgeRow(
            id=0, topic="postgres tsvector setup", summary="howto", kind="finding"
        ))
        storage.insert_knowledge(KnowledgeRow(
            id=0, topic="completely unrelated thing", summary="howto", kind="finding"
        ))
        result = storage.find_similar_knowledge("postgres tsvector")
        assert result is not None
        assert "tsvector" in result.topic

    def test_update_knowledge(self, storage):
        new_id = storage.insert_knowledge(KnowledgeRow(
            id=0, topic="t", summary="old", kind="finding"
        ))
        storage.update_knowledge(new_id, summary="new", detail="added")
        fetched = storage.find_knowledge_by_topic_kind("t", "finding")
        assert fetched.summary == "new"
        assert fetched.detail == "added"

    # ---- Unified entries (issue #179) -----------------------------------

    def test_entry_insert_find_update_delete(self, storage):
        from ..backends import Entry
        eid = storage.insert_entry(Entry(
            kind="knowledge", id=0, title="unified", summary="s", body="b",
            facets={"rationale": "r"}))
        assert eid > 0
        got = storage.find_entry("knowledge", eid)
        assert got is not None and got.title == "unified"
        assert got.facets == {"rationale": "r"} and got.created_at is not None
        storage.update_entry("knowledge", eid, body="b2", pinned=True,
                             facets={"rationale": "r2"})
        got = storage.find_entry("knowledge", eid)
        assert got.body == "b2" and got.pinned is True and got.facets == {"rationale": "r2"}
        assert storage.insert_entry(Entry(kind="knowledge", id=eid, title="dup"),
                                    if_absent=True) is None
        assert storage.count_entries("knowledge") == 1
        assert [e.id for e in storage.page_entries_unified("knowledge", after_id=0, limit=5)] == [eid]
        storage.delete_entry("knowledge", eid)
        assert storage.find_entry("knowledge", eid) is None

    # ---- Negative + Errors ----------------------------------------------

    def test_insert_negative(self, storage):
        new_id = storage.insert_negative(NegativeRow(
            id=0, category="bug", what_failed="thing exploded"
        ))
        assert new_id > 0
        assert storage.entry_exists(EntityType.NEGATIVE, new_id)
        assert storage.count_by_type(EntityType.NEGATIVE) == 1

    def test_insert_error(self, storage):
        new_id = storage.insert_error(ErrorRow(
            id=0, pattern="ZeroDivisionError"
        ))
        assert new_id > 0
        assert storage.entry_exists(EntityType.ERROR, new_id)
        assert storage.count_by_type(EntityType.ERROR) == 1

    # ---- Rules ----------------------------------------------------------

    def test_insert_then_find_rule_by_title_and_file_path(self, storage):
        new_id = storage.insert_rule(RuleRow(
            id=0,
            title="my rule",
            keywords="kw1,kw2",
            file_path="rules/methods/my-rule.md",
            description="a description",
            category="methods",
        ))
        by_title = storage.find_rule_by_title("my rule")
        by_path = storage.find_rule_by_file_path("rules/methods/my-rule.md")
        assert by_title is not None and by_title.id == new_id
        assert by_path is not None and by_path.id == new_id
        assert by_title.keywords == "kw1,kw2"

    def test_update_rule(self, storage):
        new_id = storage.insert_rule(RuleRow(
            id=0, title="t", keywords="kw",
        ))
        storage.update_rule(new_id, description="d2", category="c2")
        fetched = storage.find_rule_by_title("t")
        assert fetched.description == "d2"
        assert fetched.category == "c2"

    def test_soft_delete_and_restore_rule(self, storage):
        new_id = storage.insert_rule(RuleRow(id=0, title="t", keywords="kw"))
        storage.soft_delete_rule(new_id)
        fetched = storage.find_rule_by_title("t")
        assert fetched is not None
        assert fetched.archived is True
        assert fetched.archived_at is not None

        storage.restore_rule(new_id)
        fetched = storage.find_rule_by_title("t")
        assert fetched.archived is False
        assert fetched.archived_at is None

    def test_list_archived_rules(self, storage):
        live = storage.insert_rule(RuleRow(id=0, title="live", keywords="kw"))
        gone = storage.insert_rule(RuleRow(id=0, title="gone", keywords="kw"))
        storage.soft_delete_rule(gone)
        archived_ids = {r.id for r in storage.list_archived_rules()}
        assert gone in archived_ids
        assert live not in archived_ids

    def test_list_rules_with_file_paths_skips_pathless(self, storage):
        storage.insert_rule(RuleRow(id=0, title="A", keywords="kw", file_path="a.md"))
        storage.insert_rule(RuleRow(id=0, title="B", keywords="kw", file_path=None))
        storage.insert_rule(RuleRow(id=0, title="C", keywords="kw", file_path="c.md"))
        rules = storage.list_rules_with_file_paths()
        titles = sorted(r.title for r in rules)
        assert titles == ["A", "C"]

    # ---- transaction() atomicity (issue #14) ----

    def test_transaction_commits_on_clean_exit(self, storage):
        with storage.transaction():
            rid = storage.insert_rule(RuleRow(id=0, title="tx-ok", keywords="kw"))
            storage.insert_rule_event(rid, "created", "someone")
        row = storage.find_rule_by_title("tx-ok")
        assert row is not None
        assert [e.event_type for e in storage.list_rule_events(row.id)] == ["created"]

    def test_transaction_rolls_back_on_exception(self, storage):
        # A rule + its event written, then an error inside the block: the whole
        # unit must roll back, leaving neither the row nor the event behind.
        class _Boom(Exception):
            pass

        with pytest.raises(_Boom):
            with storage.transaction():
                rid = storage.insert_rule(
                    RuleRow(id=0, title="tx-rollback", keywords="kw"))
                storage.insert_rule_event(rid, "created", "someone")
                raise _Boom()

        assert storage.find_rule_by_title("tx-rollback") is None

    def test_insert_rule_persists_content_and_attribution(self, storage):
        """v8: full body + created_by/updated_by round-trip (issue #10)."""
        new_id = storage.insert_rule(RuleRow(
            id=0, title="prov", keywords="kw",
            content="the full markdown body of the rule",
            created_by="alice", updated_by="alice",
        ))
        fetched = storage.find_rule_by_title("prov")
        assert fetched.id == new_id
        assert fetched.content == "the full markdown body of the rule"
        assert fetched.created_by == "alice"
        assert fetched.updated_by == "alice"

    # ---- Rule events (audit log) ---------------------------------------

    def test_insert_and_list_rule_events(self, storage):
        rid = storage.insert_rule(RuleRow(id=0, title="ev", keywords="kw"))
        eid = storage.insert_rule_event(
            rid, "created", "alice",
            content_hash="abc", source_repo="r", source_ref="main",
            source_commit="deadbeef", note="n",
        )
        assert eid
        events = storage.list_rule_events(rid)
        assert len(events) == 1
        e = events[0]
        assert e.rule_id == rid
        assert e.event_type == "created"
        assert e.actor == "alice"
        assert e.content_hash == "abc"
        assert e.source_repo == "r"
        assert e.source_ref == "main"
        assert e.source_commit == "deadbeef"
        assert e.note == "n"
        assert e.at is not None

    def test_rule_event_actor_defaults_to_nobody(self, storage):
        rid = storage.insert_rule(RuleRow(id=0, title="ev2", keywords="kw"))
        storage.insert_rule_event(rid, "created", "")
        events = storage.list_rule_events(rid)
        assert events[0].actor == "nobody"

    def test_list_rule_events_respects_limit(self, storage):
        rid = storage.insert_rule(RuleRow(id=0, title="ev3", keywords="kw"))
        for _ in range(3):
            storage.insert_rule_event(rid, "reinforced", "bob")
        assert len(storage.list_rule_events(rid, limit=2)) == 2
        assert len(storage.list_rule_events(rid)) == 3

    # ---- Relations ------------------------------------------------------

    def test_insert_relation_and_list_outgoing_incoming(self, storage):
        k = storage.insert_knowledge(KnowledgeRow(id=0, topic="A", summary="a", kind="finding"))
        r = storage.insert_rule(RuleRow(id=0, title="rule", keywords="kw"))

        rid = storage.insert_relation(RelationRow(
            id=0,
            source_type=EntityType.KNOWLEDGE, source_id=k,
            target_type=EntityType.RULE,      target_id=r,
            relation="supersedes",
        ))
        assert rid is not None

        outgoing = storage.list_outgoing_relations(EntityType.KNOWLEDGE, k)
        incoming = storage.list_incoming_relations(EntityType.RULE, r)
        assert len(outgoing) == 1
        assert outgoing[0].relation == "supersedes"
        assert len(incoming) == 1
        assert incoming[0].source_id == k

    def test_relation_reads_take_a_limit_and_give_the_lowest_ids_first(self, storage):
        if Capability.RELATION_LIMIT not in storage.capabilities:
            pytest.skip("adapter does not declare relation_limit")
        K = EntityType.KNOWLEDGE
        hub = storage.insert_knowledge(KnowledgeRow(id=0, topic="hub", summary="h", kind="finding"))
        spokes = [storage.insert_knowledge(KnowledgeRow(id=0, topic=f"s{i}", summary="s", kind="finding"))
                  for i in range(5)]
        out, into = [], []
        for sp in spokes:
            out.append(storage.insert_relation(RelationRow(
                id=0, source_type=K, source_id=hub, target_type=K, target_id=sp, relation="related")))
            into.append(storage.insert_relation(RelationRow(
                id=0, source_type=K, source_id=sp, target_type=K, target_id=hub, relation="causes")))
        assert [r.id for r in storage.list_outgoing_relations(K, hub, limit=3)] == out[:3]
        assert [r.id for r in storage.list_incoming_relations(K, hub, limit=3)] == into[:3]
        assert [r.id for r in storage.list_outgoing_relations(K, hub, limit=50)] == out
        assert [r.id for r in storage.list_incoming_relations(K, hub, limit=50)] == into
        assert sorted(r.id for r in storage.list_outgoing_relations(K, hub)) == out
        assert sorted(r.id for r in storage.list_incoming_relations(K, hub, limit=None)) == into
        for none in (0, -1):
            assert storage.list_outgoing_relations(K, hub, limit=none) == []
            assert storage.list_incoming_relations(K, hub, limit=none) == []

    def test_insert_relation_duplicate_returns_none(self, storage):
        k = storage.insert_knowledge(KnowledgeRow(id=0, topic="A", summary="a", kind="finding"))
        r = storage.insert_rule(RuleRow(id=0, title="rule", keywords="kw"))
        args = dict(
            source_type=EntityType.KNOWLEDGE, source_id=k,
            target_type=EntityType.RULE,      target_id=r,
            relation="supersedes",
        )
        first = storage.insert_relation(RelationRow(id=0, **args))
        second = storage.insert_relation(RelationRow(id=0, **args))
        assert first is not None
        assert second is None

    # ---- Sessions + snapshots -------------------------------------------

    def test_insert_session_and_get_last(self, storage):
        new_id = storage.insert_session(SessionRow(
            id=0, status="working", current_task="testing"
        ))
        last = storage.get_last_session()
        assert last is not None
        assert last.id == new_id
        assert last.status == "working"

    def test_get_last_session_scoped_by_principal(self, storage):
        # issue #116 — exercised against BOTH adapters so the sqlite and
        # postgres scoping SQL (hand-written in two dialects) cannot drift.
        storage.insert_session(SessionRow(id=0, status="alice-1", principal="alice"))
        storage.insert_session(SessionRow(id=0, status="bob-latest", principal="bob"))
        storage.insert_session(SessionRow(id=0, status="alice-2", principal="alice"))
        # bob is the global latest, but alice resumes alice's own session.
        assert storage.get_last_session(principal="alice").status == "alice-2"
        assert storage.get_last_session(principal="bob").status == "bob-latest"
        # no scope key -> global latest (unchanged behavior).
        assert storage.get_last_session().status == "alice-2"
        # a principal with no row of their own falls back to a NULL-scope row.
        storage.insert_session(SessionRow(id=0, status="legacy", principal=None))
        assert storage.get_last_session(principal="carol").status == "legacy"
        # workspace separates one principal's projects.
        storage.insert_session(SessionRow(id=0, status="wA", principal="dave", workspace="A"))
        storage.insert_session(SessionRow(id=0, status="wB", principal="dave", workspace="B"))
        assert storage.get_last_session(principal="dave", workspace="A").status == "wA"

    def test_list_sessions_is_one_exact_scope_newest_first_and_bounded(self, storage):
        if Capability.SESSION_HISTORY not in storage.capabilities:
            pytest.skip("adapter does not declare session_history")
        mine = [storage.insert_session(SessionRow(id=0, status=f"a{i}", principal="alice", workspace="w"))
                for i in range(4)]
        storage.insert_session(SessionRow(id=0, status="bob", principal="bob", workspace="w"))
        storage.insert_session(SessionRow(id=0, status="elsewhere", principal="alice", workspace="x"))
        legacy = storage.insert_session(SessionRow(id=0, status="legacy"))
        got = storage.list_sessions(principal="alice", workspace="w", limit=3)
        assert [s.id for s in got] == mine[:0:-1]
        assert {(s.principal, s.workspace) for s in got} == {("alice", "w")}
        assert [s.id for s in storage.list_sessions(principal="alice", workspace="w", limit=50)] == mine[::-1]
        # None is the rows with no scope, never every row and never a fallback.
        assert [s.id for s in storage.list_sessions(principal=None, workspace=None, limit=50)] == [legacy]
        assert storage.list_sessions(principal="alice", workspace=None, limit=50) == []
        assert storage.list_sessions(principal="carol", workspace="w", limit=50) == []
        for none in (0, -1):
            assert storage.list_sessions(principal="alice", workspace="w", limit=none) == []

    def test_snapshot_seq_increments_per_session(self, storage):
        s1 = storage.insert_session(SessionRow(id=0, status="s1"))
        s2 = storage.insert_session(SessionRow(id=0, status="s2"))

        assert storage.next_snapshot_seq(s1) == 1
        storage.insert_snapshot(SnapshotRow(id=0, sequence_num=1, session_id=s1, goal="g"))
        assert storage.next_snapshot_seq(s1) == 2

        # Independent counter per session
        assert storage.next_snapshot_seq(s2) == 1

    def test_snapshot_seq_for_null_session(self, storage):
        assert storage.next_snapshot_seq(None) == 1
        storage.insert_snapshot(SnapshotRow(id=0, sequence_num=1, session_id=None, goal="g"))
        assert storage.next_snapshot_seq(None) == 2

    def test_get_last_snapshot(self, storage):
        s = storage.insert_session(SessionRow(id=0, status="s"))
        storage.insert_snapshot(SnapshotRow(id=0, sequence_num=1, session_id=s, goal="first"))
        storage.insert_snapshot(SnapshotRow(id=0, sequence_num=2, session_id=s, goal="second"))
        last = storage.get_last_snapshot()
        assert last.goal == "second"

    # ---- Cross-entity (enum-driven) -------------------------------------

    def test_set_pinned_then_list_pinned(self, storage):
        k = storage.insert_knowledge(KnowledgeRow(id=0, topic="A", summary="a", kind="finding"))
        storage.insert_knowledge(KnowledgeRow(id=0, topic="B", summary="b", kind="finding"))
        storage.set_pinned(EntityType.KNOWLEDGE, k, True)

        pinned = storage.list_pinned(EntityType.KNOWLEDGE)
        assert len(pinned) == 1
        assert pinned[0].id == k

    def test_set_pinned_false_restores(self, storage):
        k = storage.insert_knowledge(KnowledgeRow(id=0, topic="A", summary="a", kind="finding"))
        storage.set_pinned(EntityType.KNOWLEDGE, k, True)
        storage.set_pinned(EntityType.KNOWLEDGE, k, False)
        assert len(storage.list_pinned(EntityType.KNOWLEDGE)) == 0

    @pytest.mark.parametrize("etype", list(EntityType))
    def test_count_by_type_zero_initially(self, storage, etype):
        assert storage.count_by_type(etype) == 0

    def test_count_by_type_with_project_filter(self, storage):
        storage.insert_knowledge(KnowledgeRow(id=0, topic="A", summary="a", kind="finding", project="alpha"))
        storage.insert_knowledge(KnowledgeRow(id=0, topic="B", summary="b", kind="finding", project="beta"))
        storage.insert_knowledge(KnowledgeRow(id=0, topic="C", summary="c", kind="finding", project=None))

        assert storage.count_by_type(EntityType.KNOWLEDGE) == 3
        assert storage.count_by_type(EntityType.KNOWLEDGE, project="alpha") == 1
        assert storage.count_by_type(EntityType.KNOWLEDGE, project="beta") == 1
        assert storage.count_by_type(EntityType.KNOWLEDGE, pinned=False) == 3

    def test_entry_exists(self, storage):
        k = storage.insert_knowledge(KnowledgeRow(id=0, topic="A", summary="a", kind="finding"))
        assert storage.entry_exists(EntityType.KNOWLEDGE, k) is True
        assert storage.entry_exists(EntityType.KNOWLEDGE, 99999) is False


# ---------------------------------------------------------------------------
# CounterStore
# ---------------------------------------------------------------------------


class CounterConformance:
    """Conformance for any CounterStore implementation.

    Subclasses MUST provide:
      - ``storage``: a StorageBackend instance (used to seed entities the
        counters then operate on). Convenience: when an adapter shares one
        connection between storage and counters, point both fixtures at
        the same backing connection.
      - ``counters``: a CounterStore instance backed by the same store.
    """

    def test_protocol_runtime_check(self, counters):
        assert isinstance(counters, CounterStore)
        assert counters.CONTRACT_VERSION == CONTRACT_VERSION

    def test_increment_then_get_returns_value(self, storage, counters):
        k = storage.insert_knowledge(KnowledgeRow(id=0, topic="x", summary="x", kind="finding"))
        counters.increment(EntityType.KNOWLEDGE, k, "hit_count", by=3)
        snapshot = counters.get(EntityType.KNOWLEDGE, k)
        assert snapshot["hit_count"] == 3

    def test_increment_last_hit_at_sets_timestamp(self, storage, counters):
        k = storage.insert_knowledge(KnowledgeRow(id=0, topic="x", summary="x", kind="finding"))
        counters.increment(EntityType.KNOWLEDGE, k, "last_hit_at")
        snapshot = counters.get(EntityType.KNOWLEDGE, k)
        assert snapshot["last_hit_at"] is not None

    def test_unknown_counter_raises(self, storage, counters):
        k = storage.insert_knowledge(KnowledgeRow(id=0, topic="x", summary="x", kind="finding"))
        with pytest.raises(ValueError, match="no counter column"):
            counters.increment(EntityType.KNOWLEDGE, k, "made_up_counter")

    def test_top_by_returns_descending(self, storage, counters):
        a = storage.insert_knowledge(KnowledgeRow(id=0, topic="A", summary="a", kind="finding"))
        b = storage.insert_knowledge(KnowledgeRow(id=0, topic="B", summary="b", kind="finding"))
        counters.increment(EntityType.KNOWLEDGE, a, "hit_count", by=2)
        counters.increment(EntityType.KNOWLEDGE, b, "hit_count", by=5)
        top = counters.top_by(EntityType.KNOWLEDGE, "hit_count", 10)
        assert top[0] == (b, 5.0)
        assert top[1] == (a, 2.0)

    def test_negative_only_pinned(self, counters):
        """negative_knowledge tracks pinned but not hit_count."""
        with pytest.raises(ValueError, match="hit_count"):
            counters.increment(EntityType.NEGATIVE, 1, "hit_count")

    def test_flush_returns_none(self, counters):
        assert counters.flush() is None

    def test_last_flushed_snapshot_equals_live(self, storage, counters):
        """Write-through adapters have no staleness window; remote adapters
        with batching may relax this — override the test in that case."""
        k = storage.insert_knowledge(KnowledgeRow(id=0, topic="x", summary="x", kind="finding"))
        counters.increment(EntityType.KNOWLEDGE, k, "hit_count")
        assert (
            counters.last_flushed_snapshot(EntityType.KNOWLEDGE, k)
            == counters.get(EntityType.KNOWLEDGE, k)
        )


# ---------------------------------------------------------------------------
# SearchBackend
# ---------------------------------------------------------------------------



class WriteThroughCounterConformance(CounterConformance):
    """CounterConformance plus the check that a counter is the entry's own
    column or facet, for adapters that keep counters on the row (SQLite,
    Postgres). Off-row stores (Redis) hold them elsewhere."""

    def test_increments_land_on_the_entry(self, storage, counters):
        k = storage.insert_knowledge(KnowledgeRow(id=0, topic="m", summary="m", kind="finding"))
        r = storage.insert_rule(RuleRow(id=0, title="m", keywords="k", content="b"))
        counters.increment(EntityType.KNOWLEDGE, k, "hit_count", by=2)
        counters.increment(EntityType.KNOWLEDGE, k, "last_hit_at")
        counters.increment(EntityType.KNOWLEDGE, k, "reinforcement_count")
        counters.increment(EntityType.KNOWLEDGE, k, "pinned")
        counters.increment(EntityType.RULE, r, "correct_count")
        counters.increment(EntityType.RULE, r, "incorrect_count")
        counters.increment(EntityType.RULE, r, "correct_count")
        counters.increment(EntityType.RULE, r, "hit_count")
        got = storage.find_entry("knowledge", k)
        assert (got.hit_count, got.reinforcement_count, got.pinned) == (2, 1, True)
        assert got.last_hit_at is not None
        got = storage.find_entry("rule", r)
        assert got.hit_count == 1
        assert (got.facets["correct_count"], got.facets["incorrect_count"]) == (2, 1)
        row = storage.find_by_id(EntityType.RULE, r)
        assert (row.correct_count, row.incorrect_count) == (2, 1)
        e = storage.find_entry("rule", r)
        assert e.facets["correct_count"] == 2 and e.facets["incorrect_count"] == 1
        assert storage.find_entry("knowledge", k).hit_count == 2


class SearchConformance:
    """Conformance for any SearchBackend implementation.

    Subclasses MUST provide:
      - ``storage``: a StorageBackend used to seed entities for the search
        to find.
      - ``search``: a SearchBackend pointing at the same backing store.
    """

    def test_protocol_runtime_check(self, search):
        assert isinstance(search, SearchBackend)
        assert search.CONTRACT_VERSION == CONTRACT_VERSION

    def test_search_finds_inserted_knowledge(self, storage, search):
        storage.insert_knowledge(KnowledgeRow(
            id=0, topic="postgres tsvector setup", summary="how-to", kind="finding",
        ))
        hits = search.search_entries("tsvector")
        assert len(hits) >= 1
        assert hits[0].entity_type == EntityType.KNOWLEDGE
        assert hits[0].score > 0  # higher = better

    def test_search_returns_search_hits(self, storage, search):
        storage.insert_knowledge(KnowledgeRow(
            id=0, topic="A", summary="hello world", kind="finding",
        ))
        hits = search.search_entries("hello")
        assert all(isinstance(h, SearchHit) for h in hits)

    def test_search_respects_entity_types(self, storage, search):
        storage.insert_knowledge(KnowledgeRow(
            id=0, topic="A", summary="alpha unique-token", kind="finding",
        ))
        storage.insert_negative(NegativeRow(
            id=0, category="C", what_failed="alpha unique-token",
        ))
        hits_k = search.search_entries("unique-token", kinds={"knowledge"})
        hits_n = search.search_entries("unique-token", kinds={"negative"})
        assert all(h.entity_type == EntityType.KNOWLEDGE for h in hits_k)
        assert all(h.entity_type == EntityType.NEGATIVE for h in hits_n)

    def test_search_empty_result_for_unknown_query(self, search):
        assert search.search_entries("zzqqxxnotanything") == []

    def test_search_pinned_flag_propagates(self, storage, search):
        k = storage.insert_knowledge(KnowledgeRow(
            id=0, topic="A", summary="pinned-tag", kind="finding",
        ))
        storage.set_pinned(EntityType.KNOWLEDGE, k, True)
        hits = search.search_entries("pinned-tag")
        assert hits
        assert hits[0].is_pinned is True

    def test_search_higher_score_is_better(self, storage, search):
        storage.insert_knowledge(KnowledgeRow(
            id=0, topic="alpha alpha alpha", summary="x", kind="finding",
        ))
        storage.insert_knowledge(KnowledgeRow(
            id=0, topic="alpha", summary="x", kind="finding",
        ))
        hits = search.search_entries("alpha")
        scores = [h.score for h in hits]
        assert scores == sorted(scores, reverse=True)

    def test_reindex_does_not_error(self, storage, search):
        storage.insert_knowledge(KnowledgeRow(
            id=0, topic="t", summary="s", kind="finding",
        ))
        search.reindex()
        search.reindex(EntityType.KNOWLEDGE)
        assert search.search_entries("t")

    def test_search_hit_carries_match_snippet(self, storage, search):
        # Issue #135: a matching hit carries a short highlight of WHY it
        # matched, so summary-mode relevance is legible without fetching the
        # body. The field is optional on the dataclass, but every bundled
        # adapter (FTS5 snippet / Postgres ts_headline / OpenSearch highlight)
        # populates it on a real match.
        storage.insert_knowledge(KnowledgeRow(
            id=0, topic="A", summary="the distinctivetoken lives here",
            kind="finding",
        ))
        hits = search.search_entries("distinctivetoken")
        assert hits
        assert hits[0].snippet
        assert "distinctivetoken" in hits[0].snippet.lower()

    def test_snippet_markers_are_empty(self, storage, search):
        # #197: the highlight markers must be empty on every backend, so a
        # matched term reads as written (`dual-write`), never `,dual,-,write,`.
        storage.insert_knowledge(KnowledgeRow(
            id=0, topic="A", summary="the dual-write mirror kept up", kind="finding",
        ))
        for hits in (search.search_entries("dual"),
                     search.search_entries("dual", kinds={"knowledge"}, limit=5)):
            assert hits and hits[0].snippet
            assert "dual-write" in hits[0].snippet
            assert ",dual," not in hits[0].snippet
        # #246: the OR fallback builds its own highlight. A natural-mode
        # backend must answer this query through it; any backend that answers
        # must answer with clean markers.
        loose = "dual zzqqnothing"
        for hits in (search.search_entries(loose),
                     search.search_entries(loose, kinds={"knowledge"}, limit=5)):
            if getattr(search, "query_mode", None) == "natural":
                assert hits, "the OR fallback returned nothing"
            for h in hits:
                assert h.snippet and "dual-write" in h.snippet
                assert ",dual," not in h.snippet


# ---------------------------------------------------------------------------
# SessionStore
# ---------------------------------------------------------------------------


    def test_search_entries_covers_facet_text_by_kind(self, storage, search):
        # #181: the unified index must cover what the legacy per-table indexes
        # covered (negative why, error root cause, rule category, knowledge kind).
        n = storage.insert_negative(NegativeRow(id=0, category="c", what_failed="w",
                                                why_failed="quokka in the why"))
        e = storage.insert_error(ErrorRow(id=0, pattern="p", root_cause="wombat root"))
        r = storage.insert_rule(RuleRow(id=0, title="t", keywords="k", content="b",
                                        category="numbat"))
        k = storage.insert_knowledge(KnowledgeRow(id=0, topic="platypus topic", summary="s",
                                                  kind="finding"))
        def ids(hits):
            return [(h.entity_type, h.entity_id) for h in hits]
        assert ids(search.search_entries("quokka", kinds={"negative"})) == [(EntityType.NEGATIVE, n)]
        assert ids(search.search_entries("wombat")) == [(EntityType.ERROR, e)]
        assert ids(search.search_entries("numbat", kinds={"rule"})) == [(EntityType.RULE, r)]
        assert ids(search.search_entries("platypus", kinds={"knowledge"})) == [(EntityType.KNOWLEDGE, k)]
        assert search.search_entries("platypus", kinds={"rule"}) == []


class SessionConformance:
    """Conformance for any SessionStore implementation.

    Subclasses MUST provide a ``session_store`` fixture returning a fresh
    SessionStore instance.
    """

    def test_protocol_runtime_check(self, session_store):
        assert isinstance(session_store, SessionStore)
        assert session_store.CONTRACT_VERSION == CONTRACT_VERSION

    def test_missing_key_returns_none(self, session_store):
        assert session_store.load_state("absent") is None

    def test_save_then_load_roundtrip(self, session_store):
        session_store.save_state("tracker", {"turn_count": 7, "last_topic": "abc"})
        assert session_store.load_state("tracker") == {
            "turn_count": 7, "last_topic": "abc",
        }

    def test_save_overwrites(self, session_store):
        session_store.save_state("k", {"a": 1})
        session_store.save_state("k", {"a": 2})
        assert session_store.load_state("k") == {"a": 2}

    def test_load_returns_copy_not_internal_ref(self, session_store):
        session_store.save_state("k", {"x": [1, 2, 3]})
        loaded = session_store.load_state("k")
        loaded["x"] = "tampered"
        again = session_store.load_state("k")
        assert again == {"x": [1, 2, 3]}
