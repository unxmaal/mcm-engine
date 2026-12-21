# Capability flags — honest degradation

This document explains the `Capability` enum in `mcm_engine.backends`,
how adapters declare what they support, and how callers should probe
before invoking capability-gated functionality. Designed alongside
docs/contract-versioning.md as the escape hatch for adding methods
without bumping `CONTRACT_VERSION`.

## The contract

Every adapter declares:

```python
class MyAdapter:
    CONTRACT_VERSION: int = 1
    capabilities: set[Capability] = {Capability.VECTOR_SEARCH}
```

Callers probe before invoking:

```python
if Capability.VECTOR_SEARCH in search.capabilities:
    hits = search.search_vector(embedding, limit=10)
else:
    # Honest degradation — fall back to lexical search and tell the user.
    hits = search.search_entries(query, limit=10)
    if user_requested_semantic_match:
        log.warning("vector search not available; using lexical fallback")
```

The principle: **adapters that don't support a feature MUST NOT lie
about it**. Better to degrade explicitly than to surface a confusing
runtime error or, worse, silently produce wrong results.

## Defined flags (v1)

### `Capability.VECTOR_SEARCH`

The adapter accepts an embedding vector and returns dense-vector
similarity results.

- **Implies:** a `search_vector(vector, *, limit, ...)` method exists.
- **Declared by:** no v1 reference adapter. Slated for Phase 3+ when
  a pgvector- or opensearch-knn-backed adapter ships.
- **Why not always on:** SQLite has no vector type; FTS5 is lexical.
  OpenSearch *can* do knn but our v1 adapter doesn't expose it (the
  storage rows don't yet carry pre-computed embeddings).
- **Honest fallback:** plain lexical `search(query, ...)`.

### `Capability.EMBEDDING_PROVIDER`

The adapter generates embedding vectors itself (calls an embedding
model on text and returns vectors), rather than requiring the caller
to pre-compute them.

- **Implies:** an `embed(text) -> list[float]` method exists.
- **Declared by:** none in v1 — explicitly deferred per MCM2-16.
  The embedding model choice is a separate pluggable axis (Sentence
  Transformers vs OpenAI vs local Ollama vs ...).
- **Honest fallback:** caller computes embeddings out-of-band.

### `Capability.DURABLE_SESSION`

A `SessionStore` persists tracker state across process restarts.

- **Implies:** `load_state(key)` returns the previously-saved dict
  even after the process restarts.
- **Declared by:** none in v1. A future Redis-backed SessionStore
  would declare it.
- **NOT declared by:** `InMemorySession` (the embedded reference)
  intentionally lacks this — state lives in-process per OQ-5.
- **Honest fallback:** start every session with empty tracker state.

### `Capability.SESSION_HISTORY`

