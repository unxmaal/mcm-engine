"""Regression guard on the MCM2-01 seam inventory.

The inventory at docs/seam-inventory.md is a complete catalog of every SQL
execution site in src/mcm_engine/. Phase 0 work depends on it staying
accurate. If new SQL is added (or old SQL removed) without updating the
inventory, this test fails — forcing the inventory to stay in sync.

How to update when the test fails: update the EXPECTED_* constants below
AND the corresponding section of docs/seam-inventory.md so the two stay
locked together.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src" / "mcm_engine"
INVENTORY = REPO_ROOT / "docs" / "seam-inventory.md"


# Files known to contain SQL execution sites per the inventory.
# Counts are total .execute() / .execute_write() / .executescript() /
# .executemany() call sites in each file. PRAGMA calls in db.py count.
#
# These numbers are the ground truth as of MCM2-01. When the test fails,
# either update the inventory and these numbers together, or rip out the
# new SQL.
EXPECTED_SQL_SITES_BY_FILE: dict[str, int] = {
    "adapters/sqlite/legacy.py":   5,  # #193 the old tables: state, read, drop (two loops), views
    "adapters/postgres/legacy.py": 1,  # #193 the old tables: one _run that every statement goes through
    # Original v1 surface — tools still hold their SQL directly until the
    # tool-side refactor lands (a follow-up step of MCM2-02).
    "db.py":               7,
    "schema.py":           82,  # +1 #491 v31→v32 answered_by on relation_origins and ruminate_verdicts (one ALTER site, looped); +1 #475 v30→v31 clients.admin (ALTER; the table_info read is the shared helper); +3 #232 v25→v26 rule_outcomes.kind (table_info read, ALTER) and the (kind, rule_id) index made after the migrations; +1 #193 old-shape views created in migrate_core; +2 #192 v21→v22 per-kind entries FTS (drop pooled, create + rebuild); +1 #251 v20→v21 knowledge claim axes ALTER (one site, looped); +1 #206 v19→v20 sessions/snapshots.claims ALTER (one site, looped); +3 #181 v18→v19 facets_text (PRAGMA table_info guard + drop/recreate entries_fts script + rebuild script); +2 #179 v17→v18 entries (ENTRIES_SCHEMA executescript in migrate_core + migration); +7 issue #21 v8→v9; +1 issue #37 v9→v10 token_ledger CREATE; +3 issue #64 v10→v11 hierarchy ALTERs; +1 c5 v11→v12 knowledge.refs_json ALTER; +1 #105 v12→v13 source_classification ALTER (one execute_write site, looped over 4 tables); +2 #111 v13→v14 knowledge.status + superseded_by ALTERs; +1 v14→v15 session_metrics CREATE; +1 v15→v16 knowledge.valid_until ALTER; +2 #116 v16→v17 sessions.principal + workspace ALTERs
    "plugin.py":           0,   # MCM2-07 — SearchScope.search SQL moved to SqliteSearch.search_plugin
    "tools/search.py":     0,   # MCM2-02 rewire complete (composite rank in scoring.py)
    "tools/knowledge.py":  1,   # -2 #193 kb_recall reads and deletes through storage, keeps the recall_log INSERT; MCM2-02 rewire complete — uses ctx adapters. +3 for token-auth kb_recall (SELECT/INSERT/DELETE recall path; single-store, no adapter abstraction warranted).
    "tools/rules.py":      0,   # MCM2-02 rewire complete
    "tools/corpus.py":     2,   # -4 #193 recall_entry reads and writes through storage, keeps the recall_log INSERT; #103 recall_entry raw-SQL path (postgres-only, mirrors kb_recall): SELECT exists + INSERT recall_log + rule branch (UPDATE status + INSERT rule_events) + non-rule branch (DELETE). +1 #110 recall_events SELECT (postgres-only paged read of recall_log). scroll_entries/get_entry hold no SQL (page_entries / find_by_id).
    "tools/relations.py":  0,   # MCM2-02 rewire complete
    "eval/paired.py":      2,   # #168 paired-eval: CREATE DATABASE from a template and DROP DATABASE for one run's scratch store
    "tools/session.py":    0,   # MCM2-02 rewire complete
    # MCM2-02 embedded SQLite adapter — SQL extracted out of tools into the
    # repository. These files are the new authoritative home for SQL.
    "adapters/sqlite/storage.py":  79,  # +4 #455 requests per path (add_link_use upsert, list_link_use SELECT, begin_link_use INSERT, reset_link_use upsert); +9 #438 client registry (add_pairing 2, get_pairing 1, enroll_client 3, get_client 1, list_clients 1, the one-statement writes 1); +1 #413 delete_relation stamps the origin of a removed inferred link; +2 #404 ruminate verdicts (record_verdicts upsert, list_verdicts SELECT); +8 #404 relation origins (insert_relation_with_origin 2, list 1, end_relation_origins 2, delete_relations_by_run 2, copy_relation_origin 1); -1 #330 the two relation reads share one statement that takes the limit; +1 #330 list_sessions SELECT; +2 #275 _exec (every quarantine write goes through it), the DROP TRIGGER that renews the triggers; +4 #272 _select, _delete_relation_id, the integrity triggers, private_copy's version read; -35 #193 the per-kind statements go: typed rows are written through typed.py over the entries statements; -7 #193 ten lookups by topic/title/hash/path, the rule lists and the knowledge counts share three entries statements; -2 #192 count_entries / iter_entries_unified build one WHERE each; +2 #246 (set_legacy_columns PRAGMA table_info + UPDATE); +3 #240 (iter_legacy_raw SELECT, entries_facets_text SELECT, one-timestamp-shape UPDATE); +1 #222 scoped get_last_snapshot SELECT; +2 #181 facets_text backfill (SELECT + UPDATE); +2 #170 (update_negative/update_error UPDATE); +14 #179 unified entries (insert/update/find/delete/count x2/iter x2/page/next_id x3/seed x2); +5 #21; +2 #37 (token ledger); +1 #36 (list_rule_outcomes SELECT); +1 #54 (find_rule_by_content_hash); +3 #64 Phase 2 (list_rules SELECT + set_rule_metadata UPDATE/INSERT); +2 #100 (unsupersede_rule UPDATE/INSERT); +1 #104 (page_entries SELECT); +1 #111 (delete_relation DELETE); +2 #111 (supersede/unsupersede_knowledge UPDATE); +3 v15 session_metrics (upsert INSERT + list SELECT x2 branches); +1 #116 get_last_session scoped branch
    "adapters/sqlite/search.py":   5,   # -3 #193 old-table FTS search and rebuild removed; +3 #181 search_entries (FTS + LIKE) + entries_fts rebuild in reindex; +2 for MCM2-07 search_plugin (FTS + LIKE)
    "adapters/sqlite/counters.py": 6,   # +2 #180 dual-write copy-through to entries (facets json_set branch + column branch)
    # MCM2-08 Postgres adapter — first non-embedded reference. SQL count
    # matches SqliteStorage's contract surface minus the FTS-table reads
    # (Postgres folds FTS into the same row via tsvector generated columns).
    # +7 MCM2-11 id-preserving inserts, +4 iter, +1 bump_sequences.
    "adapters/postgres/storage.py": 80,  # +4 #455 requests per path (add_link_use upsert, list_link_use SELECT, begin_link_use INSERT, reset_link_use upsert); +9 #438 client registry (add_pairing 2, get_pairing 1, enroll_client 3, get_client 1, list_clients 1, the one-statement writes 1); +1 #413 delete_relation stamps the origin of a removed inferred link; +2 #404 ruminate verdicts (record_verdicts upsert, list_verdicts SELECT); +8 #404 relation origins (insert_relation_with_origin 2, list 1, end_relation_origins 2, delete_relations_by_run 2, copy_relation_origin 1); -1 #330 the two relation reads share one statement that takes the limit; +1 #330 list_sessions SELECT; +2 #275 _exec (every quarantine write goes through it), the status-rule renewal; +4 #272 _select, _delete_relation_id, the constraint statements, the dry run's lock_timeout; -35 #193 the per-kind statements go: typed rows are written through typed.py over the entries statements; -7 #193 ten lookups by topic/title/hash/path, the rule lists and the knowledge counts share three entries statements; -2 #192 count_entries / iter_entries_unified build one WHERE each; +2 #246 (set_legacy_columns SELECT columns + UPDATE); +3 #240 (backfill LOCK TABLE, iter_legacy_raw SELECT, entries_facets_text SELECT); +1 #222 scoped get_last_snapshot SELECT; +2 #181 facets_text backfill (SELECT + UPDATE); +2 #170 (update_negative/update_error UPDATE); +13 #179 unified entries (insert/update/find/delete/count x2/iter x2/page/next_id x3/seed x2); +5 #21; +2 #37 (token ledger); +1 #36 (list_rule_outcomes SELECT); +1 #54 (find_rule_by_content_hash); +1 #64 (_mcm_versions version stamp in ensure_schema); +3 #64 Phase 2 (list_rules SELECT + set_rule_metadata UPDATE/INSERT); +2 #100 (unsupersede_rule UPDATE/INSERT); +1 #104 (page_entries SELECT); +1 #111 (delete_relation DELETE); +2 #111 (supersede/unsupersede_knowledge UPDATE); +3 v15 session_metrics (upsert INSERT + list SELECT x2 branches); +1 #116 get_last_session scoped branch (sessions principal/workspace ALTERs are guarded DDL string literals, 0 execute sites)
    # MCM2-13b: PostgresCounters (write-through to entry rows, mirrors SqliteCounters shape).
    "adapters/postgres/counters.py": 6,  # -1 #193 counters write entries only; +2 #180 dual-write copy-through to entries (facets jsonb_set branch + column branch)
    # MCM2-15a: PostgresSearch (tsvector + ts_rank_cd, LIKE fallback,
    # plugin search via ILIKE).
    "adapters/postgres/search.py": 5,  # -3 #193 old-table search removed; +3 #181 search_entries (strict + natural + ILIKE); +1 #107 natural-mode OR-rank fallback (to_tsquery)
    # token-auth additive surface (token-auth additive plan).
    # tokens.py: mint INSERT, validate SELECT + UPDATE-touch, revoke UPDATE.
    "tokens.py": 4,
    # transport.py: /v1/claims INSERT into knowledge.
    "transport.py": 0,  # #251: /v1/claims goes through storage.insert_knowledge
}


SQL_EXEC_RE = re.compile(r"\.(execute|execute_write|executescript|executemany)\s*\(")


def _count_sql_sites(path: Path) -> int:
    if not path.exists():
        return 0
    return len(SQL_EXEC_RE.findall(path.read_text(encoding="utf-8")))


def test_inventory_file_exists():
    """The seam inventory must exist. MCM2-01 produces it."""
    assert INVENTORY.exists(), (
        f"docs/seam-inventory.md is missing. MCM2-01 says it must exist; "
        f"re-create it before any other Phase 0 work."
    )


def test_inventory_file_non_trivial():
    """The seam inventory must be substantive, not a stub."""
    content = INVENTORY.read_text(encoding="utf-8")
    # Sanity threshold: a real inventory has >100 lines and mentions every tool file.
    assert content.count("\n") > 100, "Inventory is too short — likely a stub."
    for tool_file in ["search.py", "knowledge.py", "rules.py", "relations.py", "session.py"]:
        assert tool_file in content, (
            f"Inventory does not mention {tool_file}; it should be cataloged."
        )


@pytest.mark.parametrize("rel_path,expected", sorted(EXPECTED_SQL_SITES_BY_FILE.items()))
def test_sql_site_count_per_file(rel_path: str, expected: int):
    """Each cataloged file's SQL-execution-site count is pinned to its
    inventory state.

    A new .execute() or .execute_write() call appearing in src/mcm_engine/
    without a corresponding inventory update will trip this test, by
    design.
    """
    actual = _count_sql_sites(SRC_DIR / rel_path)
    assert actual == expected, (
        f"\n  SQL site count drifted in src/mcm_engine/{rel_path}\n"
        f"  Expected (per inventory): {expected}\n"
        f"  Actual (in source):       {actual}\n"
        f"  Update docs/seam-inventory.md AND EXPECTED_SQL_SITES_BY_FILE together."
    )


def test_no_sql_in_unexpected_files():
    """No SQL execution outside the cataloged files in src/mcm_engine/.

    If this fails, either (a) new code introduced SQL where none was
    expected, or (b) the inventory missed a site. Either way, update both.
    """
    cataloged = set(EXPECTED_SQL_SITES_BY_FILE)
    surprises: list[tuple[str, int]] = []
    for py_file in sorted(SRC_DIR.rglob("*.py")):
        rel = str(py_file.relative_to(SRC_DIR))
        if rel in cataloged:
            continue
        n = _count_sql_sites(py_file)
        if n > 0:
            surprises.append((rel, n))
    assert not surprises, (
        "\n  Uncataloged SQL found in src/mcm_engine/:\n"
        + "\n".join(f"    {p}: {n} site(s)" for p, n in surprises)
        + "\n  Add to inventory and EXPECTED_SQL_SITES_BY_FILE, or remove the SQL."
    )
