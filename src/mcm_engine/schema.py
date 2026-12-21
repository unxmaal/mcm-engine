"""Core schema SQL and migration engine for MCM Engine."""
from __future__ import annotations

from .db import KnowledgeDB, log

CORE_VERSION = 32

# Unified entries (issue #179, 4.0 program #176): additive expand-step tables
# beside the four legacy tables. One row per (kind, id); facets_json carries
# the kind-specific named fields; one FTS5 index per kind over the common text columns.
# Executed on fresh installs and by the v17->v18 migration (idempotent).
ENTRIES_SCHEMA = """
CREATE TABLE IF NOT EXISTS entries (
    kind TEXT NOT NULL,
    id INTEGER NOT NULL,
    subkind TEXT,
    title TEXT NOT NULL,
    summary TEXT,
    body TEXT,
    tags TEXT,
    project TEXT,
    pinned INTEGER DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'active',
    superseded_by INTEGER,
    valid_until TEXT,
    hit_count INTEGER DEFAULT 0,
    last_hit_at TEXT,
    reinforcement_count INTEGER DEFAULT 0,
    created_at TEXT DEFAULT (datetime('now')),
    updated_at TEXT DEFAULT (datetime('now')),
    source_classification TEXT,
    facets_json TEXT,
    facets_text TEXT,
    PRIMARY KEY (kind, id)
);

CREATE TABLE IF NOT EXISTS entry_ids (
    kind TEXT PRIMARY KEY,
    next_id INTEGER NOT NULL
);
"""

ENTRY_KINDS = ("knowledge", "negative", "error", "rule")
_FTS_COLS = "title, summary, body, tags, facets_text"
_FTS_NEW = ", ".join(f"new.{c}" for c in _FTS_COLS.split(", "))
_FTS_OLD = ", ".join(f"old.{c}" for c in _FTS_COLS.split(", "))


def entries_fts_table(kind: str) -> str:
    return f"entries_{kind}_fts"


# One FTS5 index per kind (#192): bm25 uses whole-index term statistics, so a
# single index over all kinds ranks differently from the per-table indexes.
def _kind_index_sql(kind: str) -> str:
    fts = entries_fts_table(kind)
    return f"""
CREATE VIEW IF NOT EXISTS entries_{kind} AS
    SELECT id, {_FTS_COLS} FROM entries WHERE kind = '{kind}';

CREATE VIRTUAL TABLE IF NOT EXISTS {fts} USING fts5(
    {_FTS_COLS},
    content='entries_{kind}',
    content_rowid='id',
    tokenize='porter unicode61'
);

CREATE TRIGGER IF NOT EXISTS entries_{kind}_ai AFTER INSERT ON entries WHEN new.kind = '{kind}' BEGIN
    INSERT INTO {fts}(rowid, {_FTS_COLS}) VALUES (new.id, {_FTS_NEW});
END;

CREATE TRIGGER IF NOT EXISTS entries_{kind}_ad AFTER DELETE ON entries WHEN old.kind = '{kind}' BEGIN
    INSERT INTO {fts}({fts}, rowid, {_FTS_COLS}) VALUES ('delete', old.id, {_FTS_OLD});
END;

CREATE TRIGGER IF NOT EXISTS entries_{kind}_au AFTER UPDATE ON entries WHEN old.kind = '{kind}' BEGIN
    INSERT INTO {fts}({fts}, rowid, {_FTS_COLS}) VALUES ('delete', old.id, {_FTS_OLD});
    INSERT INTO {fts}(rowid, {_FTS_COLS}) VALUES (new.id, {_FTS_NEW});
END;
"""


ENTRIES_SCHEMA += "".join(_kind_index_sql(k) for k in ENTRY_KINDS)
ENTRIES_FTS_REBUILD = "".join(
    f"INSERT INTO {entries_fts_table(k)}({entries_fts_table(k)}) VALUES('rebuild');" for k in ENTRY_KINDS
)
_DROP_POOLED_FTS = """
    DROP TRIGGER IF EXISTS entries_ai;
    DROP TRIGGER IF EXISTS entries_ad;
    DROP TRIGGER IF EXISTS entries_au;
    DROP TABLE IF EXISTS entries_fts;
"""

# Full schema for fresh installs (creates everything at latest version)
# Each old table name is left as a read-only view of `entries` in the old
# column shape (#193). A query written against an old table still reads, and
# a 4.x build pointed at this store fails on the view before it can rebuild
# `entries` from tables that are no longer there.
ENTRY_STATUSES = ("active", "superseded")


def _quoted(values: tuple[str, ...]) -> str:
    return ", ".join(f"'{v}'" for v in values)


# What the database enforces about entries and relations (#272). Triggers, not
# table constraints: SQLite cannot add a constraint to a table that exists, and
# a new store and a migrated one must have the same shape.
_ENTRY_CHECKS = f"""
    SELECT RAISE(ABORT, 'entries: kind is not an entry kind')
        WHERE NEW.kind NOT IN ({_quoted(ENTRY_KINDS)});
    SELECT RAISE(ABORT, 'entries: status is not a known status')
        WHERE NEW.status IS NULL OR NEW.status NOT IN ({_quoted(ENTRY_STATUSES)});
    SELECT RAISE(ABORT, 'entries: facets_json is not a JSON object')
        WHERE NEW.facets_json IS NOT NULL AND CASE WHEN json_valid(NEW.facets_json)
            THEN json_type(NEW.facets_json) != 'object' ELSE 1 END;
    SELECT RAISE(ABORT, 'entries: created_at and updated_at are required')
        WHERE NEW.created_at IS NULL OR NEW.updated_at IS NULL;
    SELECT RAISE(ABORT, 'entries: superseded_by names no entry of this kind')
        WHERE NEW.superseded_by IS NOT NULL AND NEW.superseded_by != NEW.id AND NOT EXISTS (
            SELECT 1 FROM entries WHERE kind = NEW.kind AND id = NEW.superseded_by);
"""
_RELATION_CHECKS = """
    SELECT RAISE(ABORT, 'relations: source names no entry') WHERE NOT EXISTS (
        SELECT 1 FROM entries WHERE kind = NEW.source_type AND id = NEW.source_id);
    SELECT RAISE(ABORT, 'relations: target names no entry') WHERE NOT EXISTS (
        SELECT 1 FROM entries WHERE kind = NEW.target_type AND id = NEW.target_id);
"""
# The quarantine statements (#275), the same text on both backends; {p} is the
# adapter's parameter mark.
QUARANTINE_PUT = ("INSERT INTO quarantine (kind, id, doc, recalled_at, recalled_by, reason) "
                  "VALUES ({p}, {p}, {p}, {p}, {p}, {p})")
QUARANTINE_ONE = "SELECT * FROM quarantine WHERE kind = {p} AND id = {p}"
QUARANTINE_ALL = "SELECT * FROM quarantine ORDER BY recalled_at, kind, id"
QUARANTINE_FILED = "UPDATE quarantine SET issue_ref = {p}, filed_at = {p} WHERE kind = {p} AND id = {p}"
QUARANTINE_ERASE = "UPDATE quarantine SET doc = NULL, erased_at = {p} WHERE kind = {p} AND id = {p}"
QUARANTINE_DROP = "DELETE FROM quarantine WHERE kind = {p} AND id = {p}"
PREDECESSORS_SQL = "SELECT id FROM entries WHERE kind = {p} AND superseded_by = {p} ORDER BY id"
RELATIONS_OF_SQL = ("SELECT source_type, source_id, target_type, target_id, relation, note "
                    "FROM relations WHERE (source_type = {p} AND source_id = {p}) "
                    "OR (target_type = {p} AND target_id = {p}) ORDER BY id")

# What integrity.inspect reads, the same text on both backends.
INTEGRITY_ENTRIES_SQL = ("SELECT kind, id, status, superseded_by, created_at, updated_at, "
                         "facets_json FROM entries ORDER BY kind, id")
INTEGRITY_RELATIONS_SQL = ("SELECT id, source_type, source_id, target_type, target_id "
                           "FROM relations ORDER BY id")