A `StorageBackend` can list the earlier handoffs of one scope (#330).

- **Implies:** `list_sessions(principal=, workspace=, limit=)` returns at
  most `limit` rows, newest first, whose principal and workspace both equal
  the values given. `None` matches rows with no value. It never means every
  row and there is no fallback to unscoped rows, unlike `get_last_session`.
  A `limit` of zero or less returns nothing.
- **Declared by:** `SqliteStorage`, `PostgresStorage`.
- **Honest fallback:** the `pending_intention` producer does not compare
  handoffs; it still compares a handoff with its later checkpoint.

### `Capability.RELATION_LIMIT`

A `StorageBackend` bounds a relation read in the query (#330).

- **Implies:** `list_outgoing_relations` and `list_incoming_relations` take
  `limit=` and return at most that many rows, lowest ids first, with the
  limit in the statement the store runs. No `limit` returns every row in no
  promised order, as before. A `limit` of zero or less returns nothing.
- **Declared by:** `SqliteStorage`, `PostgresStorage`.
- **Honest fallback:** the caller does not pass `limit`, reads every row and
  cuts the list itself.

### `Capability.RELATION_ORIGIN`

A `StorageBackend` records who made a link and in which run (#404).

- **Implies:** a `relation_origins` row names its link by `source_type`,
  `source_id`, `target_type`, `target_id` and `relation`, never by a relation
  id, which SQLite gives to the next relation once the newest is deleted.
  `insert_relation_with_origin(row, origin, run_id, source_rev, target_rev)`
  writes the relation and its origin row in one transaction and returns the
  relation id; it returns `None` and writes nothing if the relation exists or
  an end names no entry. `list_relation_origins(run_id=None)` returns the rows
  ordered by origin id. `end_relation_origins(origin_ids, reason)` deletes
  the relation of each origin row not already ended, if it is still there,
  stamps `ended_reason` and `ended_at`, and returns the number of rows
  stamped. `delete_relations_by_run(run_id)` deletes the relations whose link
  matches an un-ended origin row of the run, then all the run's origin rows,
  and returns the number of relations deleted. `copy_relation_origin(row)`
  stores one row as it is, for a store copy. A relation deleted any other way
  leaves its origin row un-ended: the record that a person removed an inferred
  link. More than one origin row may name the same link. A relation with no
  un-ended origin row was made by hand.
- **Declared by:** `SqliteStorage`, `PostgresStorage`.
- **Honest fallback:** the caller writes no inferred relation, since it could
  not be told from a hand-made one or undone by run.

### `Capability.RUMINATE_VERDICTS`

A `StorageBackend` keeps what a judge answered for a pair of entries (#404).

- **Implies:** a `ruminate_verdicts` row is one answer for a note
  (`source_type`, `source_id`), a problem (`target_type`, `target_id`) and a
  `judge`, and the table holds one row per those five columns. It carries the
  `verdict`, a digest of each text judged (`source_rev`, `target_rev`), a
  `run_id` and `created_at`. It has no foreign key: a row whose entry is gone
  stays and its reader ignores it. `record_verdicts(rows)` stores the rows in
  one transaction and returns the number given; a row whose five columns are
  already stored replaces that row's verdict, revs, `run_id` and `created_at`
  and keeps its id; an empty sequence writes nothing and returns 0; a
  `created_at` of `None` is now. `list_verdicts(judge=None)` returns the rows
  ordered by id.
- **Declared by:** `SqliteStorage`, `PostgresStorage`.
- **Honest fallback:** the caller keeps no verdicts and asks the judge again
  about every pair on every run.

### `Capability.CLIENT_REGISTRY`

A `StorageBackend` keeps the clients paired with the server and the single-use
tokens that pair them (#438).

- **Implies:** a `clients` row is one client: `id`, `name`, `spki` (the pin of
  its public key, unique), `enrolled_at`, `last_seen_at`, `revoked_at`. A
  `pairing_tokens` row is one token: its public id `tid` (unique), the SHA-256
  of its secret (`secret_hash`; the secret is never stored), a `name` for the
  client, `created_at`, `expires_at`, `used_at`, `client_id`. Every time is
  whole seconds since 1970 and is given by the caller. `add_pairing` stores a
  token and drops tokens a day past their end. `enroll_client(tid,
  secret_hash, now, name, spki)` uses the token up and adds the client in one
  transaction: its first statement is `UPDATE pairing_tokens SET used_at = now
  WHERE tid = .. AND secret_hash = .. AND used_at IS NULL AND expires_at >
  now`, and a caller for whom that changes no row gets `None`, so of two
  callers racing on one token exactly one enrolls. A `spki` already in
  `clients` raises `ClientKeyKnown` and leaves the token unused.
  `get_client(spki)`, `list_clients()` (by id, revoked ones included),
  `revoke_client(id, now)` (True only for the call that revoked it),
  `rename_client`, `touch_client` and `copy_client` (a row as it is, for a
  copy between stores) are each committed before they return, so another
  process on the same store sees them at once.
- **Declared by:** `SqliteStorage`, `PostgresStorage`.
- **Honest fallback:** `serve` cannot tell one client from another, so it does
  not open the encrypted port and says so at start; `mcm-engine pair` and
  `clients` say the store keeps no registry and exit 1.

## Why an enum and not a method on the Protocol

Two alternatives we rejected:

1. **A `has_vector_search() -> bool` method on each Protocol.** Forces
   every adapter to implement N feature-probe methods even when most
   are obviously false. The enum is a single declarative `set`.

2. **Optional methods on the Protocol via `hasattr`.** Duck-typing
   feature detection makes the contract implicit and untestable. The
   enum is checkable — `Capability.VECTOR_SEARCH in adapter.capabilities`
   is a real boolean, and the conformance suite can assert what each
   reference adapter declares.

## Conformance — what the test suite asserts

`tests/test_capabilities.py` asserts:

- The Capability enum carries the named flags.
- Values are lowercase canonical strings (matches StrEnum convention).
- Each reference adapter declares the *correct* capability set for
  what it actually does — no false claims.

When a future adapter adds VECTOR_SEARCH, the test for that adapter
asserts the flag is present AND that `search_vector(...)` returns
something sensible on a seeded fixture. Adding a flag without the
method is a bug; adding a method without the flag is a bug. The
conformance suite is the place that links the two.

## Adding a new capability

1. Add the enum member with a docstring describing what it implies.
2. Document the implied Protocol method shape (in the relevant
   Protocol's docstring or this file).
3. Add an opt-in conformance test in `mcm_engine.testing.conformance`
   that skips for adapters without the flag and asserts the contract
   when present.
4. Update `docs/contract-versioning.md` to confirm the addition
   doesn't bump `CONTRACT_VERSION` — capabilities are exactly the
   mechanism that lets us avoid that.

## When to bump `CONTRACT_VERSION` anyway

If a capability becomes mandatory (e.g., we decide ALL future
adapters must support DURABLE_SESSION), promoting it from a flag to a
required Protocol method IS a breaking change and bumps the version.
That's the boundary the version exists to mark.
