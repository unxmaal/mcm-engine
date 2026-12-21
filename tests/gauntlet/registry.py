"""Gauntlet registry, written by `gauntlet init`; edit it by hand."""

from pathlib import Path

from gauntlet.registry import Registry

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent

# TODO(gauntlet): production: which paths are shipped code; the default is all but tests/ and test/.
# TODO(gauntlet): detector_config commit_then_link: committers besides conn.commit(): {"committers": ("put",)}
# TODO(gauntlet): detector_config stored_pid_liveness: pid tests besides os.kill(pid, 0): {"alive": ("running",)}
# TODO(gauntlet): detector_config unchecked_order: effects, import-time reads: {"effects": (), "reads": ()}
# TODO(gauntlet): detector_config unpaired_column: migrations, models: {"migrations": ("db/",), "schema": ()}

INDEX = {
    "a-child-that-outlives-its-owner": {
        "instances": [],
        "scanners": [],
        "detector": "orphanable_child",
    },
    "a-closed-table-fronting-an-open-set": {
        "instances": [],
        "scanners": [],
        "detector": "closed_tables",
    },
    "a-copy-whose-key-leaves-out-an-input-or-that-nothing-invalidates": {
        "instances": [],
        "scanners": [],
        "detector": "uncached_key",
    },
    "a-decision-read-back-out-of-a-sentence-the-code-wrote": {
        "instances": [],
        "scanners": [],
        "detector": "prose_match",
    },
    "a-deploy-runs-two-releases-at-once": {
        "instances": [],
        "scanners": [],
        "detector": "one_sided_schema_check",
    },
    "a-fact-about-the-harness-recorded-as-a-verdict-on-the-subject": {
        "instances": [],
        "scanners": [],
        "detector": "harness_verdicts",
    },
    "a-guard-built-and-tested-that-nothing-invokes": {
        "instances": [],
        "scanners": [],
        "detector": "unreached_guards",
    },
    "a-lifecycle-with-no-declared-state": {
        "instances": [],
        "scanners": [],
        "detector": "unguarded_transition",
    },
    "a-metric-quoted-without-a-negative-control": {
        "instances": [],
        "scanners": [],
        "detector": "hcl_constant_assert",
    },
    "a-non-production-run-writes-live-state": {
        "instances": [],
        "scanners": [],
        "detector": ["hcl_env_two_inputs", "hcl_shared_backend"],
    },
    "a-platform-primitive-assumed-universal": {"instances": [{"issue": 197}], "scanners": []},
    "a-proxy-checked-in-place-of-the-property": {
        "instances": [],
        "scanners": [],
        "detector": "hcl_test_skips_tfvars",
    },
    "a-shared-store-query-with-no-scope-or-a-scope-with-its-own-idea-of-null": {
        "instances": [{"issue": 116}],
        "scanners": [],
        "detector": "unscoped_query",
    },
    "a-stored-pid-trusted-as-the-same-process": {
        "instances": [],
        "scanners": [],
        "detector": "stored_pid_liveness",
    },
    "a-stored-value-with-no-live-writer-or-no-reader": {
        "instances": [],
        "scanners": [],
        "detector": "unpaired_column",
    },
    "a-wait-with-no-deadline-owner-or-end-state": {
        "instances": [],
        "scanners": [],
        "detector": ["undeadlined_wait", "terminal_without_reader"],
    },
    "an-effect-reachable-from-a-run-that-is-not-the-live-deploy": {
        "instances": [],
        "scanners": [],
        "detector": "effect_reachable",
    },
    "an-input-accepted-and-silently-ignored": {
        "instances": [],
        "scanners": [],
        "detector": "ignored_options",
    },
    "an-order-the-code-needs-but-does-not-check": {
        "instances": [],
        "scanners": [],
        "detector": ["unchecked_order", "hcl_order_in_prose"],
    },
    "each-half-verified-against-its-own-spec-the-seam-against-nothing": {
        "instances": [],
        "scanners": [],
        "detector": "env_seams",
    },
    "external-state-with-no-assertion-on-it": {
        "instances": [],
        "scanners": [],
        "detector": ["hcl_lock_missing", "hcl_unchecked_external"],
    },
    "identity-by-name-not-by-content": {
        "instances": [],
        "scanners": [],
        "detector": ["loopback_equality", "hcl_count_by_position"],
    },
    "irreplaceable-state-with-no-guard-on-its-destruction": {
        "instances": [],
        "scanners": [],
        "detector": "hcl_stateful_unprotected",
    },
    "nothing-and-failed-return-the-same-value": {
        "instances": [],
        "scanners": [],
        "detector": "empty_on_failure",
    },
    "one-default-tuned-for-one-member-applied-to-all": {
        "instances": [],
        "scanners": [],
        "detector": "member_defaults",
    },
    "one-question-two-answers": {
        "instances": [],
        "scanners": [],
        "detector": ["duplicated_literals", "hcl_duplicated_literal"],
    },
    "order-assumed-on-unordered-data": {
        "instances": [],
        "scanners": [],
        "detector": "row_index_keys",
    },
    "state-is-whichever-row-came-last": {
        "instances": [],
        "scanners": [],
        "detector": "latest_row_state",
    },
    "two-durable-writes-with-no-repair-for-the-gap": {
        "instances": [],
        "scanners": [],
        "detector": ["commit_then_link", "torn_append"],
    },
}