VERSION_SQL = "SELECT version FROM _mcm_versions WHERE component = 'core'"
INTEGRITY_TRIGGERS: dict[str, str] = {
    "entries_check_bi": f"BEFORE INSERT ON entries BEGIN {_ENTRY_CHECKS} END",
    "entries_check_bu": f"BEFORE UPDATE ON entries BEGIN {_ENTRY_CHECKS} END",
    "relations_check_bi": f"BEFORE INSERT ON relations BEGIN {_RELATION_CHECKS} END",
    "relations_check_bu": f"BEFORE UPDATE ON relations BEGIN {_RELATION_CHECKS} END",
    "entries_refs_ad": """AFTER DELETE ON entries BEGIN
    UPDATE entries SET superseded_by = NULL WHERE kind = OLD.kind AND superseded_by = OLD.id;
    DELETE FROM relations WHERE (source_type = OLD.kind AND source_id = OLD.id)
        OR (target_type = OLD.kind AND target_id = OLD.id);
    END""",
}

OLD_SHAPE_VIEWS: dict[str, str] = {
    "knowledge": (
        "SELECT id, title AS topic, subkind AS kind, summary, body AS detail, tags, project, "
        "json_extract(facets_json, '$.rationale') AS rationale, json_extract(facets_json, "
        "'$.alternatives') AS alternatives, json_extract(facets_json, "
        "'$.references') AS refs_json, hit_count, last_hit_at, reinforcement_count, pinned, "
        "created_at, updated_at, source_classification, status, superseded_by, valid_until, "
        "json_extract(facets_json, '$.subject_keys') AS subject_keys, "
        "json_extract(facets_json, '$.governance_tags') AS governance_tags, "
        "json_extract(facets_json, '$.scope') AS scope, json_extract(facets_json, "
        "'$.provenance') AS provenance FROM entries WHERE kind = 'knowledge'"
    ),
    "negative_knowledge": (
        "SELECT id, title AS category, summary AS what_failed, json_extract(facets_json, "
        "'$.why_failed') AS why_failed, json_extract(facets_json, "
        "'$.correct_approach') AS correct_approach, COALESCE(json_extract(facets_json, "
        "'$.severity'), 'normal') AS severity, project, pinned, created_at, "
        "source_classification FROM entries WHERE kind = 'negative'"
    ),
    "errors": (
        "SELECT id, title AS pattern, json_extract(facets_json, '$.context') AS context, "
        "json_extract(facets_json, '$.root_cause') AS root_cause, json_extract(facets_json, "
        "'$.fix') AS fix, tags, project, pinned, created_at, "
        "source_classification FROM entries WHERE kind = 'error'"
    ),
    "rules": (
        "SELECT id, title, tags AS keywords, json_extract(facets_json, "
        "'$.file_path') AS file_path, summary AS description, json_extract(facets_json, "
        "'$.category') AS category, hit_count, last_hit_at, reinforcement_count, pinned, "
        "json_extract(facets_json, '$.content_hash') AS content_hash, "
        "COALESCE(json_extract(facets_json, '$.archived'), 0) AS archived, "
        "json_extract(facets_json, '$.archived_at') AS archived_at, created_at, updated_at, "
        "body AS content, json_extract(facets_json, '$.created_by') AS created_by, "
        "json_extract(facets_json, '$.updated_by') AS updated_by, "
        "COALESCE(json_extract(facets_json, '$.correct_count'), 0) AS correct_count, "
        "COALESCE(json_extract(facets_json, '$.incorrect_count'), 0) AS incorrect_count, "
        "valid_until, superseded_by, status, COALESCE(json_extract(facets_json, "
        "'$.importance'), 0) AS importance, COALESCE(json_extract(facets_json, '$.scope'), "
        "'conditional') AS scope, subkind AS kind, "
        "source_classification FROM entries WHERE kind = 'rule'"
    ),
}


