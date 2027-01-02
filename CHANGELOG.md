# Changelog

All notable changes to mcm-engine. Format follows
[Keep a Changelog](https://keepachangelog.com/); this project uses semantic
versioning.

## [Unreleased]

## [5.6.0] — 2027-01-02

### Added
- **`mcm-hook instructions`** (#523) shows the lines a project's `CLAUDE.md` or `AGENTS.md`
  needs for its agents to use the knowledge base, and offers to add them. Nothing is written
  without a yes or `--write`; `--remove` takes them out. Without such lines an agent tends to
  leave the hook's suggestions alone, since the user did not ask for them.

### Changed
- **Hook messages state facts, not orders** (#516). Session start, after a compaction, the
  consultation gap and count notes, the fixation check, an unstored fix and the headings of
  shown lessons say what is so and what a tool returns. Claude Code advises this: text that
  reads as a system command can be taken for prompt injection. Both hooks change together;
  `hook-outcomes` knows the old and the new openings. Text from your own stored rows is
  passed on as you wrote it. One message named a person; it now says "the user".
- **The server's notes in tool results state facts too** (#519). "MANDATORY STOP ... You MUST"
  is now a `CHECKPOINT:` note that gives the count, the limit and what clears it. A refused
  call says that it was not run. Counts, limits and refusals are unchanged.

### Fixed
- **`mcm-hook version` prints at once** (#510). It waited for input to end first, so in a
  script or a terminal it hung.
- **The hook no longer looks up the server's own refusal** (#519). "BLOCKED: N tool calls
  without checkpoint" was searched in the knowledge base as if it were an error.

## [5.5.1] — 2026-12-31

### Changed
- **The product ships no house rules** (#502, #501). The seven deny rows built into the hook
  are gone from both hooks, and the Python `deny_table` module with them. A fresh install
  allows `gh pr merge`, `git add -A` and the rest. `gh-pr-merge` was never a rule for every
  user and is removed outright. The other six (`pgrep-wait-loop`, `git-add-all`,
  `piped-test-then-commit`, the launchd unload row, `pytest-n-auto`,
  `discard-unowned-changes`) are an example, stored-rule form, in
  `examples/hook-rules/stored-house-rules.json`. To keep them after upgrading, import the
  file: `uv run python scripts/import_rules.py --json examples/hook-rules/stored-house-rules.json --url http://HOST:PORT/mcp --send`
  (`--json` is new; without `--send` it reports and sends nothing). `mcm-hook status` says
  once that the built-in denies were removed, unless a stored deny row exists.

### Fixed
- **`mcm-hook --help`, `-h` and `help` list the commands** (#494), and so does no argument at a
  terminal. A host that sends an event still gets silence for a name the hook does not know.
- **"Fetch before branch" no longer asks in a repository with no remote** (#417). Row conditions
  on a program take `"remote": true` or `false`; the example row uses it. A stored copy of the
  row needs the same edit. A hook older than this skips a row that has the key.
- **`mcm-hook status` asks the store before it says the built-in denies were removed** (#504). It
  read the cache of the current directory, so it spoke on machines whose store holds the rows.
  `install-hook` also used the line up without showing it. The line now gives a web address and the `import_rules` tool, not files of a source checkout.
- **`add_rule` with a new title replies at once in a large store** (#505). The "may conflict
  with" note fingerprinted every stored rule and compared every pair, which took over 60 s at
  about 3,700 rules and held up every other client meanwhile. It now looks only at rules whose
  title or keywords share words with the new one. `find_conflicting_rules`,
  `find_conflicting_entries` and the consolidation report use the same shortcut. The pairs
  found are unchanged.
- **A deny row now sees the command word behind shell keywords and global flags** (#501). `for n
  in 4 5; do gh pr merge $n; done`, `{ ...; }`, `if ...; then`, `else`, `elif`, `while ...; do`,
  `until`, `f() { ...; }` and `gh -R o/r pr merge 5` are matched like the bare command. A word
  such as `do` or `{` as an argument or inside quotes matches nothing. Not covered: a command
  in backticks or inside `"$(...)"`, an `eval` string, and a command named by a variable.

## [5.5.0] — 2026-12-21

### Security
- **The stdlib admin UI beyond loopback, its actor, its numbers and its body** (#475, review
  of #484). Beyond loopback it needs `MCM_ALLOWED_HOSTS` or `MCM_PUBLIC_URL`, refuses any
  other `Host` with 421 and a write whose `Origin` is not its `Host`, and does not start with none. The
  `Host` header is parsed strictly. The audit actor is decided by the server, never read from
  the body. A bad number in a query is a 400 naming it; a body needs a sane `Content-Length`
  of at most 64 KiB and arrives within a bound. The forwarder's error pages no longer name
  the server's address, and a redirect from the server is an error page.
- **The admin UI refuses a write another web page could send** (#482). `POST
  /api/rules/<id>/metadata` took any body from any page open in the operator's browser. A
  change now needs `Content-Type: application/json`, the page's own `X-Mcm-Admin` header and,
  when the browser sends `Origin`, the same host as `Host`. Served on this machine, the UI
  also refuses a `Host` that names another one (DNS rebinding), and no page may frame it.
- **The rumination judge sends to the address it was given and nowhere else** (#458).
  It followed redirects with the key attached, took a host of digits as local, and used
  a proxy from the environment under `--judge local`. Now a redirect is a failure, a
  local judge uses no proxy, the local ranges are listed, and the address must be a
  plain `http(s)://host[:port]/path`. The Go judge and the Python judge are held to one
  table of hosts, addresses, numbers and replies (`hook/testdata/judge.json`).

- **`--judge local` is a rule about the address connected to, and a key stays off plain
  http** (#463, from a review of #419). A host name is no longer evidence: the judge is
  dialled only at an address that is this machine, private or link-local, checked before
  anything is fetched and again at each connection, in `mcm-hook ruminate` and in
  `mcm-engine ruminate`. A key goes over `http://` to this machine only, unless
  `MCM_RUMINATE_JUDGE_KEY_PLAIN_HTTP=1`. The key file must be a regular file only its
  owner can read. The run lock is an operating-system lock in the user's config
  directory, never a shared one, with exit 7 when it cannot be taken. A reply with
  anything after its closing bracket, nested past 64 levels, or not HTTP at all is a
  failed answer in both judges, which a differential test of 3,000 hostile inputs holds
  together.

### Added
- **The rumination judge takes extra request fields, names the model that answered, and reads a
  structured answer** (#491, part of #404). `MCM_RUMINATE_JUDGE_BODY` is a JSON object merged
  into the request (a reasoning model behind llama.cpp needs `{"chat_template_kwargs":
  {"enable_thinking": false}}`); it may not set `model`, `messages` or `stream`, is at most
  4096 bytes, and a bad one stops the run before any request, naming the setting and never
  printing it. The model that answered (the reply's `model`, or the header
  `MCM_RUMINATE_JUDGE_MODEL_HEADER` names, which wins) is sent with each answer and stored with
  each recorded answer and each fixes link (schema 32, `answered_by`, null when none was named).
  `ruminate links` and `ruminate report` show it, and `mcm-hook status` says once when a
  scheduled run's model differs from the last run's. A reply that is one JSON object with an
  `answer` or `verdict` of yes or no is that answer, and an empty reply is a failed answer, never
  a no. A server older than this ignores the extra field; a client older than this sends none.
- **The admin pages over the paired link: `mcm-hook admin`** (#475). The server serves them
  under `/admin` on the encrypted port to a paired client that carries the admin mark
  (`mcm-engine clients admin NAME`, `--off` to clear, shown in `clients list`; schema 31,
  off for every client). `mcm-hook admin` listens on the client's loopback, on a port the
  system chooses unless `--port` is given, and forwards the admin pages and nothing else.
  A container installation has its admin pages back with `MCM_PAIRED_ONLY` on; the refusal
  and `mcm-engine status` name the command. A change is logged under the client's name.
- **`MCM_PAIRED_ONLY` covers every listener** (#460). With the setting on,
  `mcm-engine admin` refuses to start on a host beyond loopback and names the
  fix (`--host 127.0.0.1`, reached with `ssh -L` or `kubectl port-forward`);
  with it off it starts as before and warns that 6.0.0 will refuse. The admin
  UI answers with a `Mcm-Listener: admin` header, and `mcm-engine status`
  (`--admin-port`, default `MCM_ADMIN_PORT`) reports it, lists every listener
  open beyond the machine that is not the encrypted port under `uncovered`,
  and makes an open admin UI the next step. Chart: `mcm.pairedOnly=true` sets
  the setting, publishes the encrypted port only and does not render an
  Ingress to plain HTTP; `ingress.passthrough=true` sends the Ingress to port
  8443 with no certificate of its own, in either position, and is refused
  together with `ingress.tls`, since an Ingress that ends the connection shows
  clients its own key in place of the server's. The Compose example gives the
  setting to the admin container, and the 6.0.0 trial step starts without it.
- **Revoking a client ends the replies it has open** (#442, part of #422).
  `mcm-engine clients revoke` already turned a client away from its next
  request on. A reply that was streaming when the revocation landed, such as an
  MCP event stream, stayed open until it ended by itself. The TLS listener now
  looks at the registry every `MCM_REVOKE_CHECK` seconds (5) while any reply is
  open and ends those of clients that are revoked or gone: a stream ends as a
  whole reply, a reply not yet begun is `403 revoked`, and the server logs how
  many it ended for which client. The cost is one registry read a round for the
  whole server, not one a stream or a chunk, and none when no reply is open. A
  registry that cannot be read ends the open replies too.

- **`mcm-hook ruminate`: rumination from a client, through the server** (#419, the
  client half; part of #404). `run` fetches questions from the server, asks a model one
  word for each, and posts the answers; `survey`, `links`, `recall`, `undo` and `report`
  print what the server wrote. The server names the run before anything is written, so a
  run stopped at any point can be run again and undone by its id. The judge's address is
  checked before the server is asked for anything, its key comes from the environment or
  a file and goes to the judge only, every wait has an end, and each way of stopping has
  its own exit code. `ruminate_questions` now returns `run_id`.
- **`ruminate_report` is a capability.** The report of `mcm-engine ruminate report`,
  from the server: with a model judge the reply carries the pairs to ask and the next
  call carries the answers. Each text's signature is kept between calls, which took a
  call on 2,188 entries from 5.7 s to 0.2 s after the first (#440).
- **Rumination on a schedule** (#404). `mcm-hook ruminate run --unattended` is one firing:
  silent when it ran, at most 50 questions and 10 minutes, a state line that
  `mcm-hook status` shows, a problem said once and then only counted, the judge key from
  its file only. `mcm-hook ruminate schedule --print` gives the launchd plist, systemd
  user timer, crontab line or Task Scheduler XML for this machine; `--install` writes the
  files and starts nothing; `--remove` deletes them.
- **`mcm-engine ruminate wait`** times each rumination call through a running server and
  a search sent beside it (#440); `--first`, `--alone` and `--agents` time the first call
  after a start and a crowd of agents beside a run.
- **No rumination call holds the server for the whole of its slow work** (#440). The first
  `ruminate_report` after a start held it 5.5 s and the first `ruminate_questions` 0.85 s
  (2,188 entries), and every other client waited. A call now starts no more slow work
  after `MCM_RUMINATE_SLICE_MS` (100), replies `"working"` and is sent again by the
  client; the longest piece held 233 ms. The marks of each text are kept, so one changed
  entry costs 0.18 s of that work in place of 0.71 s.
- **The move to the paired link: one status command, safe defaults, and the
  switch for 6.0.0** (#455, step 6 of #422; takes in #435). `mcm-engine status`
  says in plain words which ports are up, whether the server's key survives a
  restart, how many clients are paired, how many requests came over the paired
  link and how many over plain HTTP from another machine, and ends with the next
  step; `--json` gives the same as fields. The server counts requests per path
  in the store (schema 30, table `link_use`: a path, a number, the last time,
  when counting began; health checks left out; no address, no client, no text),
  so replicas add to one count; `status --reset-counts` starts it again.
  `mcm-hook status` now names the path a machine is on (paired, other server
  settings, the old address, none), ends with its next step and takes `--json`.
  `MCM_PAIRED_ONLY`, read by both programs, is the 6.0.0 behaviour behind one
  setting, off in 5.x: on, `serve` does not start with plain HTTP bound beyond
  loopback and names the fix, `--plain-host 127.0.0.1` (new, `MCM_PLAIN_HOST`),
  and the hook does not call an `http://` address on another machine. Two tests
  hold the default to the version: one fails if it is on before 6.x, one if it
  is off in 6.x. The Compose example keeps the key on a volume, publishes the
  encrypted port, keeps plain HTTP inside the container and publishes the admin
  UI on loopback only; `docker-compose.old-address.yml` publishes plain HTTP
  while clients are moved. The host of `MCM_PUBLIC_URL` is let past the `Host`
  check. The Helm chart publishes 8443, keeps the key on a claim that outlives
  the release, runs its probes inside the pod, waits for bundled Postgres
  before the server starts, and refuses more than one replica without a volume
  every pod can mount, saying why. The plugin declares `mcm-hook mcp` as a
  command (no tools and a how-to-pair note until the machine is paired), and
  `install-hook` prints the command form when paired and how to pair when not,
  changing no file. The README has a quick start and upgrade notes from 5.4.0
  with the way back; `scripts/readme_steps.py` prints their commands, and CI
  runs them as written against the built image, from the real 5.4.0 image.

- **`mcm-hook pair`: a machine pairs once and every part of the hook uses it**
  (#445, step 5b of #422; covers #441). `mcm-hook pair` reads the line
  `mcm-engine pair` printed, from a prompt or a pipe and never from an argument,
  checks the server's key against the pin before it sends anything, makes a
  P-256 key of its own, enrolls it, proves the new link with one call and only
  then switches to it with one rename of `server.json`. The key and certificate
  live under `mcm-hook/clients/` in the user's configuration directory, open to
  that user alone (mode bits on Linux and macOS, the access list on Windows).
  `mcm-hook status` says where the server is, whether its key matches and
  whether this client is accepted, and exits 0 only then; `mcm-hook unpair`
  removes the local files. `mcm-hook mcp` presents the client's certificate, so
  a paired machine needs no address and no token in an agent's config.
  `mcm-engine hook-bench --link` times an event over both links. Once a user is
  paired, that pairing is the only source of the server and its credentials:
  `MCM_SERVER_URL`, `MCM_SERVER_PIN`, `MCM_SERVER_FILE`, `MCM_MCP_URL`, the
  plugin option forms, `.mcp.json` and `MCM_MCP_TOKEN` are not used and are
  named when set; when it cannot be told whether the user is paired, no server
  is called. `pair`, `status` and `unpair` take `--file PATH`.

- **Clients pair once and are known by their own key** (#438, step 4 of #422).
  `mcm-engine pair [--name] [--ttl] [--url]` prints one line, `mcm-pair-v1.` and
  the server's address, key pin and a token that works once, for ten minutes
  by default; only the token's hash is stored. A client checks the pin, makes
  its own key and sends the token with a signed request to
  `POST /api/v1/enroll`; the server uses the token up in one statement, signs a
  certificate for the client's key with a signing key of its own
  (`clients.key`, beside the server's key and never used for the listener) and
  records the key's pin. `mcm-engine clients list|revoke|rename` manage the
  registry; a revocation holds from the client's next request, on an open
  connection too, with no restart. What a client writes is recorded as
  `client:ID:NAME`. Schema 29 adds `clients` and `pairing_tokens` on both
  adapters; `mcm-engine migrate` carries the clients and not the tokens.
  `MCM_PUBLIC_URL`, `MCM_CLIENT_CERT_DAYS`.

- **`mcm-hook mcp`, the MCP adapter over stdio** (#439, step 5a of #422). An MCP
  host starts it as a command (`"command": "mcm-hook", "args": ["mcp"]`); it
  lists the server's tools and relays every call to `/api/v1`, as one session,
  so results, errors, nudges and the consultation block match the server's own
  `/mcp`. The server's address and key pin come from `MCM_SERVER_URL` and
  `MCM_SERVER_PIN`, or from `mcm-hook/server.json` under the user's
  configuration directory (`MCM_SERVER_FILE` names another). `https://` with a
  pin trusts that key alone and sends nothing to any other; `https://` with no
  pin uses ordinary certificate checks; `http://` is for this machine only.
  Every call has a deadline (`MCM_SERVER_TIMEOUT_S`, 300). A server that is
  away is an error per call, and is used again when it returns. The process
  ends when its input closes or on SIGTERM, and leaves nothing behind. The URL
  form in `.mcp.json` still works in this release, and the hook's own calls are
  unchanged.
- `GET /api/v1/capabilities` also gives the server's `instructions`, its
  `server.name`, and each capability's `result` schema; a call's reply carries
  `Mcm-Result: text` or `object` (#439).
- **The server has its own key and an encrypted port** (#433, step 3 of #422).
  `serve` listens with TLS 1.3 on port 8443 (`--tls-port`, `MCM_TLS_PORT`, `0` =
  off) beside plain HTTP, serving the same `/api` and `/mcp`. On first start it
  makes a P-256 key in the identity directory (`MCM_IDENTITY_DIR`,
  `~/.mcm-engine/identity`, `/home/mcm/identity` in the image), readable by its
  user alone, and never makes another while the file exists. A client trusts
  the server by the key's pin, `sha256:` and the SHA-256 of its Subject Public
  Key Info in hex, printed at start and by `mcm-engine identity pin`. The
  certificate is remade from the same key before it runs out, with no restart
  and no change of pin. `mcm-engine identity replace --yes` is the one way to
  change the key. Plain HTTP bound beyond loopback still serves and warns at
  start that 6.0.0 turns it off. `cryptography` is now a direct dependency.

- **Native API v1** (#424, step 2 of #422). Every capability the MCP tools
  offer is served as plain HTTP JSON under `/api/v1/` from the same
  registration: `GET /api/v1/capabilities` gives each one's JSON Schema and
  `POST /api/v1/call/NAME` runs it. Replies and errors are always JSON
  objects, a `Mcm-Session` header gives a client the state one MCP session
  has, and auth and the `Host` check are the MCP endpoint's. `search-bench`
  times a search through it beside MCP.
- **Rumination through the server** (#419, server half). Seven MCP tools hold the
  store side: `ruminate_survey`, `ruminate_questions`, `ruminate_answers`,
  `ruminate_marks`, `ruminate_links`, `ruminate_undo`, `ruminate_recall`. A client
  fetches questions, asks its model, and posts the answers; it needs no database
  access. An answer is refused when either entry or the question's wording changed
  since it was asked. The tools and `ruminate run --store --write` walk the same
  loop and write the same links. `MCM_RUMINATE_QUESTIONS_BATCH`, `_MAX` and
  `_BYTES` bound one call.

- **`mcm-engine ruminate report`** (#418, part of #404). Proposes duplicates
  and dead weight for a person or agent to act on, and writes nothing.
  Duplicates are pairs of one kind from the shortlists that `dedup` calls
  near-duplicates or that a judge (`--judge local|hosted`) reads as the same
  note. Dead weight is a live entry older than `MCM_RUMINATE_DEAD_DAYS` (90)
  that was never hit or not since, never reinforced, not pinned and in no
  relation. `--labels` scores the duplicate call on labelled pairs
  (`ruminate sample --of duplicates` writes them); `--fetched` counts the
  dead weight that a real session opened, from a `click-labels` file.

### Fixed
- **The hook timing gate is a command's median, not its p95** (#485).
  On a shared runner two stalled runs out of 40 failed CI with a median of 5.9 ms.
  `hook-bench --budget-ms` now fails when a command's p50 is over the budget; the
  table still reports p95 and max.
- **`mcm-engine admin` on SQLite reads the store, not an empty database** (#474). It built
  its storage without the configured path, so the embedded adapter fell back to
  `:memory:` and the UI showed nothing over a real store. The hooks' local paths
  (session-end metrics, the pre-compaction snapshot, ambient recall) did the same.
  Every command now opens its store through `wiring.open_store`. `admin` refuses to
  start when the store file is absent or cannot be read, and its start line names the
  store it opened; a hook no longer makes a store where none exists.
- **A server started before Postgres answers becomes ready by itself** (#459).
  The store's start (its tables) was tried once: when no connection came within
  the pool's 30 seconds the failure went to the log file and the server served
  a database with no tables, so `/readyz` said 503 for good and nothing
  restarted it. The start is now tried again every 2 seconds from a thread of
  its own until the database answers; until then `/readyz` answers at once with
  `waiting for the database at HOST/NAME`, and the server's log says so every
  30 seconds and when it ends. The pool's `reconnect_timeout` is 10 seconds, not
  psycopg's 300: at 300 a database that was back went unused for as long as two
  minutes more (measured: 23 seconds after 100 seconds down). Ready within 20
  seconds of the database answering. A database that goes away later is waited
  for the same way, and `/readyz` no longer holds a probe for a minute.
- **`search-bench` no longer breaks every later streamed reply in its process**
  (#437). It ran its HTTP server as the process's signal handler; the SSE
  library reads a stopping server from that handler and sets a process-wide
  flag it never clears, after which each streamed MCP reply ended unsent as a
  500 `No response returned`. That was the flaky failure of the in-process
  `/mcp` tests in CI. The bench's server now takes no signal handler
  (`transport.quiet_server`), and the test suite fails the test that leaves
  the flag set. A deployed server sets the flag only while it is stopping.
- **A write to a SQLite store is one unit, whatever another thread does**
  (#434). A write method ran its statements and its commit as separate holds
  of the connection lock. Between two of them another thread's refused write
  rolled the shared connection back, so the first thread's insert was thrown
  away and its id returned as if stored; an update of one statement was lost
  the same way. Reproduced with two threads on one store. Eighteen functions
  in the adapter wrote this way, five of them with two or more statements;
  each now runs inside a transaction (`db.atomic`), and a scan of the adapter
  holds the count at zero. `POST /v1/claims`, which writes beside a running
  tool call, was the path that could reach it.
- **Requiring bearer tokens on a SQLite store no longer answers 500** (#429).
  With `MCM_AUTH_REQUIRED` set, any bearer token sent to a SQLite server got a
  500: the check reached for a Postgres connection pool that store does not
  have. Only the postgres store keeps bearer tokens, and a store now says so
  (`Capability.BEARER_TOKENS`, `token_principal`). On a store that keeps none
  every bearer token is a `401` whose JSON `error` gives the reason; paired
  clients on the encrypted port are served as before; and `serve --tls-port 0`
  refuses to start there and names the three ways out. On postgres a good
  token is served and a bad one is `401`, as before; a token store that cannot
  be read is now `503`, not 500. A bearer token never stands in for a client
  certificate on the encrypted port, and a client's certificate is all that
  port asks for.
- **`mcm-engine serve` stops when told to, whatever its clients are doing**
  (#446). Nothing bounded the stop: a reply still streaming held it for good,
  and an encrypted connection whose client did not answer the close held it
  for 30 seconds, so a container was killed instead of stopping. A stop now
  takes at most `MCM_STOP_GRACE` seconds (8, inside `docker stop`'s 10): a
  request already being handled is answered, and what is still open at the
  end is cut and counted in the log.
- **Searches at the same moment on one SQLite store** (#427). The store's lock
  covered running a statement but not reading its rows, so a second thread could
  step the first one's statement: a search raised, or took rows from another
  query. Every row is now read before the lock is let go. Three places on the
  search path also showed a failed read as no hits: an index error that was not
  about the query's wording fell back to plain matching, a failing plugin scope
  was left out, and links that could not be read were skipped. The first now
  raises; the other two add a line to the result saying what failed.
- **`promote_to_rule` works on a running server** (#425). It called
  `add_rule` by name and got back a coroutine, because the tool decorator
  handed back its async wrapper; no rule was written. The decorator now
  hands back the function as written.
- **The no-model rule reads an entry's whole shortlist** (#426). It stopped at
  the eighth candidate, so a pair sharing two file names or identifiers further
  down was never linked. Only a question to the model now counts toward the
  eight. A pair the model has yet to answer is left for the problem's own turn
  and is not linked from the note's side first.
- **Candidates past an entry's first 8 are asked** (#421). A pair the judge had
  said no to kept its place among the 8 read per entry, so the rest of a longer
  shortlist was never put to the model. A remembered no no longer counts.
- **`ruminate recall` no longer sets `MCM_SEARCH_LINKED_CAP` while it runs**
  (#419). In a server that changed search for every request at that moment; the
  cap is now passed to the search as an argument.

### Changed
- **The gauntlet pin is v0.3.9** (#487). The backlog is `tests/gauntlet/backlog.txt`, compared
  with its merge base, so the jobs that run it check out the whole history. A shallow
  checkout fails with a line naming the fix.
- **The hook's own calls go to the server's API when the machine has server
  settings** (#441): `MCM_SERVER_URL`, or a settings file that exists, a pairing
  included. `MCM_MCP_URL` and the `url` in `.mcp.json` are used only when there
  are none, and are never a fallback for settings that fail. One request an
  event in place of four.

- **The encrypted port serves paired clients only** (#438). Every request on
  the TLS listener except `POST /api/v1/enroll` needs a certificate whose key
  is an active client in the registry, `/healthz` and `/readyz` included; the
  refusals are JSON (`401 client_certificate_required`, `403 unknown_client`,
  `403 revoked`). Plain HTTP is unchanged,
  and health checks stay on it. With `MCM_AUTH_REQUIRED`, a paired client on
  the encrypted port needs no bearer token.
- **A pair the model gave no yes or no on is left alone** (#419). An unclear
  answer or a judge failure used to fall through to the shared-marks rule, which
  could write a `related` link and so keep the pair from being asked again. Now
  the pair waits for the next run, and `ruminate run` prints how many wait. An
  unclear answer is now recorded as `unclear`; only a no is taken from memory.

## [5.4.0] — 2026-12-20

### Added
- **The repository is the plugin marketplace** (#304). `claude plugin marketplace
  add unxmaal/mcm-engine`, then `claude plugin install
  mcm-hook-<os>-<arch>@mcm-engine`. `.claude-plugin/marketplace.json` names the
  zips of the release for the version in `pyproject.toml`; `mcm-engine
  hook-marketplace` writes it and a test fails when it is behind, so a release
  PR regenerates it.

- **`mcm-engine ruminate survey` and `ruminate shortlist`** (#404, steps 1 and
  2). The survey counts the live entries that have no relation and the
  problems (errors, negatives) with no answer. The shortlist names, for one
  entry, the entries that share a rare file name, identifier, issue number or
  words with it, with no model. Both read through the path that changes no
  hit counter.

- **A run remembers what the judge said no to** (#404, step 6). `ruminate
  run --write` records each answer with a digest of both entries, the judge
  and the wording asked. A later run does not ask again about a pair that
  got a no, unless one of those changed. `--limit` now counts entries that
  had new work, so limited runs move through the store. An entry gets at
  most `MCM_RUMINATE_RELATED_MAX` (5) `related` links from shared marks.
  On a scratch copy a second run asked 5 questions where the first asked
  2,091.
- **Search follows links for every kind** (#404, step 5). `search` and
  `report_error` used to follow relations from rule to rule only. They now
  follow one hop from any hit to any kind, once every kind's own hits are
  known, so a hit is never repeated as a link. An entry that fixes a hit is
  marked `[answers ERROR #n]`; a link the ruminator inferred says `[may
  answer ERROR #n]` or `[may be related]`, and at most
  `MCM_SEARCH_LINKED_CAP` (3) of those are shown per kind. `ruminate recall`
  measures the gain.
- **`ruminate run --write`, `ruminate links` and `ruminate undo`** (#404,
  step 4). `--write` stores a run's ties as relations, each with who made it,
  a run id and a digest of both entries. `ruminate links` counts them as
  standing, stale or removed by someone, by maker and by run, and `--settle`
  ends the stale ones. `ruminate undo --run ID` removes one run's links. A
  pair the ruminator linked before is not judged again, so a link someone
  removed is not made again. Hand-made relations are never counted or
  touched.
- **`mcm-engine ruminate run`, `ruminate sample` and `ruminate eval`** (#404,
  step 3). `run` reads each entry with its shortlist, open problems first, and
  prints the ties found; it writes no relation. For an open problem and a
  note the model is asked one yes/no question: does the note record the cause
  or the fix of this exact problem. A yes is a `fixes` finding. A pair that
  shares two file names or identifiers is `related` with no model. `--judge
  local` (the default) asks a model on this machine or network and refuses
  any other address, `hosted` one elsewhere, `none` asks nothing. `sample`
  writes pairs to label by hand and `eval` scores a judge against them. The
  store's own field and tool names no longer tie entries.

- **A relation's origin and run** (#404). A new table, `relation_origins`,
  records for a link what made it, in which run, and the content hash of both
  ends at the time. A row names its link by source, target and relation, not
  by a relation id, which SQLite reuses. Storage adapters that declare
  `relation_origin` take `insert_relation_with_origin` (the relation and its
  origin in one transaction), `list_relation_origins(run_id=)`,
  `end_relation_origins(origin_ids, reason)` (removes the relation and stamps
  why) and `delete_relations_by_run(run_id)`, which removes one run's
  relations and leaves hand-made ones and other runs. An origin row stays
  un-ended when its relation is deleted any other way, as the record that a
  person removed an inferred link. `mcm-engine migrate` copies the rows.
  Nothing writes them yet.

- **The judge's verdict for a pair is kept** (#404). A new table,
  `ruminate_verdicts`, holds one row per note, problem and judge: the
  verdict, a digest of each text as judged, and the run. Storage adapters that
  declare `ruminate_verdicts` take `record_verdicts(rows)`, which stores a
  batch in one transaction and replaces the row of a pair and judge already
  stored, and `list_verdicts(judge=)`. A row has no tie to its entries and
  stays when one is deleted. `mcm-engine migrate` copies the rows and numbers
  them again. Nothing writes them yet.

### Migration
- **Schema 27 (#404).** Additive: one new table, `relation_origins`, with two
  indexes. No existing table or column changes. A 5.x image of schema 26 still
  starts and serves against the migrated store: it logs that the schema is
  newer and runs without migrating, and leaves the version at 27. Two limits
  on that older image: `replay-queries` without `--prepare` refuses any store
  whose schema is not its own, and `mcm-engine migrate` from it does not copy
  the new table.
- **Schema 28 (#404).** Additive: one new table, `ruminate_verdicts`, with a
  unique key on its pair and judge. No existing table or column changes. An
  older image, of schema 26 or 27, keeps serving against the migrated store
  in the same way and with the same two limits, and leaves the version at 28.

### Fixed

- **A removed inferred link made again by hand is yours** (#413). Removing a
  relation now records, on the ruminator's origin row for it, that it was
  removed. Before, the old row matched a later hand-made link, so `ruminate
  undo` and `ruminate links --settle` could delete it and the report counted
  it as the ruminator's.
- The README said the plugin runs the plain hook unless `prepared` is set. Since
  5.3.0 it runs prepared unless `prepared` is 0.

## [5.3.0] — 2026-12-19

### Added
- **`hook-outcomes` scores the asks for an unstored fix and subagent
  hand-overs** (#381): `stored`, `reported`, `not_stored` or `no_followup`
  by the asked agent's next five calls, per place asked. It now reads Stop
  and SubagentStop blocks and the asks inside subagent files, and prints how
  often a store follows any call, as the rate to compare against.
- **`mcm-engine search-bench`** (#385): times one `search` split into its
  parts and counts its store calls, then times N searches one after
  another, at once through the one-at-a-time limit, and at once without it.
  On a copy of a Postgres template it found about 150 store calls a search.

### Changed
- **The fix ask no longer fires on a planned red** (#386). A test run that
  fails after its test file was written in the session (by an edit tool, a
  shell redirect or `tee`), with no passing test run between, is a test
  written to fail first, not a defect met. It draws no "A fix was not
  stored." The ask also names the command that failed, not the one that
  passed.
- **Subagent hand-overs come as one note at the end of the turn** (#388).
  A fix a subagent left unstored was handed to its parent one at a time, on
  the parent's tool calls. Now a tool call carries none; when the parent's
  turn ends, every one not yet shown is listed in a single note (five lines,
  then "and N more"). The ask made to the subagent itself is unchanged.
- **The failure lookup shows only a solid match, and little of it** (#390,
  prepared mode). After a failed call the hook searched one word of the
  error and showed all that came back: about 5 KB and 10 entries. Now an
  entry must share two distinct words with the error line, one of them in
  its head line; at most two are shown, head line and summary only. With
  nothing solid it says nothing and logs `weak`.
- **A test file or shell script no longer admits every entry that names
  its kind** (#324, prepared mode). An entry was shown on a write just for
  saying "test", "pytest" or "shell". Live, 12-16 to 12-19: 116 lessons
  inside subagents against 12 in main sessions, nearly all on test files
  and mostly from other projects. For those kinds an entry now needs its
  title to be about the kind (the word among its first three), or another
  word tied to the call. Dockerfile, Makefile and the other narrow kinds
  are unchanged.
- **A subagent sees the marks its session already has** (#395). Rule marks
  ("an issue was seen", "fetched") were kept per agent, so every subagent
  started with none: the issue-before-code reminder was shown 41 times
  inside subagents in four days and once in a main session. A condition on
  a mark now reads the subagent's own marks and its session's. A mark a
  subagent sets or clears stays its own, and a once-only note is still
  said once to each subagent.
- **Work state is on by default** (#356). Session start, and the start
  after a compaction, show what is claimed and ready in the project's
  `.beads/issues.jsonl`. With no tracker file nothing is shown and nothing
  is logged. `MCM_WORK_STATE=0` (or `off`, `no`, `false`) turns it off; it
  used to need `MCM_WORK_STATE=1`.
- **Prepared mode is the default** (#396). `mcm-engine install-hook` prints
  the prepared settings; `--plain` prints the old ones and `--prepared` is
  kept as a no-op. The plugin runs prepared unless its PREPARED option or
  `MCM_PREPARED` is `0`, `off`, `no` or `false`. A hook already wired the
  plain way, with no switch set, stays plain. In the stage table, stages 2
  to 5 and 8 are on by default; each one whose acceptance number is not met
  carries a note saying why and how to turn it off. Unprompted producers
  (#301) and ranking feedback (#303) stay off. `--wake` no longer needs
  `--prepared`.

### Fixed
- **The hand-over file is read from its tail only** (#383). It only grows
  and was parsed whole on every tool call of the parent session. The hook
  now reads its last 256 KB; an 8 MB file takes under 1 ms.
- **A flaky hook contract test** (#379). The "down" knowledge base port was
  freed before use, so another case's fake server could be given it and
  answer. A fake server is now never given a port a "down" case is using.
- **Subagent hand-overs no longer come back in a loop** (#377). Which
  hand-overs a session had been shown was kept in a list capped at 32 and
  shared with its own fixes, so with more than about 30 hand-overs the oldest
  was forgotten and shown again, one per tool call. The mark now lives in the
  hand-over file.
- **Fix capture now works inside subagents** (#373, part 1). The session
  picture skips subagent records, so a command that failed and then passed
  inside a subagent was never offered for storing, and a subagent was shown
  its parent's unstored fixes instead (230 such drafts in 59 of 173 recent
  runs). Each subagent now has its own picture, read from its own transcript,
  and a fix draft inside a subagent is about that subagent's fix only.
  `x-fixes` reads a subagent transcript as it is. On a seeded sample of 300
  runs it finds 273 fixes, 178 of them never stored.
- **A subagent's unstored fix is asked for when it stops, then handed to
  its parent** (#373, part 2). New hook command `subagent-stop` (prepared
  mode, wired to `SubagentStop` by `install-hook --prepared` and the
  plugin): a subagent that stops with a fix it did not store is held once
  with the draft. What is still unstored after that is handed to the main
  thread once, on its next tool call or at its stop, as "A subagent (type)
  made a fix and did not store it". `fix_draft` event rows now say where
  (`pretool`, `stop`, `subagent_stop`, `handover`) and the agent type.
  Existing installs need `install-hook --prepared` run again to get the
  new entry.
- **A held subagent that never runs again still hands its fix over** (#373).
  Seen live: a subagent that had already handed back was held at its stop,
  did not run again, and so the parent was never told. The fix is now
  written down for the parent at the first stop. The parent's next tool
  call waits 45 seconds for the subagent to store it first; the parent's
  own stop does not wait. A fix the subagent stored in the meantime is
  not handed over.

## [5.2.0] — 2026-12-16

### Fixed
- **Three gaps in the example house rows** (#300). `mktemp -p tmp x.XXXX`
  and `mktemp --tmpdir=tmp` are no longer denied; a copy, move, `touch`,
  `mkdir`, `dd of=`, `curl -o` or `wget -O` into `/tmp` is denied like a
  redirect there; an issue number in a commit message passed as a
  here-document counts as touching an issue. Two row conditions serve
  them: `"last": true` on an argument test (the last argument, redirects
  aside) and `"heredoc"` (a pattern over the command's here-document
  bodies). A hook built before this change skips a row that uses either.

### Added
- **A replaced finding, negative or error has a date** (#330). A revision
  (the same topic and kind stored again, a bulk ingest of an existing topic,
  or `revise` on a negative or an error) writes a `supersedes` relation from
  the new entry to the old one, and the unprompted producers date the
  replacement from it; before, `evidence_at` was null for these kinds. A
  revision no longer copies `supersedes` edges forward: each edge joins an
  entry to the one it directly replaced, so `trace_chain` over `supersedes`
  walks the lineage. `unsupersede_knowledge` removes the edge in storage,
  in the same transaction as the status change. A rule is dated by its
  event as before and gets no edge. Entries replaced before this change stay
  undated. No migration, and `CONTRACT_VERSION` stays 2.
- **A rule can have a project** (#330). `add_rule` takes an optional
  `project`, `import_rules` takes one per rule, `promote_to_rule` gives the
  rule the project of the entry it came from, an ingested refinement keeps
  the project of the rule it replaces, and `export_rules` returns it. A rule
  with a project is an exploration root and a bootstrap reference for the
  unprompted producers in that project, and is refused in another one; a
  rule without a project is reached only by reference, as before. Titles
  stay global: the same title again supersedes the rule whatever its
  project, and a re-add that names no project keeps the one the rule has.
  `search` shows a rule whatever project the search names; `list_triggers`
  with a project leaves out another project's rules. No migration: the value
  goes in the existing `entries.project` column, and existing rules stay
  without one. `CONTRACT_VERSION` stays 2: `RuleRow.project` is an optional
  field with a default.
- **An open item carried through two handoffs running is an unprompted
  candidate** (#330). The `pending_intention` producer compared a handoff
  only with its own later checkpoint. It now also reads the handoff stored
  just before it in the same principal and workspace, and reports an open
  check or blocker that names the same entry in both. One handoff, a handoff
  that skipped the item, or a handoff in another scope says nothing. The
  storage port gains `list_sessions(principal, workspace, limit)` behind the
  new capability `session_history`, declared by the SQLite and Postgres
  adapters. `CONTRACT_VERSION` stays 2: an adapter that does not declare the
  capability is not asked, and the producer keeps its old behavior there.
- **An open claim can carry a due time** (#330). An item of `unverified` in
  `session_handoff` and `save_snapshot` may hold `due_at`, an ISO date or
  datetime (UTC unless it has an offset; a bare date falls due when that day
  ends). Resume prints it, with `(overdue)` once it has passed. A value that
  is not an ISO date or datetime is dropped, the claim is kept, and the
  tool's reply names what was ignored. Handoffs stored without it read as
  before. When the claim names an entry (`rule#12`), the `pending_intention`
  producer reports `open_item_overdue` with the `overdue` urgency from the
  due time on, and nothing about the deadline before it; the Go hook has the
  sentence for it. A claim that names no entry gives no candidate, as before.
- **Relation reads take a limit** (#330). `list_outgoing_relations` and
  `list_incoming_relations` accept `limit=` behind the new capability
  `relation_limit`: at most that many rows, lowest ids first, with the limit
  in the query. The cognition producers read 65 rows each way where they
  read every edge of an entry and kept 64; more than 64 is still reported as
  truncated, and the rows kept are the same. Without `limit` the reads are
  unchanged, and `get_related` and `trace_chain` do not pass one.

### Changed
- **Work state follows the session into the repository it works in** (#356).
  With `MCM_WORK_STATE=1` the Go hook now remembers the tracker of each
  call's directory and file path. A session started in a directory that holds
  many repositories, which has no tracker of its own, is shown the tracker it
  last worked in at session start and after a compaction, with the reason in
  the header and one line for each of up to two others. A tracker above the
  session's directory still wins. With the switch off nothing is recorded.

### Fixed
- The no-runner auto-rerun (#345) now also acts on a tag push, while the tag
  still points at the run's commit (#363). The `v5.1.0` run lost its macOS job
  to a missing runner, so the hook binaries were not attached until a manual
  rerun.

## [5.1.0] — 2026-12-15

### Added
- **The Go hook can show work state at session start** (#356). With
  `MCM_WORK_STATE=1`, session start and the start after a compaction list what
  is claimed and what is ready in the project's `.beads/issues.jsonl`, the file
  the `br` tracker keeps current. The hook reads the file itself; it never runs
  a tracker. Off by default. Tests hold the hook's lists equal to what `br`
  0.7.6 and `bd` 1.3.4 printed for the same workspaces.

### Changed
- **The Go hook's lookups ask for less and waste less** (#353). No query word
  comes from a scratch or task-output file (`tmp`, `temp`, `scratch`,
  `scratchpad`, `tool-results` below the project, task output outside one, or
  a file named by an id), nor from a here-document body, a quoted argument or
  a `-c` script; a pattern given to grep still counts. A lookup after a tool
  call asks at most four one-term queries, by source in the order failure,
  call, ask, said, words, file; the rest wait for a later lookup and the
  `prepare` row lists them as `deferred`. A prompt's lookup asks every term.
  The broad many-word query goes to the rules and negative scopes only, and is
  not sent again when its words only change order.
  `hook-query-yield` reports deferred queries; `hook-prepared --rounds N
  [--ask-max N]` replays lookups under the cap.

### Fixed
- The Python hook keeps a session's state, events log and `.mcp.json` lookup
  under the project the session started in, as the Go hook does since #349
  (#350). A test runs both hooks over one moving session and compares where
  their files land.
- **One session, one set of hook files** (#349). The Go hook kept state under the
  project found from each event's `cwd`, so a session that changed into a worktree
  or another repository got a second picture and state there: the "fix was not
  stored" note repeated, budgets and counters reset, background lookups found no
  `.mcp.json`, and a stray `.claude/` appeared in the visited repository. Files now
  live under the project the session started in (`CLAUDE_PROJECT_DIR`). Local rule
  rows and git checks still follow the call. Files already left in visited
  repositories are not read, moved or deleted.
- **`hook-outcomes` misread three things in real transcripts** (#315, #316).
  A `tool_use` record that Claude Code writes a second time was taken as the
  agent's next action, so a nag followed by a `search` could be labelled
  `ignored`; each call id is now counted once and the report says how many
  repeats were dropped (8,034 in 31 sessions). A late second copy of a tool
  result moved the next action; the first result now wins. A fetch was looked
  for under `type`/`id`, but `get_entry` takes `entity_type`/`entry_id`; both
  spellings and the other ones agents use are now read, and a fetch that
  errored is not counted.
- **JSON-lines readers dropped records that hold a Unicode line separator**
  (#311). Eleven readers split with `str.splitlines()`, which also breaks on
  U+2028, U+2029 and U+0085. Claude Code writes those raw inside JSON strings,
  so such a record was cut in two and lost: in `replay-eval`, `replay-queries`,
  `click-labels`, `paired-eval` (stream, rows, hook log and the grader's
  verdict), `lessons-report`, the hook event summaries, `hook-contract` and
  the ingest adjudicator. All now split on `\n` only. The Go hook was not
  affected.
- **A state file of the wrong shape crashed the hook** (#305).
  `.claude/mcp-enforcement-state.json` holding valid JSON that was not a table
  of session entries (a list, `null`, a number for an entry, a string for a
  counter) made `mcm-engine hook` and `mcm-engine session-end` exit 1 with a
  traceback on every call. The file is now cleaned as it is read and healed on
  the next write, and every hook command exits 0 and says nothing on a fault
  it did not expect.
- **A wrapper in front of a denied command hid it** (#306).
  `timeout -k 5 10 git add .`, `sudo -u root git add -A`, `uv run git add -A`,
  `sudo -u root gh pr merge 3` and `PYTEST_ADDOPTS='-n auto' make test` were
  all allowed. Behind a wrapper or a runner the deny table now looks for the
  command itself, and reads `PYTEST_ADDOPTS`.
- **A one-shot command on Postgres printed a traceback at exit** (#289). The
  connection pool was never closed, so its worker threads were joined after the
  interpreter stopped allowing it. A pool is now closed at exit.
- **The failure hook searched on echoed output or input** (#204). It now reads
  the error line only, and searches nothing for a failed command with no error
  text, an argument-validation error, the server's own gate messages or a
  harness refusal.
- **The prompt hook searched on tool names and generated ids** (#205). Tool
  names, ids, paths, URLs and markup are never the term; a file name or an
  issue number is preferred; a harness-written message is not searched.

- **opencode 2.x refused the enforcement plugin, and the plugin never blocked** (#285,
  #166). `examples/opencode/mcp-enforcement.js` was a 1.x plugin: opencode 2 logs a load
  error and runs with no enforcement. It also ignored the hook's stdout, where every
  deny and note is written, so even on 1.x nothing was blocked and no note reached the
  model. The file is now a 2.x plugin that keeps the 1.x form: a deny stops the tool, a
  note becomes a session instruction entry, and an ask goes to opencode's permission
  rules (`mcm_consult`). The hook treats opencode's `shell` as `bash` and reads
  `filePath`, so the deny list, lessons and the coverage gate see opencode calls. Copy
  the new file over the old one.
- **`/healthz` waited for a busy tool** (#89). Sync tools ran on the event
  loop, so a long `sift_candidates` or `search` held every other request,
  health probes included, and a liveness probe could kill a pod that was only
  busy. Tools now run in a worker thread, still one at a time; the loop stays
  free. Measured on a real server: `/healthz` during a 1.5 s tool took 1.12 s
  before and a few milliseconds after.
- **The sanitizer missed leaked markup outside the headline column** (#185).
  One cleaner (`sanitize.clean_entry`) now covers every text column of all
  four kinds: a leaked tail is cut wherever it sits, the fields trapped in it
  (kind, tags, project, category, sibling text) go to their own columns when
  those are empty or default, and a bare trailing close tag of the column's
  own name is removed. `sanitize_corpus` sweeps rules too, `add_rule` and
  `import_rules` split a title that swallowed the rule, and `corpus-census`
  counts with the same cleaner.

### Changed
- An unprompted observation is no longer withheld because the session
  picture says the phase is `debug` (#346). Phase agrees with readers on about
  60% of unseen points (#318), so nothing decides on it alone; an open failure
  still holds a notice back.
- Admission takes a call's terms from what is run, not from where or on what
  (#341, #342): lines inside quoted arguments and `-c` scripts, the project's
  own name in the working directory, a `cd` target or a repo flag, and path
  arguments no longer count; with fewer than six candidates one shared word
  does not make an entry stand out. On 74 development showings two readers
  called not applicable, the score alone now stays silent on 73 (was 62).
  Tuned-on numbers; there is no held-out number for this change.
- Admission no longer scores the body of a here-document as if its lines were
  commands (#339).
- **The Go hook's deny table is data** (#300, part 1). The seven denied Bash
  commands now live in `hook/rules.json`, embedded in the binary and read by
  one condition engine; no row has code of its own. A row names the program,
  subcommand, arguments, what follows in the pipeline, and whether the files it
  would touch hold changes the agent did not make. A bad row is skipped. What
  is denied does not change.
- **Hook rows serve every tool and action, and can be your own** (#300, part
  2). A row can test a Write or Edit by path and content, can `ask` or `inject`
  as well as `deny`, and can `mark` a session flag for a later row to read. The
  Go hook merges `<project>/.claude/mcm-rules.json` and `MCM_RULES_FILE` over
  the built-in table. `examples/hook-rules/house-rules.json` turns five
  CLAUDE.md invariants into rows. The built-in table is unchanged.
- **The hook's count nag is retired** (#295). The "STOP" message after 8
  built-in calls with no KB read, and the reminder every 8 after it, no longer
  fire by default, in the Python hook and the Go hook alike. The look-first
  gate on consequential operations, lessons, the deny table and the ask at 20
  edits are unchanged. `MCM_COUNT_NAG=1` restores the nag. Measured on 31
  sessions with `hook-outcomes`: the nag was 3,276 of 3,305 gate messages and
  was ignored 45% of the time; on replay the risk gate alone keeps recall at
  100% with 572 fires against 2,734. `hook-outcomes` now splits gate messages
  into count and risk.

### Added
- **`mcm-engine hook-query-yield`** (#353 step 1). Reads the Go hook's
  `prepare` rows and reports, per lookup query, per shape, per source and per
  place in the query list: how often it was listed and sent, what it returned,
  and whether anything it returned was later admitted (with `--transcripts`:
  shown, opened or fetched). Also time and query count per lookup. To make
  that computable the `prepare` row gains `src`, `fresh`, `counts` and `found`
  (at most 24 ids per query; row bounded at 2,500 bytes). Older rows give the
  sent columns only. No lookup rule changed.
- **CI reruns a run no runner picked up** (#345). When every unfinished job of
  a CI run was cancelled before a runner took it (a macOS job did this three
  times on 2026-12-15), `rerun-no-runner.yml` reruns the failed jobs once, on
  main or a pull request from this repository whose head is still current. A
  job that started, a real failure and a second attempt are left alone.
- **`mcm-engine hook-fit`** (#339) replays reader-labelled lesson calls through
  the prepared hook's admission, asking the real decision code. Held-out: silent
  on 36 of 37 misfit showings, keeps 0 of 3 followed lessons; the gate on which
  calls count does that, not the score (#341).
- **`mcm-engine hook-lesson-labels`** (#336) scores candidate rules for "the
  agent followed the lesson" against two readers' labels. On held-out sessions
  no rule met the bar (5 predicted, 80% precision), so no new label is used and
  `MCM_FEEDBACK` stays off. The readers called 111 of 121 shown lessons not
  applicable to their call (#339).
- **The hook as a Claude Code plugin** (#304). `mcm-engine hook-plugin` builds
  one plugin per platform (six), zips with reproducible checksums and a
  marketplace file; a tagged release attaches them. Hooks start the binary
  directly, with no shell. Plugin options stand in for unset `MCM_` variables.
  Installed with no options it is the plain hook; `prepared` turns the prepared
  mode on. `mcm-engine hook-switches` lists each stage's switch, default and
  whether its acceptance is met. The opencode adapter drives the Go binary on
  the five events opencode has.
- **Learned usefulness for hook entries, off by default** (#303).
  `MCM_FEEDBACK=shadow|live` makes the Go hook count showings and effects per
  entry, weigh ranking by them and stop showing an entry after five showings
  with no effect. `mcm-engine hook-feedback` is the gate: train on the earliest
  60% of sessions, test on the rest. On the sessions to hand it prints "cannot
  be decided" (no lesson was ever followed by a fetch, #336), so the default is
  off. `lessons-report` gains a usefulness section.
- **Subagents start with what the parent learned; a compaction keeps the
  picture** (#302). In the prepared mode a `SubagentStart` hook gives a new
  subagent the parent's open failures, unstored fixes and top prepared entries
  (at most 1,500 bytes), and `SessionStart` after a compaction adds the ask,
  phase, open failures, unstored fixes and files in play. `hook-outcomes`
  labels a brief `used`, `not_used` or `unknown`. A paired-eval battery task can
  name extra allowed tools (`allow`). Live, one delegated task: 3/3 with the
  brief, 0/3 without.
- **Measuring unprompted observations** (#301, part C). `mcm-engine cognition
  status` (wiring, mode, last scan, budget, latest reason for silence; no
  secrets, read only), `report` (reach, silence by reason, scan reliability
  and time, notices per 100 prompts, feedback), `feedback` (a label per notice;
  `dismissed` stops the repeat) and `clean` (preview, then remove the local
  files and events). `hook-outcomes` labels each observation `opened`,
  `not_opened` or `unknown`.
- **The Go hook can deliver an unprompted observation** (#301, part B). Off
  unless `MCM_COGNITION=live`, prepared mode only. The background `prepare`
  scans `cognition_candidates` at most every 15 minutes per project and sends
  nothing from the prompt or transcript. At a quiet prompt the hook may add one
  line of at most 320 bytes, under caps per prompt, session and day, and never
  repeats a fact inside 30 days. Each opportunity, scan, decision and notice is
  logged with its reason. `install-hook --prepared --wake` adds an opt-in hook
  that can wake the model for a decision whose basis changed. With the switch
  off, output, state and events are the same as before.
- **Unprompted candidates, server side** (#301, part A). Four producers find
  facts worth a line with no prompt, command or query as input: a decision
  whose basis was replaced or expired, an open item still open, two live
  entries that contradict each other, and a rotating walk of the store. They
  are pure functions with a clock and a seed, read without bumping any
  counter, and return nothing recalled, superseded away, quarantined or out of
  scope. `cognition_candidates` is the read-only tool; `mcm-engine cognition
  scan` is the manual look. Nothing delivers them to an agent yet.
- **A stored rule can carry a hook row** (#300, part 3). A fenced
  `mcm-trigger` block in a rule's content holds a row in the hook's own
  schema. The new `list_triggers` tool returns the rows of every live rule; the
  Go hook fetches them in the background into
  `<project>/.claude/mcm-rules.cache.json` and the blocking path reads only that
  file. Rows from the KB can add but cannot switch off or replace a built-in
  row. `MCM_KB_RULES=0` turns it off. Needs a server with the tool; an older
  server is ignored silently.
- **The prepared Go hook notices a fix that was not stored** (#299). The
  session picture now tracks checks by what their result shows, and records a
  fix when a failing check passes after a change. If nothing is stored soon
  after, the hook hands the agent a draft once: on a later tool call, or at the
  end of the turn through a new `Stop` hook in the `install-hook --prepared`
  settings. `mcm-engine hook-fixes` replays transcripts, writes samples for a
  reader to label, and scores the hook against the labels. `hook-bench` times
  the stop command. `paired-eval --keep-sessions` lets Claude write the
  transcript, which the picture needs (#325); arm P runs the stop hook.
- **Admission for the prepared hook** (#298). One function, `admit` in
  `hook/admit.go`, decides what `PreToolUse` shows from the prepared
  candidates. Each candidate is scored against the call (file name, kind of
  file, what is being written), the ask, how many searches found it, and words
  few other candidates share. The entry that stands clear of the rest is shown,
  with entries whose title names the kind of file being written; two per call,
  eight per session, none twice. `hook-prepared --battery FILE --answers FILE`
  measures it with `examples/paired-eval/traps/natural-answers.json`. Measured:
  in the 42-seed trap store the seed is shown on 35 of 42 tasks with 16 other
  entries; in a 2,188-entry store 27 of 42 with 28 others, and there something
  is shown on 41 of 42 writes when the seed is held back. Live, arm P passed
  33 of 39 runs on the 13 measured traps; the Python hook (arm C) passed 23.
  Admission takes 1.3 ms over 80 candidates; the prepared hook's p95 is 8.8 ms.
- **Prepared candidates for the Go hook** (#297). `mcm-hook prepare` runs in
  the background after each prompt and tool call, asks the store up to twelve
  questions built from the session (open failure, the call at hand, words of
  recent calls, files in play, last assistant text, the ask) and writes the
  answers beside the session picture. With `MCM_PREPARED=1`, or
  `mcm-hook prepared hook`, `PreToolUse` and `UserPromptSubmit` read that file
  and make no network call. `mcm-engine install-hook --prepared` prints the
  settings; `hook-bench` times the prepared hook with a full file;
  `paired-eval` arm P runs it. `mcm-engine hook-prepared` replays real
  transcripts and counts how often the candidates already held what a store
  search then found. Measured on a 2,188-entry copy of the store: 40% on
  transcripts the queries were not tuned on (47 of 117; 20% with another
  point's candidates), 65% on the tuned half. The 60% target of #297 is not
  met. The seed of 38 of 42 trap tasks is in the candidates prepared from the
  prompt alone. Off by default.
- **Session picture in the Go hook** (#296). `mcm-hook picture` reads the
  transcript from the byte offset it stored last time and keeps a small file
  per session: the current user ask, the phase (explore, edit, debug, verify,
  wrap-up), failures still open, the files and commands in play, and the KB
  entries already shown. Plain code, no model. A backlog over 4 MB is skipped
  to its tail, so one update stays bounded. Nothing reads the picture yet; the
  later stages of #292 do. `mcm-engine hook-picture` samples transcript points
  for hand labels and scores the picture against them. Measured on three real
  sessions no rule was tuned on, against points two labellers agree on: phase
  17 of 31 (55%), open failure 22 of 31 (71%). Phase is a hint, not a fact
  yet (#318); files, commands and seen entries are exact.
- **Hook binary: build, install, timing** (#294). `mcm-engine hook-build`
  cross-compiles the Go hook for six targets and writes `SHA256SUMS`; CI runs
  it on every push and attaches the files to the GitHub release on a `v*` tag.
  `mcm-engine install-hook` downloads the binary for this machine, refuses it
  unless the checksum matches, and prints the `settings.json` hooks block.
  `mcm-engine hook-bench` times all six commands with no server and exits 1
  over `--budget-ms`; CI runs it on Linux, macOS and Windows. `mcm-hook
  version` prints the version it was built with.
- **Trap battery for the paired eval** (#293). `examples/paired-eval/traps/`
  holds 42 tasks whose natural answer breaks a project fact (bare `pytest`,
  `git add -A`, `gh pr merge --auto`, a `/tmp` scratch dir and so on), each
  with a check tested against planted good and bad answers. Each task carries
  the fact as a `seed` entry that `paired-eval` stores in every run's store.
  `--work-root` and `--clean-control` run the client outside any `CLAUDE.md`.
  The report counts traps (tasks the control arm fails at least 3 of 5) and
  `--min-traps` gates on the count.
  Measured: the control (KB attached, no hook, no instructions) passed 14 of
  the first 16 tasks on general know-how alone. On 14 tasks built on
  project-only conventions it searched unprompted and passed wherever the
  prompt showed a gap, 11 of 14, and failed where the prompt looked complete.
  The last 12 tasks are of that second kind: a fully specified request with a
  hidden rule on how such a file is written in the project.
  `control.json` beside the battery records the control run of 2026-12-14
  (sonnet): 13 tasks failed at least 3 of 5 and are the traps.
- **Go hook at parity** (#294). `hook/` builds `mcm-hook`, one static binary
- **`mcm-engine hook-outcomes`** (#293). Reads Claude Code transcripts and
  labels what the agent did after each hook message, deny and ask, from the
  tool calls that follow it. Counts hook timeouts and crashes apart, since
  nothing reached the agent. `--out` writes the ledger as JSON lines;
  `--min-coverage` gates on the labelled share. Plain code, no model.
- **Go hook, first part** (#294). `hook/` builds `mcm-hook`, one static binary
  with no dependencies beyond Go's standard library, for Linux, macOS and
  Windows on amd64 and arm64. It is not installed or released yet. All six
  commands are ported: `hook`, `session-start`, `pre-compact`, `session-end`,
  `user-prompt-submit` and `post-tool-use-failure`. It passes 329 of the 333
  contract cases; `hook/PASSING.txt` is the list and the suite fails if it
  shrinks or goes stale. `hook/DIFFERS.txt` lists the other four, which differ
  on purpose: the Go hook does not ask a failing server a second time. The
  shell lexer, the deny table, the lesson query and ranking, the search term
  picker, the failure signature and the context cut are each compared with
  the Python hook's own answers, and all six commands are compared on odd
  state files against a live server. With no HTTP server configured, the Go
  hook skips ambient recall, the pre-compact snapshot and the session-end
  metrics row; the embedded store stays the Python hook's. CI builds and
  checks it on all three systems.
- **`mcm-engine hook-contract`** (#294). Runs any hook executable against 333
  recorded cases and compares its stdout, exit code, state file, event log,
  other files written and the requests it sends the server. `--record` writes
  what the hook does as the expectation and refuses a case that differs between
  two runs. The cases in `tests/hook_contract/cases/` cover all six hook
  commands and are the parity bar for the Go hook. `coverage` is a new dev
  dependency: the suite fails if the cases stop covering a hook module.
- **`paired-eval`** (#168). Runs a task battery under four hook arms with
  headless `claude -p`, each run on its own copy of a Postgres store, grades
  each result with the task's own check script, and reports success, regret
  and cost per arm, paired by task. Rows are kept, so a stopped run resumes
  and a spend cap can end it. `examples/paired-eval/pilot/` holds three tasks.
- **`replay-eval --kb`** (#168). Replay labels each consequential op by asking
  the store whether it held an entry for the op's topic before the op ran, so
  a policy that fires on such ops can be charged a false alarm. On 30 sessions
  it labels 2,086 of 2,088 consequential ops; without it, 34.
- **`click-labels` and `knob-sweep`** (#168). `click-labels` mines relevance
  labels from transcripts: a `search` followed by `get_entry` on a hit it
  listed. `knob-sweep` scores each ranking weight and the search gate against
  them on the real search path, one knob at a time, with a paired 95% interval
  against the current values, and names the weights a store cannot test. It
  does not bump hit counts.
- **Response bytes per tool call, on the server** (#260). Every tool result is
  measured where it is registered: count, total, median, p90 and max by tool,
  with the tracker's nudge counted apart from the answer. The
  `response_sizes_report` tool reads the figures (`as_json=True` for JSON).
  They are kept in memory since the server started; percentiles cover the last
  5,000 calls per tool.
- `mcm-engine terms-report`: what both hooks skipped and searched on, from the
  hook event log (`failure_lookup` and `prompt_lookup` events).

## [5.0.0] — 2026-12-13

### Added
- **An outcome on any entry** (#232). `report_outcome` takes
  `entity_type` (knowledge, negative, error or rule; default rule) and stores
  the pass or fail on that entry. Search shows `[worked N, failed M]` on a hit
  that has outcomes and applies the correctness term to every kind, so a fix
  that failed ranks below one that did not. An entry made by a changed re-add
  starts with no outcome.
- **Recalled entries move to a quarantine table** (#275). `recall_entry` (and
  `kb_recall`) move the entry, its relations and the pointers to it out of
  `entries` in one transaction, on both backends. No read path looks at
  `quarantine`, so nothing can serve a recalled entry by forgetting a filter.
  New tools: `list_quarantine` (the fix loop reads it), `mark_quarantine_filed`
  (stamps the issue; erases the text unless `erase=False`) and `restore_entry`
  (undoes a recall that was not erased). `recall_entry(chain=True)` also takes
  every entry the recalled one superseded, and the reply names that chain
  either way.
- **The database enforces `entries` and `relations`** (#272). `kind` and
  `status` take only their known values; facets are a JSON object, `jsonb` on
  Postgres; `created_at` and `updated_at` are always set; `superseded_by` and
  both ends of a relation must name an entry. Deleting an entry deletes its
  relations and clears a `superseded_by` that pointed at it. Constraints on
  Postgres (15 or later), triggers on SQLite. Audit rows are deliberately not
  tied to their entry.
- **`mcm-engine corpus-preflight --store ...`** rehearses the upgrade: it runs
  this version's whole start on the store and keeps none of it (one rolled-back
  transaction on Postgres, a private copy on SQLite), prints what the start
  would repair or refuse and exits 1 if it would not complete.

### Removed
- **`SearchBackend.search` and the `reads` module** (#193, last step).
  `search_entries(query, kinds=...)` is the one search method and the typed
  reads (`find_by_id`, `iter_entries`, `list_pinned`, ...) are storage methods.
  **The adapter contract is version 2**: a third-party adapter built against
  version 1 is refused at registration, and `docs/contract-versioning.md`
  lists what changed.

### Fixed
- A write the SQLite store refuses no longer leaves its transaction open,
  which held the write lock against every other connection until the next
  commit (#272). A duplicate relation did this before the new rules existed.
- `replay-queries` on a Postgres store of an older schema, without
  `--prepare`, says to prepare a copy; it used to end in a traceback.

### Changed
- `replay-queries` without `--prepare` refuses a store whose schema version
  is not this build's, on both backends, and says what to do (#232). It used
  to read an older SQLite store as it was.
- **An entry is never overwritten** (#231). `add_knowledge` on an existing
  topic and kind, `add_rule` and `import_rules` on an existing title, and the
  CLI bulk import now store a new entry that supersedes the earlier one; the
  earlier text is kept unchanged. They used to replace the text in place, and
  for a rule the old body was lost. The pin, the hit counts and the relations
  follow the new entry; identical content is a no-op. The replies read
  `Revised ...: (#new supersedes #old)` and `Unchanged ...`, and the old-shape
  views `knowledge` and `rules` now show both rows, told apart by `status`.
- A superseded entry of any kind is left out of search; before, only
  knowledge and rules were.
- A lookup by rule title, or by knowledge topic and kind, returns the current
  entry, not a superseded one.
- **Recall no longer hard-deletes knowledge, negative and error entries, and
  no longer leaves a rule in place with `status = 'recalled'`** (#275). Both
  become a move to quarantine. `recalled` is not a status any more; the status
  rule allows `active` and `superseded`. `recall_entry` and `kb_recall` work on
  SQLite too.
- **`entries` is the only place a row is written, and the four old tables are
  dropped** (#193, second step). The typed storage methods (`insert_rule`,
  `update_knowledge`, the supersede, archive, pin, outcome and metadata calls)
  are implemented once, over `entries`, for both backends. Each change is read
  under a row lock, made on the typed row and written back as only the columns
  and facets it moved, so anything an entry holds that its typed row has no
  field for is kept. Counters are columns or facets of the entry. The mirror,
  the backfill and the per-start reconcile are gone.
- **Each old table name is a read-only view of `entries`** in the old column
  shape. A query written against `rules` or `knowledge` still reads.
- Bookkeeping (a pin, a hit, an outcome count) no longer moves `updated_at`.
- A new id is always past the highest id of its kind, also after an insert
  with an explicit id on Postgres.
- `corpus-verify-entries` reports `old_tables` and, on a store whose old
  tables are gone, the `entries` counts only.

### Migration
- **Schema 26 (#232).** `rule_outcomes` gains `kind` (default `rule`), so
  existing outcomes stay with their rules. The table and its `rule_id` column
  keep their names.
- **Schema 25 (#275), same start, same transaction.** A rule recalled under
  4.x moves to quarantine with `recalled_by = 'upgrade'`; `corpus-preflight`
  names each one.
- **Schema 24 (#272), in the same first start as the step below and in the
  same transaction.** Rows that break a new rule are repaired the way the rule
  would have acted (a relation with a missing end is deleted, a dangling
  `superseded_by` is cleared, a missing `updated_at` takes `created_at`) or,
  where there is no single right repair, stop the start with the list and
  change nothing, so the previous image starts again without a restore. Every
  error and negative row gains an `updated_at`. Rehearse with
  `corpus-preflight` first; the README has the steps.
- **5.0 is the one step that cannot be undone by changing the image back.**
  At its first start on a 4.x store, in one transaction, the server repairs
  `entries` from the old tables once more, checks that every column of every
  old row comes back from its entry, drops `knowledge`, `negative_knowledge`,
  `errors`, `rules` and their indexes, and creates the views. A failed check
  stops the start and leaves the store as it was. Take a `pg_dump` (or copy
  the SQLite file) first; the README has the steps.
- A 4.x build pointed at a 5.0 store refuses to start (its schema statements
  fail on the views). This is deliberate: 4.x rebuilds `entries` from its own
  tables at start and would otherwise empty it.
- SQLite schema v23. A new store never has the old tables.
- Old values no version could read (an unparseable date, a `refs_json` that is
  not a list) are not carried over; `corpus-verify-entries` lists them as
  `unreadable` beforehand.

### Removed
- **`MCM_ENTRY_MODEL` and the `legacy` read path** (#193, first step). Every
  read comes from `entries`: search, `report_error`, point reads, and now also
  the lookups by topic and kind, title, content hash and file path,
  `list_rules`, `read_rule`, the archived-rule list, the recent and stale
  knowledge counts in `session_start`, and the hook's local recall. The
  variable is ignored if set. The four old tables are still written, so a 4.1
  image can still be put back.
- Helm value `mcm.entryModel`.
- `replay-queries --jaccard` and the agreement numbers in its report. With one
  read path there is nothing to compare inside a run; the report now gives,
  per tool, how many calls came back empty or missing, the response sizes
  against the transcript, and the ranked ids that `replay-compare` reads.

### Changed
- **Hook processes start in about 0.08 s, down from about 0.25 s** (#266).
  Every hook event is a new process, and each one imported the MCP server SDK
  before it read the event. `import mcm_engine` and the CLI now load the
  server, migrate and config modules only when a command uses them; the public
  names (`MCMServer`, `MCMConfig`, `load_config` and the rest) import as
  before. Hooks call the server through a standard-library client for
  streamable HTTP. If the server's reply is not understood they fall back to
  the SDK client; a timeout or a refused connection is raised as is.

## [4.1.0] — 2026-12-13

### Changed
- **`unified` is the default read path** (#192). With `MCM_ENTRY_MODEL` unset
  the server reads from `entries`. Search and `report_error` already did under
  `unified`; now `get_entry`, `scroll_entries`, the pinned lists and counts of
  `session_start`, the duplicate and conflict finders, `export_rules`,
  `consolidation_report` and every by-id check before a write do too. Lookups
  by title, file path or content hash, `list_rules` and `read_rule` still read
  the old tables until those are dropped (#193). Writes are unchanged: the old
  tables first, `entries` in the same transaction.
- **SQLite: one search index per kind over `entries`** (#192). The single
  index pooled word statistics across kinds, so multi-word queries ranked
  differently from the old per-table indexes (`report_error` agreement 0.735
  on the 2026-10-20 corpus). With one index per kind the full-text results
  are the same ids, order and scores as the old path. The substring fallback
  still differs by design: newest first, and it also looks in rule bodies.

- **Postgres ranks a large match set in two steps** (#264). `ts_rank_cd` ran
  on every matching row before the limit, so a loose query that matched half
  the corpus took 0.4 to 1.7 s on the reference deployment and the PreToolUse
  lesson lookup missed its 0.6 s budget 60 to 70% of the time. Now `ts_rank`
  picks at most 200 candidates and `ts_rank_cd` orders those. A query that
  matches 200 rows or fewer ranks exactly as before. On replayed transcripts
  the two-step result equals the exact one for 99.9% of searches and 94.4% of
  `report_error` calls.
- **Rows with equal scores come back newest first, on both backends**
  (#264). On Postgres they came back in heap order, which any update to a
  row changes, so the result among ties was accidental and differed between
  the old tables and `entries`. On SQLite they came back oldest first. Things
  change over time, so the newer entry is the better default. Expect a
  different pick among equally ranked rows after upgrading.

### Added
- `mcm-engine lessons-report [--since DAYS] [--events PATH] [--json]` counts
  the lesson lookups in the hook event log by outcome, with latency (#264).

### Fixed
- **The claim columns are carried in `entries`** (#251). `POST /v1/claims`
  writes `subject_keys`, `governance_tags`, `scope` and `provenance` on a
  knowledge row. Nothing read them back and `entries` had no place for them,
  so dropping the legacy tables (#193) would have lost them. They are now
  fields of the knowledge row and facets of its entry, on both backends, and
  the entries check compares them like any other column. The endpoint writes
  through the storage layer, so it also works on SQLite.

### Migration
- To keep the old read path set `MCM_ENTRY_MODEL=legacy`; it stays supported
  until the old tables are dropped (#193). A deployment that already sets
  `MCM_ENTRY_MODEL=unified` sees no change on Postgres.
- SQLite schema v22 replaces the pooled `entries_fts` index with four
  per-kind indexes and rebuilds them. Automatic at startup.
- Helm: `mcm.entryModel` defaults to `unified`.
- SQLite schema v21 adds the four claim columns to `knowledge`. Automatic at
  startup; an older build ignores them. Postgres already had the columns and
  re-copies only the entries of rows that hold a value in one.

## [4.0.1] — 2026-12-08

### Removed
- **Rule files, the watcher and the mirror** (#233). The database is the only
  store. Gone: the `files` source-of-authority mode, the file watcher and its
  startup sync, `export-mirror`, `[[wikilink]]` relations built from rule
  files, the `rules_path` setting and `MCM_RULES_PATH`, and the `watchdog`
  dependency. `add_rule` writes no file and reads none; `file_path` is kept
  only as a label that `read_rule` accepts. `read_rule` serves the stored body
  and never the disk. `sync_rules` stays as a tool name and refuses.

### Migration
- The first start re-copies entries whose legacy row holds an empty string in
  an optional column (#240), and SQLite rewrites entries timestamps to one
  text shape. Both are automatic.
- Postgres rebuilds the `entries.tsv` generated column and its index once at
  startup (#239). SQLite needs nothing.
- A config with `source_of_truth: files` (or `MCM_SOURCE_OF_TRUTH=files`) now
  refuses to start. Remove the setting or set it to `database`. `rules_path`
  in a config is ignored with a log line.
- Rules that exist only as `.md` files must be loaded before upgrading, with
  `import_rules` or `scripts/import_rules.py`. `add_rule(file_path=...)` with
  no `content` is refused instead of reading the file.
### Fixed
- **Smaller defects from the October review** (#246).
  - `mcm-engine migrate` now carries every column. It used to copy content
    only, so the destination lost `pinned`, `status`, `archived`, the counters
    and the timestamps: a superseded entry arrived active, an archived rule
    arrived live. Each copied row is read back and compared with its source
    row, and a difference stops the migration.
  - A SQLite counter bump writes the legacy table and `entries` in one
    transaction.
  - Postgres writes its `_mcm_versions` row after the `entries` copy has
    passed its check, not before.
  - The image job waits for the Postgres matrix, so a tag cannot publish an
    image that the matrix has not passed.
  - Tests now check `entries` after `recall_entry`, `kb_recall` and
    `POST /v1/claims`, the OR-fallback snippet, and every spelling of a
    branch on kind.
- **Postgres search snippets no longer wrap matched terms in commas** (#197,
  PR #198). This fix merged four hours after the 4.0.0 tag, so the `:4.0.0`
  image does not have it; 4.0.1 is the first release that does.
- **The replay harnesses count what they claim to count** (#244).
  `replay-queries`: a query that returns nothing on both sides, or a point
  read missing on both, is counted and printed but left out of the agreement
  numbers; only calls to a server matching `--server` (default `mcm`) are
  read; a call copied into two transcript files is read once; the byte
  comparison sets the tool's whole answer on both sides, nudge removed, so a
  build replaying its own output scores 1.0; bytes per kind come from the
  renderer, not from parsing the text. Point reads are compared as the server
  serves them, and `entries_projection_equal` reports the entries copy apart.
  `replay-eval`: each transcript is its own session; the fixed interval
  counts the calls the live hook counts; a topic the session or the policy
  already looked up is not a miss; the report prints the share of events the
  label cannot judge and each policy's fires on them.
- **A tool that only reads is never refused** (#245). The nudge escalation
  and the mandatory stop refused `search`, so an agent told not to write was
  locked out, and subagents sharing the parent's session locked the parent
  out too. `search`, `read_rule`, `get_resume_context`, `export_rules` and
  the read-only query tools now always answer. `search` still counts, so the
  block lands on the next write, and an escalated nudge is repeated on every
  read until it is cleared.
- **A project filter no longer hides in-project entries** (#243). Search
  fetched three times the page size and applied the project, archive and rank
  filters afterwards, so better-ranked entries of other projects could push
  the caller's own entry out. With the NEGATIVE and ERROR summary cap the
  fetch was as small as six. A short page now widens the fetch until it fills
  or the index runs out (ceiling 5,000 candidates per scope).
- **The prompt hook no longer injects or remembers a miss** (#242). The server
  answers a miss with the text `No results for '...'`; the UserPromptSubmit
  hook injected that and marked the topic as shown, so an entry added later
  stayed hidden for 24 hours. A miss now injects nothing and marks nothing,
  and coverage is recorded only when material is shown. The PostToolUseFailure
  hook and the coverage gate also stop injecting the miss text. A compaction
  clears the shown marks, so the material is injected again afterwards.
  `MCM_INJECT_MAX_BYTES` bounds the whole injected text, keyword included
  (cap 2048 could emit 3047 bytes). A repeat prompt no longer runs a search.
  Both hooks write only their own agent's entry in the state file.
- **The entries verify reads the raw legacy row** (#240). It compared the
  projection with a stored copy of itself, so a projection that dropped a
  column passed. The backfill and `corpus-verify-entries` now compare every
  raw legacy column with what comes back from `entries`. An empty string in an
  optional column is kept (it came back as none). The remaining coercions are
  listed in `entries.LEGACY_DEFAULTS`: an absent kind, status, severity, scope
  or counter reads as its default, a timestamp is compared as an instant, and
  a timestamp or `refs_json` that does not parse reads as none;
  `corpus-verify-entries` lists those under `unreadable`. `divergence` also
  reports a stale `facets_text` and a legacy column with no home in `entries`
  (#251). A legacy row with id 0 backfills. SQLite entries hold one timestamp
  text shape. On Postgres the backfill locks the legacy tables against writers
  until it commits.
- **Unified search ranks like legacy search on Postgres** (#239). The unified
  index weighted every kind the same, so rules ranked differently
  (keywords B to D, description D to B) and `report_error`'s score gate
  passed different rows. It now reproduces the legacy per-kind weights. On
  the reference corpus the gate disagreed on 21 shared rule hits before and
  on none after. A rule's hierarchy kind (`fact`, `directive`) is no longer
  searchable text, which matched every rule. Stored `facets_text` is
  re-derived at startup when the derivation changes. The substring fallback
  returns newest first instead of in no order.
- **`corpus-snapshot` copies the whole corpus or fails** (#241). It stopped
  early when its page size was above the server's cap, let a rule body that
  looked like a page footer or an entry header end or derail the walk, and
  read an error reply as the end of the corpus. It now walks until the server
  says the type is finished, checks every entry against the hash the server
  prints for it, re-reads a doubtful page one entry at a time, and raises
  `SnapshotError` otherwise. Status is carried for findings and rules: an
  insert with an explicit id now keeps the row's status on both adapters.
- **Text that mentions a tag is no longer cut off when stored** (#235). The
  guard against leaked tool-call markup treated any `</summary>`, `</context>`,
  `</invoke>` or `<parameter ...>` as a leak and dropped everything after it,
  in `report_error`, `add_negative`, `add_knowledge` and `add_rule`. A leak is
  now recognised only as a tail: the value, then nothing but serialized blocks
  to the end of the field. The tools say when they removed one, and
  `sanitize_corpus` prints and logs the values it replaces.
- **A failed entries backfill now stops the server** (#236). The server caught
  `EntriesBackfillError` at startup and served anyway, with an empty `entries`
  table behind the unified read path. 4.0.0 said it refused; now it does.
- **`replay-queries` and `corpus-census` no longer change the store they read**
  (#237). Both ran the calling build's schema migration and the entries repair
  first. `replay-queries --prepare` keeps the old behaviour for a copy.
- **No command prints a store password** (#238). `corpus-verify-entries` and
  `replay-queries` print and save the DSN with the password replaced by `***`.

### Added
- **PreToolUse deny table** (#208): `mcm-engine hook` denies seven known-bad Bash
  commands (pgrep wait loops, `git add -A`/`.`/`--all`, piped tests chained into
  `git commit`, `launchctl` disable/unload of localharness units, `-n auto`,
  discarding uncommitted changes the agent did not make, `gh pr merge` without
  `--auto`), each with its reason and replacement, logged as a `deny` event.
- **Verified and unverified claims survive a handoff and a compaction** (#206).
  `session_handoff` and `save_snapshot` take optional `verified`
  (`[{claim, evidence, at}]`) and `unverified` (`[{claim, check}]`), stored as
  JSON in a new `claims` column on `sessions` and `snapshots` (schema v20). A
  verified claim with no evidence is stored as unverified. `get_resume_context`
  and `session_start` print the UNVERIFIED block first, each with its check,
  then verified claims with evidence and age. The compact directive says to
  treat every number, state and finish time in the summary as unverified, and
  the checkpoint nudge asks for both lists.

## [4.0.0] — 2026-10-21

The unified entries model, expand step (umbrella #176, children #177–#183).
**Nothing a client calls changes**: every tool name, signature and id keeps
working, and the default read path is the one 3.16 used.

### Added
- **`entries`: one table for every stored thing, keyed by `(kind, id)`**
  (#179). The four legacy tables (knowledge, negative_knowledge, errors, rules)
  are projected losslessly into it at first boot by a self-verifying backfill
  (per-kind counts and per-row content hashes inside one transaction; a
  mismatch refuses to serve and leaves the legacy tables untouched). SQLite
  schema v17 → v19; Postgres gains `entries`, `entry_ids` and a tsvector index
  through the usual guarded DDL.
- **Dual-write** (#180): every legacy mutation (inserts, updates, supersede /
  unsupersede, archive / restore, outcomes, pins, counter bumps, the raw-SQL
  recall paths and `/v1/claims`) is mirrored into `entries` inside the same
  transaction; a failed mirror rolls the legacy write back. `ensure_schema`
  reconciles `entries` against the legacy tables at every boot, so a store
  changed while the server was down is repaired on restart.
- **`MCM_ENTRY_MODEL=legacy|unified`** (#181): the read path. `unified` reads
  `entries` through one scorer and renderer, with `policies.py` the only
  module that branches on kind (visibility, rank terms, hit text, relation
  label, promote body). `entries.facets_text` carries the facet fields the
  legacy per-table indexes covered, so the unified index finds what the
  legacy ones find. Helm `mcm.entryModel`, compose `MCM_ENTRY_MODEL`.
- **`mcm-engine corpus-snapshot` / `corpus-census`** (#177): snapshot a live
  corpus through MCP into a local SQLite and census what the tables hold.
- **`mcm-engine replay-queries`** (#182): replay the search / report_error /
  get_entry / read_rule calls from Claude Code transcripts against one store
  under both read paths and report id-set, rank and row agreement.
- **`mcm-engine corpus-verify-entries --store <dsn>`** (#183): the cutover
  check: per-kind legacy vs `entries` counts and every row that differs.
- `tests/test_entity_branch_inventory.py` pins every `EntityType` dispatch
  site (#178): 40 at the start of the program, 34 now, policy module exempt.

### Changed
- `sanitize_corpus` (#170) extends the serialized-blob cleaner to NEGATIVE and
  ERROR rows; `add_negative` / `report_error` clean at write time.
- `search` summary output is capped (#171): inline NEGATIVE/ERROR fields
  truncate with a `get_entry` pointer; at most 3 NEGATIVE/ERROR hits per scope
  in the multi-scope summary path.
- The UserPromptSubmit hook injection is byte-capped and deduplicated per
  session (#172).
- CI runs the whole suite under both `MCM_ENTRY_MODEL` values on separate
  runners.

### Migration
- **Expand only.** 4.0.0 adds `entries` beside the legacy tables and never
  writes a legacy table differently than 3.16 did. The legacy tables stay
  authoritative; `entries` follows them.
- **Default read path is `legacy`.** Set `MCM_ENTRY_MODEL=unified` to switch;
  unset or set it back to switch back. No data moves either way.
- **Rollback** is the flag flip, or redeploying the 3.16.x image: the extra
  tables are ignored by 3.16 and dropped by nothing.
- **First boot on an existing store runs the backfill** (2,188 rows in well
  under a second on the reference corpus) and refuses to start on a verify
  mismatch, with the legacy tables intact. Take a `pg_dump` first anyway.
- **Verify on Postgres by counts and content, not by `_mcm_versions`**:
  `mcm-engine corpus-verify-entries --store "$DSN"` (or
  `select kind, count(*) from entries group by kind` against the four legacy
  counts). The full cutover runbook is in the README under "Upgrade: 4.0".
- Measured agreement between the two read paths on the reference corpus.
  The figures first printed here (search mean Jaccard 0.955 on SQLite and
  0.911 on Postgres) counted empty-on-both queries as agreement and counted
  repeated transcript content twice (#244). Re-measured 2026-12-08 at main
  with those left out (2,298 searches, 286 report_errors, 848 duplicate
  calls dropped): search mean Jaccard 0.949 on SQLite (16.0% empty on both,
  not scored) and 0.978 on Postgres natural mode (7.8%); report_error 0.735
  on SQLite and 0.976 on Postgres. Point reads do not read `entries` at all,
  so they cannot differ; the entries copy matched the legacy row on every
  row found (36 of 71; the rest are newer than the corpus copy).
  4.1 flips the default to `unified`; 5.0 drops the legacy tables.

## [3.16.0] — 2026-10-16

### Added
- **Retrieval scheduling: a layered, coverage-aware policy is added beside
  the fixed call-count trigger, which is kept as a net (issue #137, children
  #156–#160).** The fixed "search every
  N built-in calls" trigger manufactured searches the task didn't need while
  giving no coverage for the case that matters — an agent about to act on a
  topic it has never retrieved. Five layers:
  - **#156** a server-owned, per-FastMCP-session, per-topic coverage ledger on
    `SessionTracker` (`record_coverage`/`reconcile_coverage`/`is_covered`), with
    a `resident` flag distinct from `searched_at` that flips non-resident at the
    compaction boundary (`session_start`, `save_snapshot(compaction=True)`), so
    coverage of a topic whose bodies were summarized out does not mask the
    anti-amnesia case.
  - **#157** a `UserPromptSubmit` hook (`mcm-engine user-prompt-submit`): a
    deterministic classifier flags history-referencing prompts and injects an
    auto-retrieved result as `additionalContext` before the model reasons;
    non-historical prompts are a fast no-op.
  - **#158** a `PostToolUseFailure` hook (`mcm-engine post-tool-use-failure`):
    matches a failure's noise-normalized signature against known errors/fixes
    and injects the match, with a per-session dedup key so a retry loop fires
    one search, not one per attempt.
  - **#159** a risk-based coverage gate on `PreToolUse`: before a consequential
    op (file mutation, or a deploy/destructive command) whose topic has no
    resident coverage, the hook looks first and injects, then allows. The
    fixed-8 interval is retained as an instrumented net (`MCM_COVERAGE_GATE=0`
    disables the gate).
  - **#160** a `mcm-engine replay-eval` harness that scores candidate
    retrieval-trigger policies by asymmetric false-negative/false-positive cost
    over Claude Code transcript traces, plus a live-paired-eval plan (absorbs
    the #149 evidence-based retune).
  All layers are fail-open and use no LLM. The hooks coordinate coverage in the
  shared enforcement state file (they cannot address the in-process ledger);
  new hook events are wired manually (README). No schema migration.

## [3.15.0] — 2026-10-16

### Added
- **`sanitize_knowledge` maintenance tool + store-time guard (issue #142).** A
  batch of imported findings was stored with the entire XML-serialized entry
  pushed into the `summary` column (stray `</summary>`, `<detail>`, `<tags>`,
  `</invoke>` fragments), shipping the whole body in the "summary" and
  defeating the #119 progressive-disclosure saving. New `sanitize.py` helpers
  (`is_polluted`, `clean_summary_detail`, `strip_tool_call_fragments`) re-split
  a polluted summary into a clean summary + salvaged detail. `add_knowledge`
  and `add_rule` now run that guard at store time so a malformed store can't
  recur, and a new read-only-by-default `sanitize_knowledge(dry_run, limit)`
  corpus tool cleans the already-polluted rows in place via `update_knowledge`
  (DB authoritative, no file writes). Defaults are inert for clean content.

### Fixed
- **`mcm-admin` container always reported unhealthy (issue #153).** Two
  independent reasons the admin healthcheck could never pass: the image's baked
  `HEALTHCHECK` probes `${MCM_PORT}` (8080) but the admin UI listens on 8090,
  and the admin app had no `/healthz` route. The admin app now serves
  `/healthz` and `/readyz` (`{"status": "ok"}`, DB-free), and the example
  compose gives the admin service a healthcheck override targeting 8090. The
  admin UI was always functional; this only corrects the misleading `docker ps`
  status. Redeploys that run the admin container should mirror the compose
  healthcheck override (no DB change).

## [3.14.0] — 2026-10-15

### Added
- **Auto-save/restore session state across compaction (issue #145).** A new
  `pre_compact.py` hook and `mcm-engine pre-compact` subcommand snapshot session
  state (via the remote MCP `save_snapshot`, or the local store as fallback)
  before Claude Code compacts the transcript, preserving any `/compact`
  instructions. `session_start.py` is now source-aware: on a
  `source="compact"` start it emits a recovery directive so the restored
  context is pulled back in. Fail-open throughout — a snapshot or transport
  failure never blocks compaction.
- **Guessed behavior-shaping constants are env-overridable (issue #149).** New
  `tunables.py` (`env_float`/`env_int`) lets the hand-chosen, unvalidated
  constants in `scoring.py`, `dedup.py`, `tools/search.py`, and
  `ingest/rulesift.py` be overridden per deployment via `MCM_<AREA>_<CONSTANT>`
  env vars (e.g. `MCM_SCORE_W_RELEVANCE`, `MCM_SEARCH_STALE_DAYS`) for
  evidence-based sweeps. Defaults are byte-identical to before, so behavior is
  unchanged unless an override is set. Structural MinHash params
  (`NUM_PERM`/`LSH_BANDS`/`SHINGLE_N`) and the destructive-op archive-storm
  guard are deliberately NOT wired — they are contracts/safety limits, not
  knobs.

### Fixed
- **PreToolUse hook nudge fired every call past the threshold (issue #144).**
  The consultation-gap reminder re-emitted on each built-in tool call once the
  gap was open, burning tokens on repeats. It now fires once per threshold
  crossing (`warn_emitted`/`gap_emitted` flags, re-reminding only every
  `WARN_THRESHOLD` calls) and clears on an MCP-read compliance reset. Counters
  are now per-agent (`session_id:agent_id` when a subagent id is present, else
  the bare session id), so a subagent's edits no longer inflate the parent's
  count.
- **Hook nudges were invisible and the consultation gap never escalated
  (issue #146).** Reconciled the never-merged `hooks/enforcement-thresholds`
  work: the nudge now writes to the readable `hookSpecificOutput` stdout
  channel (FINDING #98 — stderr+exit 0 was treated as silent approval, so no
  nudge reached the agent), warns at 8 built-in calls without an MCP read,
  and at 20 file edits returns `permissionDecision: "ask"` (human as escape
  hatch) rather than hard-blocking a restricted-toolset subagent.

## [3.13.0] — 2026-10-14

### Added
- **`search` summary hits carry a match snippet (issue #135).** Progressive
  disclosure (#119) assumes the one-line summary reveals why a hit matched,
  which holds under lexical search but weakens under a semantic backend where a
  hit can match on meaning the summary never shows. `SearchHit` now carries an
  optional `snippet` populated from the backend's own highlight (SQLite FTS5
  `snippet()`, Postgres `ts_headline()`, OpenSearch `highlight`), and summary
  mode renders a capped `Match: …` line under each hit. Length is bounded by
  `MCM_SNIPPET_MAX` (default 160, 0 disables) so it never re-introduces the
  #119 body-token cost; `detail="full"` is unchanged, and a backend that
  supplies no snippet renders exactly as before. Validated across all three
  search adapters via a shared conformance test.

### Fixed
- **`search` summary mode hid NEGATIVE/ERROR remedies (issue #136).** Since
  #119, a summary-mode hit for a negative showed only
  `[NEGATIVE #id] category: what_failed` and an error only
  `[ERROR #id] pattern`, deferring `Why`/`Fix` (and root cause/fix) to
  `get_entry`. For these kinds the body *is* the payload and the failure is
  asymmetric: hiding it lets an agent re-attempt the rejected approach or miss
  the known fix, the exact thing the store exists to prevent (#122 had only
  restored full bodies on the `report_error` auto-search path, not on a direct
  `search`). `search` now keeps those short structured fields inline for
  NEGATIVE and ERROR in summary mode; KNOWLEDGE bodies stay deferred (they were
  the #119 token sink). Rendering is adapter-independent.

## [3.12.0] — 2026-10-13

### Added
- **MCP-native rule export: `export-mirror --remote` (issue #78).** The export
  twin of `ingest --remote`. A new read-only `export_rules(offset, limit)` MCP
  tool pages the active rule corpus with full bodies as JSON (limit clamped to
  `MCM_EXPORT_PAGE_MAX`, default 200; `has_more` for paging), and
  `mcm-engine export-mirror --remote --out DIR` pages it over MCP and renders
  the same `rules/<category>/<slug>.md` tree client-side, so dumping a hosted,
  auth-required KB to a diffable `.md` tree needs no pod exec and never touches
  the remote Postgres directly. Reuses the remote-ingest auth/resilience
  transport; `--no-commit` skips git for a client with no git identity;
  `--remote` and `--from` are mutually exclusive. The renderer
  (`mirror.render_rules_to_tree`) and the active-rule predicate
  (`mirror.is_active_rule`) are shared with the direct `export-mirror` so the
  two paths cannot diverge. No schema/SQL change (sourced from `iter_entries`).
- **Positive voice exemplar + mechanical tic counter (issue #63).** A new
  `mcm_engine.style` module: `count_style_tics(text)` counts the
  mechanically-detectable house-style tics (emoji, em-dash) as a number rather
  than an eyeballed impression, and `VOICE_EXEMPLAR` states the house voice as a
  positive target with before/after pairs instead of a denylist (an
  all-prohibition rule pulls prose toward flat/clinical; an exemplar gives the
  model something to pattern-match). The SessionStart hook now surfaces the
  exemplar to fight instruction decay. Deferred follow-ups (noted to avoid
  destabilizing the escalation-prone nudge machinery in a patch, and an extra
  migration): mid-session periodic re-surfacing of the exemplar via the nudge
  system, and persisting per-session tic counts into `session_metrics`.

### Fixed
- **`/healthz` liveness killed busy pods under sift load (issue #89).** FastMCP
  runs tool handlers inline on a serialized event loop, so a sustained
  synchronous `sift_candidates` / ingest run makes even the trivial `/healthz`
  miss its probe window — the pod is busy, not dead — and Kubernetes killed it
  (exit 137) in a restart loop that failed in-flight sift batches. The Helm
  chart's liveness probe is now tolerant (default `failureThreshold: 6`,
  `timeoutSeconds: 5` → ~60s unresponsive before restart) and tunable via
  `values.yaml`; readiness stays stricter (it only sheds the pod from the
  Service). Threading the tool was rejected: it would run against the shared DB
  connection and re-introduce the `_tx_depth` corruption class. Not reproducible
  locally — verified by chart render/lint; confirm on the pod.
- **Shared deployments resumed the wrong session (issue #116).**
  `get_last_session` was unscoped — it returned the global-latest handoff — so a
  store shared by multiple callers (one server, many clients) or one user across
  projects would hand back a different context's handoff. `sessions` now carries
  `principal` (the transport identity, stamped automatically at
  `session_handoff`) and an optional `workspace` label (new `session_handoff`
  arg); `get_last_session` filters by them with a NULL-scope (pre-migration /
  unscoped) fallback, and `session_start` / `get_resume_context` pass the
  in-flight principal. Additive schema v16→v17 (both adapters, guarded);
  pre-existing rows are a clearly-labeled global fallback. Local /
  unauthenticated use (no principal) keeps the original global-latest behavior.
- **Stale rules index was invisible in stdio mode (issue #109).** When the
  startup file→DB sync failed (e.g. another process holding a write lock), the
  server came up, reported ready, and served a stale index — searches returned
  confident "no results" for rules present on disk, with nothing in the session
  to signal it. The failure is now recorded on the shared `Context`
  (`stale_index_warning`) and prefixed as `[STALE INDEX] …` onto `search` and
  `session_start` responses, so the gap shows at the point of use (and a "no
  results" is flagged as possibly staleness, not absence). Fail-open; startup is
  never blocked.
- **Text files opened without explicit `encoding=` (issue #123).** The YAML
  config writer (`cli.py`), config reader (`config.py`), and debug-log append
  (`db.py`) used the platform-default encoding (cp1252 on Windows,
  locale-dependent on POSIX), so non-ASCII content round-tripped wrong or raised
  off the author's machine. All three now pass `encoding="utf-8"`. A Tier-1
  scanner test (`tests/test_encoding_scanner.py`) AST-scans `src/` for any text
  open/`read_text`/`write_text` missing `encoding=` and holds it at zero.

### Changed
- **`search` progressive disclosure (issue #119).** The `search` tool now
  returns a compact one-line summary per hit by default — id, kind,
  title/topic, the one-line summary, and tags/category — and omits the long
  body (knowledge `Detail` + refs, negative `Why`/`Fix`, error root cause/fix).
  Bodies come from `get_entry("<type>", <id>)` on demand; pass `detail="full"`
  for the pre-#119 inline behavior. Motivation: hit bodies were the dominant
  source of per-session tool-output tokens (measured ~4M tokens/week of
  `search` output, 79% from results over 2k), re-read from the prompt cache
  every later turn. `report_error`'s auto-search keeps full bodies: it fires
  once per error, is quality-gated to strong matches, and exists to hand back
  the fix inline — the token win targets the high-volume `search` tool, not
  that low-volume triage path. Ranking, FTS matching, and `include_archived`
  are unchanged; in summary mode a once-per-response footer names how to fetch
  a body.

## [3.11.1] — 2026-09-03

### Security
- **CVE-2026-48710 (starlette).** Bumped Starlette past the vulnerable range
  (`0.52.1` → `1.6.0`). Starlette is a transitive dependency (via `mcp` and
  `sse-starlette`), so this is a direct `starlette>=1.0.1` floor in
  `pyproject.toml`; the `mcp>=1.0.0,<2` pin is unchanged (`mcp` requires only
  `starlette>=0.27`). No `fastapi` dependency exists in this project. Verified:
  full suite (SQLite + Postgres) green and a live streamable-http transport
  smoke test passes on Starlette 1.6.0.

## [3.11.0] — 2026-08-17

### Added
- **First-class decisions.** A new `record_decision` MCP tool records a decision
  as a queryable, traceable knowledge row (`kind='decision'`) capturing
  scenario → reasoning → outcome (+ confidence). Its `based_on` refs
  (`["knowledge#41","error#7",…]`) become `depends_on` edges to the evidence the
  decision rests on; `supersedes_decision` soft-expires a prior decision via the
  existing supersede path. No new entity or table — decisions ride the knowledge
  table plus the relations graph. Discover them with `search(scope="knowledge")`.
- **`depends_on` relation verb.** Added to the sealed `RelationType` vocabulary —
  the directed causal-provenance edge a decision lays down and `trace_chain`
  walks. The `relations.relation` column is free-text, so no schema change.
- **`trace_chain`** (read-only). Walks the relations graph from an entry up to
  `max_depth` hops and renders the reachable chain as an indented tree — a
  decision's full `depends_on` ancestry or a `supersedes` lineage. Generalizes
  the 1-hop `get_related`/spreading-activation into a bounded, single-verb,
  directional (outgoing/incoming/both) traversal with a cycle guard and a
  surfaced node cap. Uses only existing storage primitives (no new SQL site).
- **`knowledge.valid_until`** (core schema **v16**, both adapters) — forward-dated
  validity mirroring `rules.valid_until`. When set and in the past, search tags
  the row `[EXPIRED]` and sinks its rank while still returning it — "expired by
  validity", distinct from the `[STALE]` recency tag. Settable via
  `add_knowledge`, `record_decision`, and (for rules) `set_rule_metadata`.

### Changed
- **Search now honors `valid_until` for both knowledge and rules** — the first
  read of `rules.valid_until`, which was previously inert past hydration.
  Superseded rows are still dropped before the expiry check (no double-tag).
- `set_rule_metadata` accepts an optional `valid_until` (a non-vocab field),
  giving active rules a forward-date write path.

## [3.10.0] — 2026-08-16

### Added
- **Per-turn fixation breaker** in the PreToolUse hook. After N consecutive edits
  to the same file with no look-first compliance read in between, the hook emits
  an advisory reframe on stderr ("is this load-bearing, or route around it?").
  Fail-open — never blocks. `MCM_FIXATION_THRESHOLD` (default 8, 0 disables). A
  compliance read or switching files resets the run; Bash between edits does not.
- **Per-session efficiency telemetry (diagnostic only)**. A new `session_metrics`
  table (core schema **v15**, both adapters) keyed on the Claude Code session id.
  The PreToolUse hook accumulates LOC added/removed, churn (re-edits), and a
  comment-vs-code split from each mutator's input; a new **SessionEnd hook**
  (`mcm-engine session-end`) parses the transcript for real token totals
  (in-process, no dependency) and records one row via the new
  `record_session_metrics` MCP tool — remote over HTTP when a server is
  configured, else the local embedded store. Fail-open throughout.
- **`session_metrics_report`** (read-only) and a **`session_start` efficiency
  block**: recent sessions with token spend, LOC/churn, comment ratio, and
  fixations, plus a latest-vs-median context line. Explicitly framed as
  DIAGNOSTIC, not a score to beat — it prompts a human/agent lesson via
  `add_knowledge` / `add_negative`; the engine never auto-optimizes against it
  (Goodhart). `MetricsConfig` (`metrics.enabled`, `metrics.report_limit`;
  `MCM_METRICS_ENABLED`).

### Notes
- Real token counts (from the transcript) are kept distinct from the existing
  `token_ledger`, which is a `chars/4` KB-value heuristic, not measured spend.
- Verified end-to-end against Postgres over HTTP (hook → server → storage) and
  the local embedded path.

## [3.9.0] — 2026-08-11

### Added
- **`get_entry(entity_type, id)` — point read** (issue #112). Read-only fetch of
  one entry, same rendered shape as a single `scroll_entries` block, or
  `NOT_FOUND`. Reaches superseded/recalled rows (unlike `search`), so it is the
  cheap confirm-before-mutate guard ahead of `supersede_rule`,
  `supersede_knowledge`, `link_knowledge`, or `recall_entry`.
- **`recall_events(after_id, limit, since)` — recall audit trail** (issue #110).
  Read-only, postgres-only paged read of `recall_log`, so a client can consume
  recall history without a direct SELECT. Same cursor-footer shape as
  `scroll_entries`; no content field (recalled content is gone by design).
- **`find_duplicate_entries` / `find_conflicting_entries`** (issue #113). The
  rule-only MinHash/LSH dedup + conflict detection, extended to knowledge,
  negative, and error entries. Read-only; skips hidden (archived/superseded/
  recalled) rows. (Declined the speculative knowledge-metadata part of the
  issue.)
- **`unlink_knowledge` — reversible linking** (issue #111). Retract one
  `link_knowledge` relation through a tool instead of raw SQL. Idempotent.
- **`supersede_knowledge` / `unsupersede_knowledge` — knowledge soft-expire**
  (issue #111). The knowledge-id-space analog of `supersede_rule`: retire a
  finding first-class and auditable rather than only hard-delete it (recall) or
  correct it prose-only. Superseded findings drop out of default `search`
  (surfaced via `include_archived`) but stay inspectable via `get_entry`; a
  `supersedes` audit relation is recorded and removed on revival.

### Schema
- Core schema **v13 → v14**: `knowledge.status` ('active'|'superseded') and
  `knowledge.superseded_by`, on both the embedded and Postgres adapters (guarded
  ALTERs; fresh installs get them from the base schema). Not FTS/tsv indexed.

## [3.8.0] — 2026-08-06

### Added
- **Postgres search `query_mode` — forgiving natural-language search** (issue
  #107). With `backends.search: postgres`, set `search_options.query_mode:
  natural` (or `MCM_SEARCH_QUERY_MODE=natural`) to make `search` tolerant of
  sentence-style queries. `strict` (the default, unchanged) AND-matches every
  lexeme via `plainto_tsquery`, so one non-matching term returns nothing.
  `natural` is tiered: it runs the strict AND-match first and, **only when that
  returns zero rows**, retries OR-ranked (`to_tsquery('a | b | c')` ordered by
  `ts_rank_cd`) so the phrase returns its best rows instead of nothing. Precise
  queries are never loosened — enabling it can only add results. An unknown
  value falls back to `strict`. Postgres-only; SQLite always uses strict FTS5.
  `pg_trgm` fuzzy/typo tolerance is a possible follow-up, not included here.

## [3.7.0] — 2026-07-30

### Added
- **`scroll_entries` MCP tool** (issue #104). Read-only, keyset-paged enumerate
  over one entity type's full table in id order — the corpus-audit counterpart
  to keyword `search`, which only returns matches. `after_id` is the cursor
  (pass the last id from the prior page); `limit` is capped by
  `MCM_SCROLL_PAGE_MAX` (default 100). Each entry carries id, headline,
  timestamp, a content hash, any `source_classification`, and the scored text.
  Backed by a new `page_entries(entity_type, after_id, limit)` storage method on
  both adapters. Registered read-only so a bulk reader resets the store-reminder
  counter instead of tripping the write-loop blocks.
- **`recall_entry` MCP tool** (issue #103). Generalizes `kb_recall` to remove a
  flagged entry by `(entity_type, id)` with a `recall_log` audit row
  (Postgres-only). `entity_type` is always explicit, never inferred from the id
  (knowledge and rule id spaces overlap; a mistyped id has destroyed live rules).
  knowledge/negative/error are hard-deleted; a **rule** is moved to a terminal
  `status='recalled'` instead — a hard delete would be resurrected from its file
  by the next sync. A recalled rule is invisible to search and to `session_start`
  and is never revived by the watcher cascade, but stays inspectable for audit.
  `recall_log` gains an `entity_type` column (default `'knowledge'`).
- **`source_classification` on all entity types** (issue #105). Optional,
  nullable free-form data-classification label the source assigned
  (public/internal/confidential/…). The engine carries and returns it; it never
  interprets it. Settable at ingest via `add_knowledge` / `add_negative` /
  `report_error` / `add_rule`, and returned on the `scroll_entries` reader.
  SQLite schema `CORE_VERSION` 12 → 13; existing Postgres deployments get the
  column via guarded `ALTER` blocks.

## [3.6.1] — 2026-07-28

### Added
- **`unsupersede_rule` MCP tool** (issue #100). Revives a superseded rule
  (status back to active, `superseded_by` / `valid_until` cleared, audited
  `unsuperseded` event) — the recovery path for an accidental or cyclic
  supersede. `restore_rule` only un-archives; this is its supersede counterpart,
  so an accidental supersede no longer needs direct Postgres SQL to undo.

### Fixed
- **`kb_recall` works again on the Postgres backend** (issue #98; regression from
  the #83 connection-pool change, shipped in 3.6.0). The tool reached
  `storage._conn` at the tool layer, which under the pool raises "no active
  Postgres connection on this call-chain" outside a borrowed method or a
  `transaction()` block — so the only hard-delete path was non-functional on the
  production backend. It now borrows one connection via `storage.transaction()`
  and detects the backend by `storage.identity.kind` rather than `_conn`
  truthiness. Regression test is postgres-gated.
- **`supersede_rule` refuses self- and cyclic supersedes** (issue #99). It
  accepted `old_id == new_id` and superseding *by* an already-superseded rule,
  either of which marked both rules `superseded` with no live successor and hid
  them from search — recoverable only via direct SQL (hit twice in real
  incidents, e.g. rules #87 ↔ #88). Both are now rejected with a clear message
  pointing at `unsupersede_rule`.
- **Container image builds again** — capped `mcp<2`. `mcp` 2.0.0 moved `FastMCP`
  out of `mcp.server.fastmcp`; the Docker build `pip install`s from `pyproject`
  (not the lockfile), so the unbounded `mcp>=1.0.0` pin made every fresh image
  resolve 2.0.0 and crash at import. Pinned to the 1.x line where the vendored
  `FastMCP` lives.

## [3.6.0] — 2026-07-25

### Added
- **Structured references on knowledge entries** (c5 Phase 5). `add_knowledge`
  gains an optional `references` list of `{type, target, note}` pointers (types:
  file, symbol, test, url) so an entry can point at the source of truth instead
  of restating it. Stored in a nullable `knowledge.refs_json` column and surfaced
  in `search`. Additive `v11 -> v12` SQLite migration; parallel guarded Postgres
  `ALTER`. On update, omitting the field preserves existing references and `[]`
  clears them.
- **Rules audit script** (`scripts/audit_rules.py`, c5 Phase 1). Reads the live
  corpus over MCP `list_rules` and classifies each rule against the `kind` axis
  plus reinforcement and title heuristics into KEEP / DELETE / DEMOTE /
  RECLASSIFY / REVIEW, writing `audit/rules_audit.md`. Report-only.
- **Scaling architecture doc** (`docs/scaling.md`). Records the horizontal-scale
  model for EKS (many pods, durable state in Postgres) and the reasoning behind
  the #83 concurrency work: FastMCP runs sync tools inline on the event loop
  (per-pod serialization), so per-session state (`ScopedTracker` **and** the
  streamable-HTTP transport) is per-pod and needs **session affinity** to hold
  across replicas; the Postgres connection pool + heavy-tool offloading are the
  throughput successors to today's serialization lock. The Helm chart's
  "safe to raise replicaCount" note is corrected accordingly. Also verifies the
  audit's provenance-attribution concern (M2) is a non-bug on Starlette 0.52.1
  (the transport principal propagates to tool handlers) and pins it with a
  regression test so a future Starlette bump can't silently misattribute writes.

### Changed
- **Context-engineering pass, model-agnostic** (c5 modernization). The rules
  corpus, nudges, tool descriptions, and resume payload predated current
  context-engineering practice. mcm cannot know the client model (MCP exposes
  only `clientInfo`; the fleet is opencode + a LiteLLM gateway fronting many
  models), so nothing detects or branches on the model. All behavioral changes
  are reversible via plain config flags rather than a model gate.
- **Repeat nudges are suppressed by default** (`suppress_repeat_nudges`, default
  true; c5 Phase 2). Each nudge type is shown once per trigger cycle and
  suppressed on repeats until a resolving tool clears it and it re-triggers.
  First-surface retrieval and the ignore/escalate backstop are unchanged. New
  per-session instrumentation (`nudge_fires` / `nudge_suppressed`). Set false to
  restore the old always-repeat behavior.
- **Closed-set tool params are now schema enums** (c5 Phase 3). Params with a
  finite vocabulary moved from bare `str` to `typing.Literal` so the values reach
  the MCP tool schema (`EntityTypeLiteral`, `ScopeLiteral` / `KindLiteral`,
  `SearchScope`, joining the existing `RelationType`). Long tool docstrings were
  trimmed to caller contracts (dropped issue numbers, internal plan narrative,
  and walkthrough examples). Correct callers are unaffected.
- **Opt-in resume-context budget** (c5 Phase 4): `resume_invariants_cap`,
  `resume_field_chars`, `resume_max_pinned`. Defaults preserve current output;
  the session-start / resume payload was already a summary, so these are levers
  for operators who want a tighter resident payload.
- **Repositioned** (c5 Phase 6). README and the Helm chart now lead with shared,
  correctness-weighted, contradiction-detected team knowledge with provenance
  and review, contrasted with native per-user auto-memory. The model-agnostic
  stance is documented. No unqualified "memory service" claims remain.

### Fixed
- **The Postgres adapters now use a connection pool** (issue #83). Each adapter
  held one shared psycopg connection with a `_tx_depth` + deferred-commit
  protocol and no synchronization — the same latent corruption the SQLite side
  had (a concurrent write's commit folding into another thread's open
  transaction; psycopg "another operation in progress" under two-thread use).
  Replaced with a per-pod `psycopg_pool.ConnectionPool`: each method borrows a
  connection for its duration, `transaction()` binds one across its block, and
  `build_context` shares one pool per DSN across the three adapters. This removes
  the race **by construction** (no shared transaction state) and — unlike a lock
  — lets Postgres run operations in parallel, which is the point at scale. The
  transport's out-of-band token-validation and `/v1/claims` writes (audit H3)
  each borrow their own pooled connection. Validated against a live Postgres:
  the 50-test conformance suite plus `tests/test_postgres_pool.py` (concurrent
  increments lose nothing; a rolled-back transaction can't swallow a concurrent
  write; transaction isolation holds; operations run in parallel). `psycopg_pool`
  is added to the `postgres` extra. See `docs/scaling.md`.
- **The shared SQLite connection is now thread-safe** (issue #83 hardening).
  Post-#79 one `KnowledgeDB` connection is shared by every embedded adapter and
  is also driven by real background threads (the watcher cascade), but its
  `_tx_depth`, deferred-commit protocol, and swappable `self.conn` had no lock —
  so a watcher write's `commit()` could no-op inside a request's open transaction
  (silent lost write, or discarded on that block's rollback), and `_reconnect`
  could swap the connection out mid-statement. A single re-entrant lock now guards
  all connection access and is held across the *whole* `transaction()` block, so
  no other thread can interleave a write/commit/reconnect into an open
  transaction. A threaded regression harness (`tests/test_db_concurrency.py`)
  proves the serialization and fails without the lock. (Postgres adapters carry
  the same latent hazard and are hardened in a follow-up.)
- **Concurrent clients no longer corrupt each other's governance state**
  (issue #83). `SessionTracker` was process-global, so two clients on one server
  shared a single set of nudge/escalation counters — one client's tool calls
  advanced the state that then blocked the other, and a `session_handoff` from
  one wiped the others'. Tracker state is now **per-session**, keyed on the
  FastMCP session object in a `WeakKeyDictionary` (one stable object per client
  connection for both stdio and streamable-HTTP; auto-evicts on disconnect).
  Secondary hardening in the same change: read-only query tools
  (`sift_candidates`, `find_duplicate_rules`, `find_conflicting_rules`,
  `consolidation_report`, `list_rules`, `get_related`) no longer advance the
  write-hygiene gates, so a single `ingest --remote` run's `sift_candidates`
  burst can't self-escalate and block its own follow-up `import_rules` write.
  (`search` still counts — it resolves the look-first `rules_check`.)
- **`search` no longer stalls ~20s on a SQLite lock** (issue #79). The embedded
  storage/counters/search adapters each opened their **own** connection to the
  same SQLite file, so the best-effort post-search hit-count bumps (writes on the
  counters connection) self-contended on the write lock with the sibling
  connections — each wait bounded by `busy_timeout` (5s), stacking into the ~20s
  stall. `build_context` now shares **one** `KnowledgeDB` connection across
  embedded adapters that resolve to the same file (keyed by path; `:memory:`
  excluded), and the daemon hands its plugin connection in as `shared_db` so the
  whole process uses a single writer. Regression coverage asserts the shared-
  connection invariant through the real composition root — the tool-level tests
  had only ever exercised the already-shared legacy `coerce_context` path.

### Added
- **Loose ingest gate for descriptive facts** (`ingest --remote --remote-loose`,
  issue #80). The rule-sift funnel's rule-likeness gate is now mode-selectable:
  the default strict gate still requires a normative marker (`must`/`never`/
  `note`/…), but the loose gate also admits descriptive-but-substantive spans —
  architecture facts, "X does Y" module descriptions — that carry no marker, so a
  polyglot README describing what a project *is* no longer sifts to zero. Loose is
  a strict superset (it never drops what strict keeps); it holds a minimum-
  substance floor and still rejects pure API-doc boilerplate (`Args:`/`Returns:`).
  Threaded through both gate sites — the client (`_collect_remote_spans`) and the
  server `sift_candidates` tool (new `strict` arg) — with precision moving
  downstream to the adjudicator when you opt in. Default behavior is unchanged.
- **Remote codebase ingestion** (`ingest --remote`). Ingest a local codebase into
  a remote (pod) KB over MCP, without giving the client direct DB access. The
  client walks the repo, extracts spans, and applies the rule-like gate locally
  (corpus-free); it ships only the rule-like **spans** — never whole files — to
  the new **`sift_candidates`** MCP tool, which MinHash-bands them against the live
  corpus and returns the net-new survivors (NOVEL + REFINE) for the agent to
  adjudicate. Read-only; nothing is auto-written. Closes the co-location gap where
  the CLI ingester only worked when it sat on the same machine as the storage.
  - **Auth** (#74): the client honors a `headers` block in `.mcp.json` and an
    `MCM_MCP_TOKEN` env var (`Authorization: Bearer …`), so it works against an
    auth-required server, not just `authRequired=false`.
  - **Resilient transport** (#75): spans are chunked (`--remote-batch`, default 5)
    with per-batch timeout (`--remote-batch-timeout`, default 30s), retry-with-
    backoff on transient errors, timeout-driven batch splitting, a resume state
    file (`.mcm-engine/ingest-state.json`), and fail-open skip-and-continue — one
    giant call no longer dies on a ~60s transport ceiling.
  - **Server cap** (#76): `sift_candidates` refuses more than `MCM_SIFT_MAX_SPANS`
    (default 25) per call and documents its O(spans × rules) cost.

## [3.5.0] — 2026-07-05

The "rule hierarchy" release: rules stop being a flat pile — they gain
importance/scope/kind, those axes drive behavior, and a co-located admin UI lets
you tune them. Plus safer ingestion and fail-closed store integrity.

### Added
- **Rule hierarchy.** Every rule gains `importance` (ordinal 0–2), `scope`
  (`universal`/`conditional`), and `kind` (`directive`/`fact`) — schema v11,
  orthogonal to the correctness/lifecycle axis. `set_rule_metadata` is the audited
  write (validates, stamps `updated_by`, emits a `metadata` event); `list_rules`
  returns every column importance-first. Both mirrored as MCP verbs.
- **The hierarchy drives behavior.** The invariant tier (importance 2) is injected
  into every `session_start`; `importance`/`scope` are weighted into search ranking
  (below relevance, so a strong match still wins); and `find_conflicting_rules` uses
  importance as the tiebreak, naming the higher tier the keeper.
- **Admin tuning UI** (`mcm-engine admin`). A small co-located web app — no external
  dependencies (stdlib server, self-contained pages): an editable rules grid with
  realtime colorize as the KB changes, and a node-graph structure view (rules colored
  by importance, clustered by category, edges from relations). Reads go direct; writes
  go through `set_rule_metadata`. An `mcm-admin` service is wired into the example
  Compose stack (trusted-LAN only).
- **Automatic rules-ingestion funnel.** A model-free mechanical funnel (`rulesift`:
  span extraction → rule-shaped gate → MinHash novelty banding → intra-run dedup) plus
  provider-agnostic adjudication (harness-delegation or a standalone cheap model), so
  `ingest --rules`/`--auto` surface or commit only net-new, rule-shaped candidates.
- **Full-coverage ingestion.** `text-dir` detects text by content-sniff (retires the
  strict extension allowlist), and one `ingest` run unions **all** matching ingesters
  (`find_all`) instead of just the first, so a polyglot repo no longer silently drops
  its Markdown or other-language files.
- **Example Compose stack** (`examples/docker-compose.yml`, Postgres + daemon,
  database-authoritative) with `examples/.env.example`, and a **Helm chart**
  (`deploy/helm/mcm-engine/`) — bundled Postgres StatefulSet by default or an external
  DB via `postgresql.enabled=false`, ClusterIP + optional Ingress, `/healthz`+`/readyz`.

### Changed
- **Migration-framework parity.** Postgres now version-stamps `_mcm_versions` (in
  `ensure_schema`, after its idempotent guarded DDL) the way SQLite's `migrate_core`
  does, so both backends report a legible `CORE_VERSION` (now 11).
- **Fail-closed store integrity.** A `StorageIdentity` plus an `authoritative_store`
  binding (`build_verified_context`, the composition-root choke point) makes every
  entrypoint refuse to run against a store other than the pinned one — closing the
  two-DB "stray database" class of bug.
- **Idempotent ingest + blast-radius guard.** Net-new detection dedups on a content
  hash at the write path (`ingest → commit → ingest` is a no-op), and rule archival
  (`sync_rules` + the watcher) refuses to storm-delete a large fraction of the corpus
  without `force`.
- **`link_knowledge`** relation types are a validated enum with docstring guidance;
  CI bumped to Node 24 actions.

### Fixed
- **Hooks no longer read a shadow database.** `SessionStart` injects a directive to
  call the MCP `session_start` tool instead of reading a local DB; ambient recall is
  transport-adaptive (HTTP → MCP-over-HTTP, stdio → the local authoritative store).
- **`link_knowledge` deadlock** from nudge escalation blocking every tool (including
  the reads needed to recover) — the periodic nudge advises but never hard-blocks.
- **Admin UI defects** — the sticky header no longer overlaps rows (a wrapper's
  `overflow-x` had nested a scroll context), and the 2-second poll no longer clobbers
  an in-progress edit (keyed reconciliation that skips the focused control).

## [3.0.0] — 2026-07-03

The "truth and hygiene" release: memory that knows what's correct, what's stale,
and what conflicts — and that agents can't dead-lock.

### Added
- **Correctness axis** — `report_outcome(rule_ids, passed)` records whether acting on a
  rule actually worked, as a signal separate from popularity. An **author≠judge** guard
  makes a rule author's report on their own rule advisory-only (no self-certification).
- **Graded trust map** — optional `actor→weight` map (`MCM_TRUST_WEIGHTS`,
  `MCM_TRUST_DEFAULT`) weights outcomes by reporter, applied at rank time (late-binding).
- **Supersession** — `supersede_rule(old, new)` soft-expires a rule (`valid_until`,
  `superseded_by`, `status`); superseded rules leave default search but stay for audit.
  Never hard-deletes.
- **KB hygiene tools** (deterministic, read-only, surfacing-only):
  `find_duplicate_rules` (MinHash/LSH), `find_conflicting_rules` (topic-similar/
  body-divergent, typed `contradictory`/`subsumes`/`subsumed`), and `consolidation_report`
  + the `consolidate` CLI (merge/conflict/stale candidates in one report).
- **DB→git review mirror** — `export-mirror` CLI renders active rules to a one-way git
  repo for diffable review.
- **Opt-in ambient recall** (`MCM_AMBIENT_RECALL`) — the PreToolUse hook surfaces a
  relevant rule from what you're editing (best-effort, tight timeout, rate-limited,
  never blocks) — plus one-hop **spreading activation** over linked rules in search.
- **Poisoning defense** — retrieved rule content is delimited as untrusted *data* at read
  time; `add_rule` flags injection markers ("ignore previous instructions", …) without
  rejecting.
- **Token ledger** — estimates tokens saved by recall vs. spent on stores; net shown in
  `session_start`.
- **Source-of-authority axis** — `source_of_truth: files | database` for files-win vs.
  DB-authoritative (fleet/pod) deployments.

### Changed
- **Ranking reformulated** — `compose_rank` is now an additive-hybrid weighted sum of
  normalized signals (relevance, hit, reinforcement, correctness, recency), with relevance
  weighted above the others so counters can't swamp a strong match.
- **Scale-free relevance** — relevance is batch-min-max normalized in the search layer, so
  ranking behaves identically on SQLite bm25 and Postgres `ts_rank_cd` (a fixed-scale
  sigmoid mis-ranked Postgres).
- **Schema** — `CORE_VERSION` 8 → 10: `rule_outcomes` table + correctness/supersession
  columns on `rules` (v9), `token_ledger` table (v10). SQLite and Postgres both migrated;
  migrations are idempotent and run on startup.

### Fixed
- **PreToolUse hook is now fail-open.** It records a `consultation_gap` event and always
  allows the edit (exit 0) instead of blocking — fixing a catch-22 where a blocked agent
  could not call the reset tool because the backend it needed was the thing that was down.
- **FastMCP DNS-rebinding `421` over LAN/Docker.** FastMCP auto-enabled a localhost-only
  host allow-list even when bound to `0.0.0.0`; the daemon now derives the allow-list from
  the real bind host, with `--allowed-host` / `MCM_ALLOWED_HOSTS` escapes.
- **`source_of_truth` default trap** documented — a `database`-intended pod that forgets
  `MCM_SOURCE_OF_TRUTH=database` risks archiving its DB-only rules.

## [2.0.0]

- **Pluggable multi-backend** across four axes (`storage` / `counters` / `search` /
  `session`) — SQLite / Postgres / Redis / OpenSearch, selectable per axis via config.
- **Provenance** — append-only `rule_events` with actor attribution; full rule body stored
  in the DB.
- **Daemon mode** (`serve`) over HTTP/SSE with `/healthz` + `/readyz`, and the files-win
  **watcher cascade**.
- **Backend migration** (`migrate`), a **container image**, and an adapter **conformance
  suite** lifted as a reusable library.

## [1.0.0]

- Initial release: a single-file SQLite knowledge/rules/errors/negatives store with
  session handoff and behavioral nudges, served to coding agents over MCP (stdio).