_CONFORMANCE = "test method in the shipped conformance suite, not a production write path"
_FAIL_OPEN = "hook fails open by design: a hook error must never break the tool call (RULE #61)"

_ONE_WRITER = "one writer per adapter (sqlite, postgres) plus recall_entry; each UPDATE is guarded by the status it leaves (#221)"
_SHOWN = "cuts a stored summary for display or a candidate row; nothing branches on the cut text"

_ALL_ROWS = "migrate/export iterator: reads every session on purpose, no caller-facing scope"

_ONE_CHOOSER = ("calls the one chooser with the caller's own config or a DSN the user typed: "
                "wiring.open_store wires the configured path and carries the store guards, migrate.open_storage "
                "takes an explicit DSN; no copy of the choosing logic (#226, #474)")

_TORN_DOWN = ("conformance stack torn down with `tofu destroy` after each run (terraform/aws/README.md); "
              "rds_protect=true turns on deletion protection and the final snapshot, and "
              "lifecycle.prevent_destroy cannot depend on a variable (#228)")
_RUNBOOK_ORDER = "operator runbook order (create the repo, push the image, apply); terraform cannot check that an image was pushed"
_SUBNET_COUNT = "moving to for_each re-addresses every subnet in an existing state; the stack is rebuilt per run"

WAIVERS = {
    'an-order-the-code-needs-but-does-not-check': {
        'terraform/aws/ecr.tf:comment.L1': _RUNBOOK_ORDER,
        'terraform/aws/variables.tf:variable.image_uri.description': _RUNBOOK_ORDER,
    },
    'identity-by-name-not-by-content': {
        'terraform/aws/network.tf:aws_subnet.private': _SUBNET_COUNT,
        'terraform/aws/network.tf:aws_subnet.public': _SUBNET_COUNT,
    },
    'irreplaceable-state-with-no-guard-on-its-destruction': {
        'terraform/aws/rds.tf:aws_db_instance.main': _TORN_DOWN,
        'terraform/aws/rds.tf:aws_db_instance.main.skip_final_snapshot': _TORN_DOWN,
    },
    'a-closed-table-fronting-an-open-set': {
        'src/mcm_engine/hooks/mcp_enforcement.py:_COMMENT_PREFIX': 'advisory comment/code split for session metrics; an unlisted extension counts every line as code, on purpose',
        'src/mcm_engine/ingest/text_dir.py:_AST_UPGRADE_HINTS': 'suggestion table; an unlisted extension gets no upgrade suggestion, which is the intended answer',
    },
    'a-decision-read-back-out-of-a-sentence-the-code-wrote': {
        'src/mcm_engine/ingest/python_ast.py:_class_candidate:summary': "summary[:300] caps the docstring line stored on the candidate; no reader decides on it",
        'src/mcm_engine/ingest/python_ast.py:_function_candidate:summary': "summary[:300] caps the docstring line stored on the candidate; no reader decides on it",
        'src/mcm_engine/policies.py:label:summary': _SHOWN,
        'src/mcm_engine/testing/conformance.py:StorageConformance.test_insert_then_find_knowledge_by_topic_kind:detail': "asserts the value the test itself wrote reads back unchanged; not a decision",
        'src/mcm_engine/tools/knowledge.py:register_knowledge_tools.add_knowledge:summary': "summary[:80] only in the 'was:' and 'similar entry' lines of the reply; the revise and insert paths branch on topic and kind",
    },
    'a-lifecycle-with-no-declared-state': {
    },
    'a-shared-store-query-with-no-scope-or-a-scope-with-its-own-idea-of-null': {
        'src/mcm_engine/adapters/postgres/storage.py:PostgresStorage.iter_sessions:sessions': _ALL_ROWS,
        'src/mcm_engine/adapters/sqlite/storage.py:SqliteStorage.iter_sessions:sessions': _ALL_ROWS,
        'src/mcm_engine/tokens.py:revoke_token:tokens': 'keyed by the hash of the token secret, which identifies one row; the holder of the plaintext is the scope',
    },
    'a-copy-whose-key-leaves-out-an-input-or-that-nothing-invalidates': {
        'src/mcm_engine/cli.py:_save_ingest_state': 'one CLI process writes its own resume file; a lost entry re-sifts a span, and sifting is read-only',
        'src/mcm_engine/hooks/mcp_enforcement.py:_append_event': 'append-only diagnostic log, one write per line, never read back for a decision',
    },
    'nothing-and-failed-return-the-same-value': {
        'src/mcm_engine/admin/app.py:serve:chooser': _ONE_CHOOSER,
        'src/mcm_engine/cli.py:_ingest_bulk:chooser': _ONE_CHOOSER,
        'src/mcm_engine/cli.py:cmd_apply_rules:chooser': _ONE_CHOOSER,
        'src/mcm_engine/cli.py:cmd_consolidate:chooser': _ONE_CHOOSER,
        'src/mcm_engine/cli.py:cmd_ingest:chooser': _ONE_CHOOSER,
        'src/mcm_engine/cli.py:cmd_migrate:chooser': _ONE_CHOOSER,
        'src/mcm_engine/adapters/postgres/storage.py:PostgresStorage.insert_relation:except': "None is the documented 'link already exists' answer on UniqueViolation",
        'src/mcm_engine/hooks/deny_table.py:_dirty_files:except': _FAIL_OPEN,
        'src/mcm_engine/hooks/mcp_enforcement.py:_read_state:except': _FAIL_OPEN,
        'src/mcm_engine/hooks/mcp_enforcement.py:main:except': _FAIL_OPEN,
        'src/mcm_engine/hooks/post_tool_use_failure.py:main:except': _FAIL_OPEN,
        'src/mcm_engine/hooks/pre_compact.py:main:except': _FAIL_OPEN,
        'src/mcm_engine/hooks/session_end.py:main:except': _FAIL_OPEN,
        'src/mcm_engine/hooks/user_prompt_submit.py:main:except': _FAIL_OPEN,
    },
    'state-is-whichever-row-came-last': {
        'src/mcm_engine/adapters/postgres/storage.py:PostgresStorage.find_similar_knowledge': 'rank-ordered FTS match, not a latest-row read',
    },
    'two-durable-writes-with-no-repair-for-the-gap': {
        'src/mcm_engine/tools/session.py:register_session_tools.session_handoff': 'the snapshot is best-effort by design: a snapshot failure must not lose the handoff (tests/test_storage_lifecycle.py::test_session_handoff_is_kept_when_its_snapshot_fails)',
        'src/mcm_engine/testing/conformance.py:StorageConformance.test_entry_insert_find_update_delete': _CONFORMANCE,
        'src/mcm_engine/testing/conformance.py:StorageConformance.test_get_last_snapshot': _CONFORMANCE,
        'src/mcm_engine/testing/conformance.py:StorageConformance.test_snapshot_seq_increments_per_session': _CONFORMANCE,
    },
}
for _cid, _sites in WAIVERS.items():
    INDEX[_cid]["waivers"] = _sites

WAIVED = "not yet registered: gauntlet init found it"

DETECTOR_CONFIG = {
    "commit_then_link": {"committers": ("insert_session", "insert_snapshot", "insert_entry", "insert_relation", "update_entry")},
    "effect_reachable": {"effects": ("mcp_http_call_tool", "git_commit_tree", "_http_chat")},
    "empty_on_failure": {"choosers": ("open_store", "open_storage")},
    "one_sided_schema_check": {"versions": ("CORE_VERSION", "CONTRACT_VERSION")},
    "prose_match": {"fields": ("summary", "detail"), "migrations": ("src/mcm_engine/sanitize.py",)},
    "unscoped_query": {"columns": ("principal", "workspace")},
}

MOVE_WAIVERS = {}

REGISTRY = Registry(
    root=ROOT,
    index=INDEX,
    snapshot_file=HERE / "skill_classes.json",
    defects_file=HERE / "defects.json",
    backlog_file=HERE / "backlog.txt",
    frontends=("python", "hcl"),
    move_waivers=MOVE_WAIVERS,
    detector_config=DETECTOR_CONFIG,
    repo_slug="unxmaal/mcm-engine",
    defect_label="bug",
)