# The four tables 4.x kept beside `entries`, with their indexes (#193). No new
# store gets them; migrate_core leaves an old store's copies for the adapter's
# one-time contract step to check and drop.
LEGACY_SCHEMA = """
-- Core knowledge table
CREATE TABLE IF NOT EXISTS knowledge (
    id INTEGER PRIMARY KEY,
    topic TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'finding',
    summary TEXT NOT NULL,
    detail TEXT,
    tags TEXT,
    project TEXT,
    rationale TEXT,
    alternatives TEXT,
    refs_json TEXT,
    hit_count INTEGER DEFAULT 0,
    last_hit_at TEXT,
    reinforcement_count INTEGER DEFAULT 0,
    pinned INTEGER DEFAULT 0,
    created_at TEXT DEFAULT (datetime('now')),
    updated_at TEXT DEFAULT (datetime('now')),
    -- v13: optional source-assigned data-classification label (issue #105).
    -- Free-form; the engine carries it, never interprets it. Not FTS-indexed.
    source_classification TEXT,
    -- v14: knowledge lifecycle (issue #111). status 'active' | 'superseded';
    -- superseded_by points at the replacement finding. Superseded rows drop out
    -- of default search but stay inspectable (get_entry / include_archived).
    -- Not FTS-indexed, mirroring the rules lifecycle columns.
    status TEXT NOT NULL DEFAULT 'active',
    superseded_by INTEGER,
    -- v16: forward-dated validity. When set and in the past, search tags the
    -- row [EXPIRED] and sinks its rank (distinct from the recency [STALE] tag:
    -- "expired by validity" vs "stale by disuse"). Mirrors rules.valid_until.
    -- Not FTS-indexed.
    valid_until TEXT,
    -- v21: claim axes (issue #251), JSON text except scope. Not FTS-indexed.
    subject_keys TEXT,
    governance_tags TEXT,
    scope TEXT,
    provenance TEXT
);

-- What doesn't work
CREATE TABLE IF NOT EXISTS negative_knowledge (
    id INTEGER PRIMARY KEY,
    category TEXT NOT NULL,
    what_failed TEXT NOT NULL,
    why_failed TEXT,
    correct_approach TEXT,
    severity TEXT DEFAULT 'normal',
    project TEXT,
    pinned INTEGER DEFAULT 0,
    created_at TEXT DEFAULT (datetime('now')),
    source_classification TEXT
);

-- Error patterns and fixes
CREATE TABLE IF NOT EXISTS errors (
    id INTEGER PRIMARY KEY,
    pattern TEXT NOT NULL,
    context TEXT,
    root_cause TEXT,
    fix TEXT,
    tags TEXT,
    project TEXT,
    pinned INTEGER DEFAULT 0,
    created_at TEXT DEFAULT (datetime('now')),
    source_classification TEXT
);

-- FTS5 indexes
CREATE VIRTUAL TABLE IF NOT EXISTS knowledge_fts USING fts5(
    topic, kind, summary, detail, tags,
    content='knowledge',
    content_rowid='id',
    tokenize='porter unicode61'
);

CREATE VIRTUAL TABLE IF NOT EXISTS negative_fts USING fts5(
    category, what_failed, why_failed, correct_approach,
    content='negative_knowledge',
    content_rowid='id',
    tokenize='porter unicode61'
);

CREATE VIRTUAL TABLE IF NOT EXISTS errors_fts USING fts5(
    pattern, context, root_cause, fix, tags,
    content='errors',
    content_rowid='id',
    tokenize='porter unicode61'
);

-- Triggers: knowledge FTS sync
CREATE TRIGGER IF NOT EXISTS knowledge_ai AFTER INSERT ON knowledge BEGIN
    INSERT INTO knowledge_fts(rowid, topic, kind, summary, detail, tags)
    VALUES (new.id, new.topic, new.kind, new.summary, new.detail, new.tags);
END;

CREATE TRIGGER IF NOT EXISTS knowledge_ad AFTER DELETE ON knowledge BEGIN
    INSERT INTO knowledge_fts(knowledge_fts, rowid, topic, kind, summary, detail, tags)
    VALUES ('delete', old.id, old.topic, old.kind, old.summary, old.detail, old.tags);
END;

CREATE TRIGGER IF NOT EXISTS knowledge_au AFTER UPDATE ON knowledge BEGIN
    INSERT INTO knowledge_fts(knowledge_fts, rowid, topic, kind, summary, detail, tags)
    VALUES ('delete', old.id, old.topic, old.kind, old.summary, old.detail, old.tags);
    INSERT INTO knowledge_fts(rowid, topic, kind, summary, detail, tags)
    VALUES (new.id, new.topic, new.kind, new.summary, new.detail, new.tags);
END;

-- Triggers: negative_knowledge FTS sync
CREATE TRIGGER IF NOT EXISTS negative_ai AFTER INSERT ON negative_knowledge BEGIN
    INSERT INTO negative_fts(rowid, category, what_failed, why_failed, correct_approach)
    VALUES (new.id, new.category, new.what_failed, new.why_failed, new.correct_approach);
END;

CREATE TRIGGER IF NOT EXISTS negative_ad AFTER DELETE ON negative_knowledge BEGIN
    INSERT INTO negative_fts(negative_fts, rowid, category, what_failed, why_failed, correct_approach)
    VALUES ('delete', old.id, old.category, old.what_failed, old.why_failed, old.correct_approach);
END;

CREATE TRIGGER IF NOT EXISTS negative_au AFTER UPDATE ON negative_knowledge BEGIN
    INSERT INTO negative_fts(negative_fts, rowid, category, what_failed, why_failed, correct_approach)
    VALUES ('delete', old.id, old.category, old.what_failed, old.why_failed, old.correct_approach);
    INSERT INTO negative_fts(rowid, category, what_failed, why_failed, correct_approach)
    VALUES (new.id, new.category, new.what_failed, new.why_failed, new.correct_approach);
END;

-- Triggers: errors FTS sync
CREATE TRIGGER IF NOT EXISTS errors_ai AFTER INSERT ON errors BEGIN
    INSERT INTO errors_fts(rowid, pattern, context, root_cause, fix, tags)
    VALUES (new.id, new.pattern, new.context, new.root_cause, new.fix, new.tags);
END;

CREATE TRIGGER IF NOT EXISTS errors_ad AFTER DELETE ON errors BEGIN
    INSERT INTO errors_fts(errors_fts, rowid, pattern, context, root_cause, fix, tags)
    VALUES ('delete', old.id, old.pattern, old.context, old.root_cause, old.fix, old.tags);
END;

CREATE TRIGGER IF NOT EXISTS errors_au AFTER UPDATE ON errors BEGIN
    INSERT INTO errors_fts(errors_fts, rowid, pattern, context, root_cause, fix, tags)
    VALUES ('delete', old.id, old.pattern, old.context, old.root_cause, old.fix, old.tags);
    INSERT INTO errors_fts(rowid, pattern, context, root_cause, fix, tags)
    VALUES (new.id, new.pattern, new.context, new.root_cause, new.fix, new.tags);
END;

-- External rules (file-backed knowledge)
-- v7: content_hash + archived columns support the watcher cascade (MCM2-23).
-- v8: content (full body) + created_by/updated_by attribution (issue #10).
CREATE TABLE IF NOT EXISTS rules (
    id INTEGER PRIMARY KEY,
    title TEXT NOT NULL,
    keywords TEXT NOT NULL,
    file_path TEXT,
    description TEXT,
    category TEXT,
    hit_count INTEGER DEFAULT 0,
    last_hit_at TEXT,
    reinforcement_count INTEGER DEFAULT 0,
    pinned INTEGER DEFAULT 0,
    content_hash TEXT,
    archived INTEGER DEFAULT 0,
    archived_at TEXT,
    created_at TEXT DEFAULT (datetime('now')),
    updated_at TEXT DEFAULT (datetime('now')),
    content TEXT,
    created_by TEXT,
    updated_by TEXT,
    -- v9: correctness axis + supersession (issue #21). None are FTS-indexed.
    correct_count INTEGER DEFAULT 0,
    incorrect_count INTEGER DEFAULT 0,
    valid_until TEXT,
    superseded_by INTEGER,
    status TEXT DEFAULT 'active',
    -- v11: rule hierarchy axes (issue #64). Not FTS-indexed. Conservative
    -- defaults: a fresh rule is a low-importance, situational fact.
    importance INTEGER DEFAULT 0,
    scope TEXT DEFAULT 'conditional',
    kind TEXT DEFAULT 'fact',
    -- v13: optional source-assigned data-classification label (issue #105).
    source_classification TEXT
);

-- The FTS column is named `content` to match the rules.content column
-- (external-content FTS5 reads each column from the like-named base
-- column). The bare `content` column and the `content='rules'` option
-- are disambiguated by the `=` — verified against sqlite fts5.
CREATE VIRTUAL TABLE IF NOT EXISTS rules_fts USING fts5(
    title, keywords, description, category, content,
    content='rules',
    content_rowid='id',
    tokenize='porter unicode61'
);

-- Triggers: rules FTS sync
CREATE TRIGGER IF NOT EXISTS rules_ai AFTER INSERT ON rules BEGIN
    INSERT INTO rules_fts(rowid, title, keywords, description, category, content)
    VALUES (new.id, new.title, new.keywords, new.description, new.category, new.content);
END;

CREATE TRIGGER IF NOT EXISTS rules_ad AFTER DELETE ON rules BEGIN
    INSERT INTO rules_fts(rules_fts, rowid, title, keywords, description, category, content)
    VALUES ('delete', old.id, old.title, old.keywords, old.description, old.category, old.content);
END;

CREATE TRIGGER IF NOT EXISTS rules_au AFTER UPDATE ON rules BEGIN
    INSERT INTO rules_fts(rules_fts, rowid, title, keywords, description, category, content)
    VALUES ('delete', old.id, old.title, old.keywords, old.description, old.category, old.content);
    INSERT INTO rules_fts(rowid, title, keywords, description, category, content)
    VALUES (new.id, new.title, new.keywords, new.description, new.category, new.content);
END;
"""

CORE_SCHEMA = """
-- Session handoffs
CREATE TABLE IF NOT EXISTS sessions (
    id INTEGER PRIMARY KEY,
    status TEXT NOT NULL,
    current_task TEXT,
    findings_summary TEXT,
    next_steps TEXT,
    blockers TEXT,
    context_snapshot TEXT,
    created_at TEXT DEFAULT (datetime('now')),
    principal TEXT,
    workspace TEXT,
    claims TEXT
);

-- Per-session efficiency telemetry (v15). One row per Claude Code session,
-- keyed on the harness session id (there is no mcm session id until handoff).
-- DIAGNOSTIC ONLY — never an optimization target (Goodhart). Real token counts
-- come from parsing the session transcript, kept distinct from token_ledger
-- (a chars/4 KB-value heuristic).
CREATE TABLE IF NOT EXISTS session_metrics (
    id INTEGER PRIMARY KEY,
    cc_session_id TEXT NOT NULL UNIQUE,
    project TEXT,
    first_seen_at TEXT,
    ended_at TEXT DEFAULT (datetime('now')),
    out_tokens INTEGER DEFAULT 0,
    in_tokens INTEGER DEFAULT 0,
    cache_read_tokens INTEGER DEFAULT 0,
    cache_write_tokens INTEGER DEFAULT 0,
    loc_added INTEGER DEFAULT 0,
    loc_removed INTEGER DEFAULT 0,
    loc_churned INTEGER DEFAULT 0,
    comment_lines_added INTEGER DEFAULT 0,
    code_lines_added INTEGER DEFAULT 0,
    edit_cycles_max INTEGER DEFAULT 0,
    fixation_events INTEGER DEFAULT 0,
    tool_failures INTEGER DEFAULT 0,
    extras_json TEXT,
    created_at TEXT DEFAULT (datetime('now'))
);

-- Schema version tracking (core + plugins)
CREATE TABLE IF NOT EXISTS _mcm_versions (
    component TEXT PRIMARY KEY,
    version INTEGER NOT NULL,
    updated_at TEXT DEFAULT (datetime('now'))
);

-- Append-only audit log of rule state changes (issue #10). rule_id is
-- intentionally NOT a foreign key: events outlive the rule they describe.
CREATE TABLE IF NOT EXISTS rule_events (
    id INTEGER PRIMARY KEY,
    rule_id INTEGER NOT NULL,
    event_type TEXT NOT NULL,
    actor TEXT NOT NULL DEFAULT 'nobody',
    at TEXT NOT NULL DEFAULT (datetime('now')),
    content_hash TEXT,
    source_repo TEXT,
    source_ref TEXT,
    source_commit TEXT,
    note TEXT
);
CREATE INDEX IF NOT EXISTS idx_rule_events_rule_at ON rule_events (rule_id, at DESC);

-- v9: append-only per-outcome ledger (issue #21). Stores (actor, passed)
-- only — trust weight is applied at rank time (late-binding), never persisted.
-- v26 (#232): kind says which kind of entry rule_id names; the column keeps
-- its name so a store written by an earlier version needs no rewrite.
CREATE TABLE IF NOT EXISTS rule_outcomes (
    id INTEGER PRIMARY KEY,
    rule_id INTEGER NOT NULL,
    actor TEXT NOT NULL DEFAULT 'nobody',
    passed INTEGER NOT NULL,
    at TEXT NOT NULL DEFAULT (datetime('now')),
    kind TEXT NOT NULL DEFAULT 'rule'
);
CREATE INDEX IF NOT EXISTS idx_rule_outcomes_rule ON rule_outcomes (rule_id);

-- v10: token ledger (issue #37) — tokens saved on reads, spent on writes.
CREATE TABLE IF NOT EXISTS token_ledger (
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL,
    tokens INTEGER NOT NULL,
    at TEXT NOT NULL DEFAULT (datetime('now'))
);

-- Recalled entries, out of entries (#275). doc is NULL once erased.
CREATE TABLE IF NOT EXISTS quarantine (
    kind TEXT NOT NULL,
    id INTEGER NOT NULL,
    doc TEXT,
    recalled_at TEXT NOT NULL,
    recalled_by TEXT NOT NULL DEFAULT 'nobody',
    reason TEXT,
    issue_ref TEXT,
    filed_at TEXT,
    erased_at TEXT,
    PRIMARY KEY (kind, id)
);

-- Typed relationships between knowledge entries
CREATE TABLE IF NOT EXISTS relations (
    id INTEGER PRIMARY KEY,
    source_type TEXT NOT NULL,  -- 'knowledge', 'error', 'rule', 'negative'
    source_id INTEGER NOT NULL,
    target_type TEXT NOT NULL,
    target_id INTEGER NOT NULL,
    relation TEXT NOT NULL,     -- 'fixes','causes','supersedes','contradicts','related','depends_on'
    note TEXT,
    created_at TEXT DEFAULT (datetime('now')),
    UNIQUE(source_type, source_id, target_type, target_id, relation)
);

CREATE INDEX IF NOT EXISTS idx_relations_source
    ON relations(source_type, source_id);
CREATE INDEX IF NOT EXISTS idx_relations_target
    ON relations(target_type, target_id);

-- v27 (#404): who made a link and in which run. A row names its link by the
-- five columns, not by relations.id, which SQLite reuses; it has no foreign
-- key and outlives its relation.
CREATE TABLE IF NOT EXISTS relation_origins (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_type TEXT NOT NULL,
    source_id INTEGER NOT NULL,
    target_type TEXT NOT NULL,
    target_id INTEGER NOT NULL,
    relation TEXT NOT NULL,
    origin TEXT NOT NULL,
    run_id TEXT NOT NULL,
    source_rev TEXT,
    target_rev TEXT,
    created_at TEXT DEFAULT (datetime('now')),
    ended_reason TEXT,
    ended_at TEXT,
    answered_by TEXT
);
CREATE INDEX IF NOT EXISTS idx_relation_origins_run ON relation_origins (run_id);
CREATE INDEX IF NOT EXISTS idx_relation_origins_link
    ON relation_origins (source_type, source_id, target_type, target_id, relation);

-- v28 (#404): what a judge answered for a note (source) and a problem
-- (target). No foreign key: a row whose entry is gone is ignored by its reader.
CREATE TABLE IF NOT EXISTS ruminate_verdicts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_type TEXT NOT NULL,
    source_id INTEGER NOT NULL,
    target_type TEXT NOT NULL,
    target_id INTEGER NOT NULL,
    judge TEXT NOT NULL,
    verdict TEXT NOT NULL,
    source_rev TEXT NOT NULL,
    target_rev TEXT NOT NULL,
    run_id TEXT,
    created_at TEXT DEFAULT (datetime('now')),
    answered_by TEXT,
    UNIQUE(source_type, source_id, target_type, target_id, judge)
);

-- v29 (#438): enrolled clients by the pin of their key, and single-use pairing
-- tokens kept as a hash. Times are whole seconds since 1970, given by the caller.
CREATE TABLE IF NOT EXISTS clients (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    spki TEXT NOT NULL UNIQUE,
    enrolled_at INTEGER NOT NULL,
    last_seen_at INTEGER,
    revoked_at INTEGER,
    admin INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS pairing_tokens (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tid TEXT NOT NULL UNIQUE,
    secret_hash TEXT NOT NULL,
    name TEXT NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL,
    used_at INTEGER,
    client_id INTEGER
);

-- v30 (#455): requests counted by the path they came in on. No address, no client, no text.
CREATE TABLE IF NOT EXISTS link_use (
    path TEXT PRIMARY KEY,
    requests INTEGER NOT NULL DEFAULT 0,
    last_seen_at INTEGER,
    since INTEGER NOT NULL
);

-- Numbered mid-session checkpoints
CREATE TABLE IF NOT EXISTS snapshots (
    id INTEGER PRIMARY KEY,
    session_id INTEGER,
    sequence_num INTEGER NOT NULL,
    goal TEXT,
    progress TEXT,
    open_questions TEXT,
    blockers TEXT,
    next_steps TEXT,
    active_files TEXT,
    key_decisions TEXT,
    created_at TEXT DEFAULT (datetime('now')),
    claims TEXT,
    FOREIGN KEY (session_id) REFERENCES sessions(id)
);
CREATE INDEX IF NOT EXISTS idx_snapshots_session ON snapshots(session_id, sequence_num);
"""


def _has_column(db: KnowledgeDB, table: str, column: str) -> bool:
    """Check if a column exists in a table."""
    cols = db.execute(f"PRAGMA table_info({table})").fetchall()
    return any(row[1] == column for row in cols)


# Incremental migrations: (from_version) -> callable
# Each function upgrades from version N to N+1.
def _migrate_v1_to_v2(db: KnowledgeDB) -> None:
    """v1 -> v2: Add rules table, FTS5, and triggers.

    CREATE IF NOT EXISTS handles this idempotently — the tables/triggers
    were already applied by CORE_SCHEMA executescript.
    """
    log("Migration v1->v2: rules table (applied via CORE_SCHEMA)")


def _migrate_v2_to_v3(db: KnowledgeDB) -> None:
    """v2 -> v3: Add last_hit_at columns to knowledge and rules."""
    if not _has_column(db, "knowledge", "last_hit_at"):
        db.execute_write("ALTER TABLE knowledge ADD COLUMN last_hit_at TEXT")
        log("Migration v2->v3: added knowledge.last_hit_at")

    if not _has_column(db, "rules", "last_hit_at"):
        db.execute_write("ALTER TABLE rules ADD COLUMN last_hit_at TEXT")
        log("Migration v2->v3: added rules.last_hit_at")

    db.commit()


def _migrate_v3_to_v4(db: KnowledgeDB) -> None:
    """v3 -> v4: Add relations table for typed edges between knowledge entries.

    CREATE IF NOT EXISTS handles this idempotently — already applied by CORE_SCHEMA.
    """
    log("Migration v3->v4: relations table (applied via CORE_SCHEMA)")


def _migrate_v4_to_v5(db: KnowledgeDB) -> None:
    """v4 -> v5: Add reinforcement, pinning, snapshots, project scoping."""
    # knowledge: reinforcement_count, pinned
    if not _has_column(db, "knowledge", "reinforcement_count"):
        db.execute_write("ALTER TABLE knowledge ADD COLUMN reinforcement_count INTEGER DEFAULT 0")
        log("Migration v4->v5: added knowledge.reinforcement_count")
    if not _has_column(db, "knowledge", "pinned"):
        db.execute_write("ALTER TABLE knowledge ADD COLUMN pinned INTEGER DEFAULT 0")
        log("Migration v4->v5: added knowledge.pinned")

    # negative_knowledge: pinned
    if not _has_column(db, "negative_knowledge", "pinned"):
        db.execute_write("ALTER TABLE negative_knowledge ADD COLUMN pinned INTEGER DEFAULT 0")
        log("Migration v4->v5: added negative_knowledge.pinned")

    # errors: pinned
    if not _has_column(db, "errors", "pinned"):
        db.execute_write("ALTER TABLE errors ADD COLUMN pinned INTEGER DEFAULT 0")
        log("Migration v4->v5: added errors.pinned")

    # rules: reinforcement_count, pinned
    if not _has_column(db, "rules", "reinforcement_count"):
        db.execute_write("ALTER TABLE rules ADD COLUMN reinforcement_count INTEGER DEFAULT 0")
        log("Migration v4->v5: added rules.reinforcement_count")
    if not _has_column(db, "rules", "pinned"):
        db.execute_write("ALTER TABLE rules ADD COLUMN pinned INTEGER DEFAULT 0")
        log("Migration v4->v5: added rules.pinned")

    # snapshots table — CREATE IF NOT EXISTS handles idempotency via CORE_SCHEMA
    log("Migration v4->v5: snapshots table (applied via CORE_SCHEMA)")

    db.commit()


def _migrate_v5_to_v6(db: KnowledgeDB) -> None:
    """v5 -> v6: Add porter stemmer to all FTS5 indexes.

    FTS5 virtual tables cannot be ALTERed to change tokenizers.
    Drop and recreate each FTS table with 'porter unicode61', then rebuild
    the index from the content tables. Data tables are untouched.
    """
    fts_tables = [
        ("knowledge_fts", "knowledge",
         "topic, kind, summary, detail, tags", "knowledge"),
        ("negative_fts", "negative_knowledge",
         "category, what_failed, why_failed, correct_approach", "negative"),
        ("errors_fts", "errors",
         "pattern, context, root_cause, fix, tags", "errors"),
        ("rules_fts", "rules",
         "title, keywords, description, category", "rules"),
    ]

    for fts_table, content_table, columns, trigger_prefix in fts_tables:
        # Drop old triggers
        for suffix in ["ai", "ad", "au"]:
            db.execute_write(f"DROP TRIGGER IF EXISTS {trigger_prefix}_{suffix}")

        # Drop and recreate FTS table with porter stemmer
        db.execute_write(f"DROP TABLE IF EXISTS {fts_table}")
        db.execute_write(
            f"CREATE VIRTUAL TABLE {fts_table} USING fts5("
            f"  {columns},"
            f"  content='{content_table}',"
            f"  content_rowid='id',"
            f"  tokenize='porter unicode61'"
            f")"
        )

        # Rebuild FTS index from content table
        db.execute_write(f"INSERT INTO {fts_table}({fts_table}) VALUES('rebuild')")
        log(f"Migration v5->v6: rebuilt {fts_table} with porter stemmer")

    # Recreate triggers (same SQL as CORE_SCHEMA, now against porter-tokenized tables)

    # knowledge triggers
    db.execute_write("""CREATE TRIGGER knowledge_ai AFTER INSERT ON knowledge BEGIN
        INSERT INTO knowledge_fts(rowid, topic, kind, summary, detail, tags)
        VALUES (new.id, new.topic, new.kind, new.summary, new.detail, new.tags);
    END""")
    db.execute_write("""CREATE TRIGGER knowledge_ad AFTER DELETE ON knowledge BEGIN
        INSERT INTO knowledge_fts(knowledge_fts, rowid, topic, kind, summary, detail, tags)
        VALUES ('delete', old.id, old.topic, old.kind, old.summary, old.detail, old.tags);
    END""")
    db.execute_write("""CREATE TRIGGER knowledge_au AFTER UPDATE ON knowledge BEGIN
        INSERT INTO knowledge_fts(knowledge_fts, rowid, topic, kind, summary, detail, tags)
        VALUES ('delete', old.id, old.topic, old.kind, old.summary, old.detail, old.tags);
        INSERT INTO knowledge_fts(rowid, topic, kind, summary, detail, tags)
        VALUES (new.id, new.topic, new.kind, new.summary, new.detail, new.tags);
    END""")

    # negative_knowledge triggers
    db.execute_write("""CREATE TRIGGER negative_ai AFTER INSERT ON negative_knowledge BEGIN
        INSERT INTO negative_fts(rowid, category, what_failed, why_failed, correct_approach)
        VALUES (new.id, new.category, new.what_failed, new.why_failed, new.correct_approach);
    END""")
    db.execute_write("""CREATE TRIGGER negative_ad AFTER DELETE ON negative_knowledge BEGIN
        INSERT INTO negative_fts(negative_fts, rowid, category, what_failed, why_failed, correct_approach)
        VALUES ('delete', old.id, old.category, old.what_failed, old.why_failed, old.correct_approach);
    END""")
    db.execute_write("""CREATE TRIGGER negative_au AFTER UPDATE ON negative_knowledge BEGIN
        INSERT INTO negative_fts(negative_fts, rowid, category, what_failed, why_failed, correct_approach)
        VALUES ('delete', old.id, old.category, old.what_failed, old.why_failed, old.correct_approach);
        INSERT INTO negative_fts(rowid, category, what_failed, why_failed, correct_approach)
        VALUES (new.id, new.category, new.what_failed, new.why_failed, new.correct_approach);
    END""")

    # errors triggers
    db.execute_write("""CREATE TRIGGER errors_ai AFTER INSERT ON errors BEGIN
        INSERT INTO errors_fts(rowid, pattern, context, root_cause, fix, tags)
        VALUES (new.id, new.pattern, new.context, new.root_cause, new.fix, new.tags);
    END""")
    db.execute_write("""CREATE TRIGGER errors_ad AFTER DELETE ON errors BEGIN
        INSERT INTO errors_fts(errors_fts, rowid, pattern, context, root_cause, fix, tags)
        VALUES ('delete', old.id, old.pattern, old.context, old.root_cause, old.fix, old.tags);
    END""")
    db.execute_write("""CREATE TRIGGER errors_au AFTER UPDATE ON errors BEGIN
        INSERT INTO errors_fts(errors_fts, rowid, pattern, context, root_cause, fix, tags)
        VALUES ('delete', old.id, old.pattern, old.context, old.root_cause, old.fix, old.tags);
        INSERT INTO errors_fts(rowid, pattern, context, root_cause, fix, tags)
        VALUES (new.id, new.pattern, new.context, new.root_cause, new.fix, new.tags);
    END""")

    # rules triggers
    db.execute_write("""CREATE TRIGGER rules_ai AFTER INSERT ON rules BEGIN
        INSERT INTO rules_fts(rowid, title, keywords, description, category)
        VALUES (new.id, new.title, new.keywords, new.description, new.category);
    END""")
    db.execute_write("""CREATE TRIGGER rules_ad AFTER DELETE ON rules BEGIN
        INSERT INTO rules_fts(rules_fts, rowid, title, keywords, description, category)
        VALUES ('delete', old.id, old.title, old.keywords, old.description, old.category);
    END""")
    db.execute_write("""CREATE TRIGGER rules_au AFTER UPDATE ON rules BEGIN
        INSERT INTO rules_fts(rules_fts, rowid, title, keywords, description, category)
        VALUES ('delete', old.id, old.title, old.keywords, old.description, old.category);
        INSERT INTO rules_fts(rowid, title, keywords, description, category)
        VALUES (new.id, new.title, new.keywords, new.description, new.category);
    END""")

    db.commit()


def _migrate_v6_to_v7(db: KnowledgeDB) -> None:
    """v6 -> v7: Add watcher-cascade columns to rules.

    The watcher (MCM2-23) writes `content_hash` per file so engine-initiated
    writes can short-circuit the cascade as no-ops; soft-deletes via
    `archived` + `archived_at` replace the v6 hard DELETE on orphan removal.
    """
    if not _has_column(db, "rules", "content_hash"):
        db.execute_write("ALTER TABLE rules ADD COLUMN content_hash TEXT")
        log("Migration v6->v7: added rules.content_hash")
    if not _has_column(db, "rules", "archived"):
        db.execute_write("ALTER TABLE rules ADD COLUMN archived INTEGER DEFAULT 0")
        log("Migration v6->v7: added rules.archived")
    if not _has_column(db, "rules", "archived_at"):
        db.execute_write("ALTER TABLE rules ADD COLUMN archived_at TEXT")
        log("Migration v6->v7: added rules.archived_at")
    db.commit()


def _migrate_v7_to_v8(db: KnowledgeDB) -> None:
    """v7 -> v8: rule provenance + full content (issue #10).

    Adds rules.content / created_by / updated_by, rebuilds rules_fts with
    the content column (and its triggers), and creates the append-only
    rule_events audit table. Existing rules get NULL content/attribution —
    no backfill; pre-v8 history is honestly unattributed. No rule_events
    rows are invented for existing rules.
    """
    if not _has_column(db, "rules", "content"):
        db.execute_write("ALTER TABLE rules ADD COLUMN content TEXT")
        log("Migration v7->v8: added rules.content")
    if not _has_column(db, "rules", "created_by"):
        db.execute_write("ALTER TABLE rules ADD COLUMN created_by TEXT")
        log("Migration v7->v8: added rules.created_by")
    if not _has_column(db, "rules", "updated_by"):
        db.execute_write("ALTER TABLE rules ADD COLUMN updated_by TEXT")
        log("Migration v7->v8: added rules.updated_by")

    # Rebuild rules_fts to include the content column. FTS5 vtables can't
    # be ALTERed to add a column — drop triggers + vtable, recreate with
    # content, rebuild from the (now content-bearing) rules table. The
    # triggers MUST be recreated with the new column list or live
    # inserts/updates would silently stop indexing content.
    for suffix in ("ai", "ad", "au"):
        db.execute_write(f"DROP TRIGGER IF EXISTS rules_{suffix}")
    db.execute_write("DROP TABLE IF EXISTS rules_fts")
    db.execute_write(
        "CREATE VIRTUAL TABLE rules_fts USING fts5("
        "  title, keywords, description, category, content,"
        "  content='rules',"
        "  content_rowid='id',"
        "  tokenize='porter unicode61'"
        ")"
    )
    db.execute_write("INSERT INTO rules_fts(rules_fts) VALUES('rebuild')")
    db.execute_write("""CREATE TRIGGER rules_ai AFTER INSERT ON rules BEGIN
        INSERT INTO rules_fts(rowid, title, keywords, description, category, content)
        VALUES (new.id, new.title, new.keywords, new.description, new.category, new.content);
    END""")
    db.execute_write("""CREATE TRIGGER rules_ad AFTER DELETE ON rules BEGIN
        INSERT INTO rules_fts(rules_fts, rowid, title, keywords, description, category, content)
        VALUES ('delete', old.id, old.title, old.keywords, old.description, old.category, old.content);
    END""")
    db.execute_write("""CREATE TRIGGER rules_au AFTER UPDATE ON rules BEGIN
        INSERT INTO rules_fts(rules_fts, rowid, title, keywords, description, category, content)
        VALUES ('delete', old.id, old.title, old.keywords, old.description, old.category, old.content);
        INSERT INTO rules_fts(rowid, title, keywords, description, category, content)
        VALUES (new.id, new.title, new.keywords, new.description, new.category, new.content);
    END""")
    log("Migration v7->v8: rebuilt rules_fts with content column")

    # Append-only audit log. CREATE IF NOT EXISTS is idempotent — already
    # applied by CORE_SCHEMA on fresh installs.
    db.execute_write("""CREATE TABLE IF NOT EXISTS rule_events (
        id INTEGER PRIMARY KEY,
        rule_id INTEGER NOT NULL,
        event_type TEXT NOT NULL,
        actor TEXT NOT NULL DEFAULT 'nobody',
        at TEXT NOT NULL DEFAULT (datetime('now')),
        content_hash TEXT,
        source_repo TEXT,
        source_ref TEXT,
        source_commit TEXT,
        note TEXT
    )""")
    db.execute_write(
        "CREATE INDEX IF NOT EXISTS idx_rule_events_rule_at "
        "ON rule_events (rule_id, at DESC)"
    )
    log("Migration v7->v8: created rule_events table")
    db.commit()


def _migrate_v8_to_v9(db: KnowledgeDB) -> None:
    """v8 -> v9: correctness axis + supersession (issue #21).

    Adds rules.correct_count / incorrect_count (outcome-driven correctness,
    separate from popularity) plus valid_until / superseded_by / status for
    non-destructive supersession, and the append-only rule_outcomes ledger.
    None of the new columns are FTS-indexed, so rules_fts is left untouched.
    Existing rows default to status='active' with zero counts.
    """
    if not _has_column(db, "rules", "correct_count"):
        db.execute_write("ALTER TABLE rules ADD COLUMN correct_count INTEGER DEFAULT 0")
        log("Migration v8->v9: added rules.correct_count")
    if not _has_column(db, "rules", "incorrect_count"):
        db.execute_write("ALTER TABLE rules ADD COLUMN incorrect_count INTEGER DEFAULT 0")
        log("Migration v8->v9: added rules.incorrect_count")
    if not _has_column(db, "rules", "valid_until"):
        db.execute_write("ALTER TABLE rules ADD COLUMN valid_until TEXT")
        log("Migration v8->v9: added rules.valid_until")
    if not _has_column(db, "rules", "superseded_by"):
        db.execute_write("ALTER TABLE rules ADD COLUMN superseded_by INTEGER")
        log("Migration v8->v9: added rules.superseded_by")
    if not _has_column(db, "rules", "status"):
        db.execute_write("ALTER TABLE rules ADD COLUMN status TEXT DEFAULT 'active'")
        log("Migration v8->v9: added rules.status")

    db.execute_write(
        """CREATE TABLE IF NOT EXISTS rule_outcomes (
            id INTEGER PRIMARY KEY,
            rule_id INTEGER NOT NULL,
            actor TEXT NOT NULL DEFAULT 'nobody',
            passed INTEGER NOT NULL,
            at TEXT NOT NULL DEFAULT (datetime('now'))
        )"""
    )
    db.execute_write(
        "CREATE INDEX IF NOT EXISTS idx_rule_outcomes_rule ON rule_outcomes (rule_id)"
    )
    log("Migration v8->v9: created rule_outcomes table")
    db.commit()


def _migrate_v9_to_v10(db: KnowledgeDB) -> None:
    """v9 -> v10: token ledger (issue #37). Append-only rows recording tokens
    saved (reads) and spent (writes), summed for the session_start dashboard."""
    db.execute_write(
        """CREATE TABLE IF NOT EXISTS token_ledger (
            id INTEGER PRIMARY KEY,
            kind TEXT NOT NULL,
            tokens INTEGER NOT NULL,
            at TEXT NOT NULL DEFAULT (datetime('now'))
        )"""
    )
    log("Migration v9->v10: created token_ledger table")
    db.commit()


def _migrate_v10_to_v11(db: KnowledgeDB) -> None:
    """v10 -> v11: rule hierarchy axes (issue #64).

    Adds rules.importance / scope / kind — orthogonal to the correctness and
    lifecycle columns. None are FTS-indexed, so rules_fts is left untouched.
    Existing rows get the conservative defaults (importance 0, scope
    'conditional', kind 'fact'): a rule is a low-importance situational fact
    until deliberately promoted.
    """
    if not _has_column(db, "rules", "importance"):
        db.execute_write("ALTER TABLE rules ADD COLUMN importance INTEGER DEFAULT 0")
        log("Migration v10->v11: added rules.importance")
    if not _has_column(db, "rules", "scope"):
        db.execute_write("ALTER TABLE rules ADD COLUMN scope TEXT DEFAULT 'conditional'")
        log("Migration v10->v11: added rules.scope")
    if not _has_column(db, "rules", "kind"):
        db.execute_write("ALTER TABLE rules ADD COLUMN kind TEXT DEFAULT 'fact'")
        log("Migration v10->v11: added rules.kind")
    db.commit()


def _migrate_v11_to_v12(db: KnowledgeDB) -> None:
    """v11 -> v12: knowledge.refs_json (c5 Phase 5). Additive nullable column
    holding a JSON list of {type, target, note?} pointers to the source of
    truth. Not FTS-indexed (like rationale/alternatives), so knowledge_fts is
    left untouched; existing rows get NULL (no references)."""
    if not _has_column(db, "knowledge", "refs_json"):
        db.execute_write("ALTER TABLE knowledge ADD COLUMN refs_json TEXT")
        log("Migration v11->v12: added knowledge.refs_json")
    db.commit()


def _migrate_v12_to_v13(db: KnowledgeDB) -> None:
    """v12 -> v13: source_classification on all four entity tables (issue #105).
    Additive nullable column carrying an optional source-assigned data
    classification label. Free-form; the engine never interprets it. Not
    FTS-indexed, so no FTS rebuild; existing rows get NULL (unlabeled)."""
    for table in ("knowledge", "negative_knowledge", "errors", "rules"):
        if not _has_column(db, table, "source_classification"):
            db.execute_write(
                f"ALTER TABLE {table} ADD COLUMN source_classification TEXT")
            log(f"Migration v12->v13: added {table}.source_classification")
    db.commit()


def _migrate_v13_to_v14(db: KnowledgeDB) -> None:
    """v13 -> v14: knowledge lifecycle columns (issue #111) — status and
    superseded_by, so a knowledge finding can be soft-expired in favor of
    another (supersede_knowledge) instead of only hard-deleted (recall) or
    corrected prose-only. Additive; existing rows default to status='active'.
    Not FTS-indexed, so knowledge_fts is left untouched."""
    if not _has_column(db, "knowledge", "status"):
        db.execute_write(
            "ALTER TABLE knowledge ADD COLUMN status TEXT NOT NULL DEFAULT 'active'")
        log("Migration v13->v14: added knowledge.status")
    if not _has_column(db, "knowledge", "superseded_by"):
        db.execute_write(
            "ALTER TABLE knowledge ADD COLUMN superseded_by INTEGER")
        log("Migration v13->v14: added knowledge.superseded_by")
    db.commit()


def _migrate_v14_to_v15(db: KnowledgeDB) -> None:
    """v14 -> v15: session_metrics table (per-session efficiency telemetry).
    A brand-new table, so fresh installs get it from CORE_SCHEMA and existing
    DBs get it here via an idempotent CREATE. No data migration; diagnostic
    only. Kept distinct from token_ledger (a chars/4 heuristic)."""
    db.execute_write(
        "CREATE TABLE IF NOT EXISTS session_metrics ("
        "id INTEGER PRIMARY KEY, cc_session_id TEXT NOT NULL UNIQUE, project TEXT, "
        "first_seen_at TEXT, ended_at TEXT DEFAULT (datetime('now')), "
        "out_tokens INTEGER DEFAULT 0, in_tokens INTEGER DEFAULT 0, "
        "cache_read_tokens INTEGER DEFAULT 0, cache_write_tokens INTEGER DEFAULT 0, "
        "loc_added INTEGER DEFAULT 0, loc_removed INTEGER DEFAULT 0, "
        "loc_churned INTEGER DEFAULT 0, comment_lines_added INTEGER DEFAULT 0, "
        "code_lines_added INTEGER DEFAULT 0, edit_cycles_max INTEGER DEFAULT 0, "
        "fixation_events INTEGER DEFAULT 0, tool_failures INTEGER DEFAULT 0, "
        "extras_json TEXT, created_at TEXT DEFAULT (datetime('now')))"
    )
    db.commit()


def _migrate_v15_to_v16(db: KnowledgeDB) -> None:
    """v15 -> v16: knowledge.valid_until (forward-dated validity), mirroring
    rules.valid_until. When set and in the past, search tags the row [EXPIRED]
    and sinks its rank — "expired by validity", distinct from the recency
    [STALE] tag. Additive; existing rows default NULL (never expires). Not
    FTS-indexed, so knowledge_fts is left untouched."""
    if not _has_column(db, "knowledge", "valid_until"):
        db.execute_write("ALTER TABLE knowledge ADD COLUMN valid_until TEXT")
        log("Migration v15->v16: added knowledge.valid_until")
    db.commit()


def _migrate_v16_to_v17(db: KnowledgeDB) -> None:
    """v16 -> v17: scope the sessions table (issue #116). Adds
    sessions.principal (transport identity, stamped at handoff) and
    sessions.workspace (optional client label), so a shared store resumes the
    right session instead of the global latest. Additive; existing rows default
    NULL (a clearly-labeled global/unscoped fallback). Sessions is not
    FTS-indexed, so nothing else is touched."""
    if not _has_column(db, "sessions", "principal"):
        db.execute_write("ALTER TABLE sessions ADD COLUMN principal TEXT")
        log("Migration v16->v17: added sessions.principal")
    if not _has_column(db, "sessions", "workspace"):
        db.execute_write("ALTER TABLE sessions ADD COLUMN workspace TEXT")
        log("Migration v16->v17: added sessions.workspace")
    db.commit()


def _migrate_v17_to_v18(db: KnowledgeDB) -> None:
    """v17 -> v18: unified entries expand step (issue #179). Creates the
    additive entries / entry_ids / entries_fts tables beside the legacy four;
    no legacy table is touched. The backfill + verify runs from
    SqliteStorage.ensure_schema (it needs the storage adapter), so this stays a
    pure DDL step."""
    db.executescript(ENTRIES_SCHEMA)
    db.commit()
    log("Migration v17->v18: created entries, entry_ids, entries_fts")


def _migrate_v18_to_v19(db: KnowledgeDB) -> None:
    """v18 -> v19: entries.facets_text (issue #181) so the unified index covers
    the facet fields the legacy per-table indexes covered. The FTS table and
    its triggers are recreated with the extra column and rebuilt; the adapter
    fills facets_text for existing rows at ensure_schema."""
    cols = {r[1] for r in db.execute("PRAGMA table_info(entries)").fetchall()}
    add = "ALTER TABLE entries ADD COLUMN facets_text TEXT;" if "facets_text" not in cols else ""
    db.executescript(add + _DROP_POOLED_FTS)
    db.executescript(ENTRIES_SCHEMA + ENTRIES_FTS_REBUILD)
    db.commit()
    log("Migration v18->v19: entries.facets_text + entries_fts rebuilt")


def _migrate_v19_to_v20(db: KnowledgeDB) -> None:
    """v19 -> v20: sessions.claims and snapshots.claims hold verified/unverified claims as JSON (issue #206)."""
    for table in ("sessions", "snapshots"):
        if not _has_column(db, table, "claims"):
            db.execute_write(f"ALTER TABLE {table} ADD COLUMN claims TEXT")
            log(f"Migration v19->v20: added {table}.claims")
    db.commit()


def _migrate_v20_to_v21(db: KnowledgeDB) -> None:
    """v20 -> v21: the claim axes Postgres already has on knowledge (issue #251)."""
    for col in ("subject_keys", "governance_tags", "scope", "provenance"):
        if not _has_column(db, "knowledge", col):
            db.execute_write(f"ALTER TABLE knowledge ADD COLUMN {col} TEXT")
            log(f"Migration v20->v21: added knowledge.{col}")
    db.commit()


def _migrate_v21_to_v22(db: KnowledgeDB) -> None:
    """v21 -> v22: one entries FTS index per kind replaces the pooled one (issue #192)."""
    db.executescript(_DROP_POOLED_FTS)
    db.executescript(ENTRIES_SCHEMA + ENTRIES_FTS_REBUILD)
    db.commit()
    log("Migration v21->v22: per-kind entries FTS indexes built")


def _migrate_v22_to_v23(db: KnowledgeDB) -> None:
    """v22 -> v23: the four old tables are retired (issue #193). The storage
    adapter checks and drops them right after this chain; nothing to do here."""
    log("Migration v22->v23: old tables are retired by the storage adapter")


def _migrate_v25_to_v26(db: KnowledgeDB) -> None:
    """v25 -> v26: an outcome can be about an entry of any kind (issue #232)."""
    cols = {r[1] for r in db.execute("PRAGMA table_info(rule_outcomes)").fetchall()}
    if "kind" not in cols:
        db.execute_write("ALTER TABLE rule_outcomes ADD COLUMN kind TEXT NOT NULL DEFAULT 'rule'")
    db.commit()
    log("Migration v25->v26: rule_outcomes.kind")


def _migrate_v26_to_v27(db: KnowledgeDB) -> None:
    """v26 -> v27: the relation_origins table (issue #404), applied via CORE_SCHEMA."""
    log("Migration v26->v27: relation_origins table (applied via CORE_SCHEMA)")


def _migrate_v27_to_v28(db: KnowledgeDB) -> None:
    """v27 -> v28: the ruminate_verdicts table (issue #404), applied via CORE_SCHEMA."""
    log("Migration v27->v28: ruminate_verdicts table (applied via CORE_SCHEMA)")


def _migrate_v28_to_v29(db: KnowledgeDB) -> None:
    """v28 -> v29: the clients and pairing_tokens tables (issue #438), applied via CORE_SCHEMA."""
    log("Migration v28->v29: clients and pairing_tokens tables (applied via CORE_SCHEMA)")


def _migrate_v29_to_v30(db: KnowledgeDB) -> None:
    """v29 -> v30: the link_use table (issue #455), applied via CORE_SCHEMA."""
    log("Migration v29->v30: link_use table (applied via CORE_SCHEMA)")


def _migrate_v30_to_v31(db: KnowledgeDB) -> None:
    """v30 -> v31: clients.admin, who may be shown the admin pages (issue #475)."""
    log("Migration v30->v31: clients.admin")
    if not _has_column(db, "clients", "admin"):
        db.execute_write("ALTER TABLE clients ADD COLUMN admin INTEGER NOT NULL DEFAULT 0")


def _migrate_v31_to_v32(db: KnowledgeDB) -> None:
    """v31 -> v32: answered_by on relation_origins and ruminate_verdicts, the model that gave an answer (issue #491)."""
    log("Migration v31->v32: answered_by")
    for table in ("relation_origins", "ruminate_verdicts"):
        if not _has_column(db, table, "answered_by"):
            db.execute_write(f"ALTER TABLE {table} ADD COLUMN answered_by TEXT")


def _migrate_v24_to_v25(db: KnowledgeDB) -> None:
    """v24 -> v25: the quarantine table (issue #275), applied via CORE_SCHEMA. The
    storage adapter moves any recalled rule into it and renews the triggers."""
    log("Migration v24->v25: quarantine table (applied via CORE_SCHEMA)")


def _migrate_v23_to_v24(db: KnowledgeDB) -> None:
    """v23 -> v24: the database enforces entries and relations (issue #272).
    The storage adapter repairs or refuses, then adds the triggers."""
    log("Migration v23->v24: integrity triggers are added by the storage adapter")


_MIGRATIONS = [
    # (from_version, to_version, function)
    (1, 2, _migrate_v1_to_v2),
    (2, 3, _migrate_v2_to_v3),
    (3, 4, _migrate_v3_to_v4),
    (4, 5, _migrate_v4_to_v5),
    (5, 6, _migrate_v5_to_v6),
    (6, 7, _migrate_v6_to_v7),
    (7, 8, _migrate_v7_to_v8),
    (8, 9, _migrate_v8_to_v9),
    (9, 10, _migrate_v9_to_v10),
    (10, 11, _migrate_v10_to_v11),
    (11, 12, _migrate_v11_to_v12),
    (12, 13, _migrate_v12_to_v13),
    (13, 14, _migrate_v13_to_v14),
    (14, 15, _migrate_v14_to_v15),
    (15, 16, _migrate_v15_to_v16),
    (16, 17, _migrate_v16_to_v17),
    (17, 18, _migrate_v17_to_v18),
    (18, 19, _migrate_v18_to_v19),
    (19, 20, _migrate_v19_to_v20),
    (20, 21, _migrate_v20_to_v21),
    (21, 22, _migrate_v21_to_v22),
    (22, 23, _migrate_v22_to_v23),
    (23, 24, _migrate_v23_to_v24),
    (24, 25, _migrate_v24_to_v25),
    (25, 26, _migrate_v25_to_v26),
    (26, 27, _migrate_v26_to_v27),
    (27, 28, _migrate_v27_to_v28),
    (28, 29, _migrate_v28_to_v29),
    (29, 30, _migrate_v29_to_v30),
    (30, 31, _migrate_v30_to_v31),
    (31, 32, _migrate_v31_to_v32),
]


def migrate_core(db: KnowledgeDB) -> None:
    """Apply core schema and run any pending migrations.

    Fresh databases get the full CORE_SCHEMA (latest version).
    Existing databases run incremental migrations from their current version.
    """
    # Apply full schema — CREATE IF NOT EXISTS makes this safe for existing DBs
    db.executescript(CORE_SCHEMA)
    db.executescript(ENTRIES_SCHEMA)
    # No-ops on a 4.x store, whose old tables hold these names until the
    # storage adapter has checked and dropped them.
    for name, select in OLD_SHAPE_VIEWS.items():
        db.execute_write(f"CREATE VIEW IF NOT EXISTS {name} AS {select}")

    # Check current version
    existing = db.execute(
        "SELECT version FROM _mcm_versions WHERE component = 'core'"
    ).fetchone()

    if existing is None:
        # Fresh install — already at latest
        db.execute_write(
            "INSERT INTO _mcm_versions (component, version) VALUES ('core', ?)",
            (CORE_VERSION,),
        )
        db.commit()
        log(f"Core schema initialized at version {CORE_VERSION}")
    elif existing["version"] < CORE_VERSION:
        current = existing["version"]
        # Run each pending migration in order
        for from_v, to_v, migrate_fn in _MIGRATIONS:
            if from_v >= current and to_v <= CORE_VERSION:
                log(f"Running migration v{from_v}->v{to_v}")
                migrate_fn(db)
                current = to_v

        db.execute_write(
            "UPDATE _mcm_versions SET version = ?, updated_at = datetime('now') WHERE component = 'core'",
            (CORE_VERSION,),
        )
        db.commit()
        log(f"Core schema migrated to version {CORE_VERSION}")
    elif existing["version"] > CORE_VERSION:
        log(f"Core schema is v{existing['version']}, newer than this build "
            f"(v{CORE_VERSION}); running without migrating")
    else:
        log(f"Core schema at version {CORE_VERSION}")
    # After the migrations: on an older store the column is only there now.
    db.execute_write(
        "CREATE INDEX IF NOT EXISTS idx_rule_outcomes_entry ON rule_outcomes (kind, rule_id)")
    db.commit()


def migrate_plugin(db: KnowledgeDB, plugin_name: str, schema_sql: str, version: int) -> None:
    """Apply a plugin's schema. Tracks version in _mcm_versions."""
    db.executescript(schema_sql)

    existing = db.execute(
        "SELECT version FROM _mcm_versions WHERE component = ?",
        (f"plugin:{plugin_name}",),
    ).fetchone()
    if existing is None:
        db.execute_write(
            "INSERT INTO _mcm_versions (component, version) VALUES (?, ?)",
            (f"plugin:{plugin_name}", version),
        )
        db.commit()
    elif existing["version"] < version:
        db.execute_write(
            "UPDATE _mcm_versions SET version = ?, updated_at = datetime('now') WHERE component = ?",
            (version, f"plugin:{plugin_name}"),
        )
        db.commit()
    log(f"Plugin '{plugin_name}' schema at version {version}")
