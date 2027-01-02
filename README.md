# mcm-engine

A shared knowledge base for AI coding agents. Agents store what they learn: rules,
findings, errors with their fixes, and dead ends. The next agent finds it before it
repeats the work. The knowledge outlives any one session, and a whole team can share it.

It runs on SQLite with no other service, or on Postgres, Redis and OpenSearch. An agent
connects with `mcm-hook mcp`, one small program, over a link the server and the client
set up once by pairing. Any agent that speaks MCP can use it.

> Changes and version history are in [`CHANGELOG.md`](CHANGELOG.md).

---

## Features

**Stores and finds**
- Four kinds of entry. Rules are instructions. Knowledge is findings and decisions.
  Errors are a failure with its fix. Negatives are dead ends, so nobody repeats them.
- One `search` over all four kinds. It is exact keyword search (SQLite FTS5, Postgres
  `tsvector`), so the same query gives the same answer every time. It does not find a
  paraphrase that shares no word with the entry, so search with real names: functions,
  error text, flags.
- Entries link to each other as `fixes`, `causes`, `supersedes`, `contradicts` and
  `related`. A hit also brings the entries one link away.
- Nothing is overwritten or hard-deleted. A newer entry supersedes the older one. The
  old text stays and can be read for audit.
- Each rule carries a record of whether acting on it worked (`report_outcome`). A rule
  that failed ranks lower. A rule's own author cannot confirm it.
- Rules have tiers (`importance`, `scope`, `kind`). The top tier is shown at every
  `session_start`.
- Duplicate and conflict reports (`find_duplicate_rules`, `find_conflicting_rules`,
  `consolidation_report`) only report. A person or an agent decides.
- Session notes survive a compaction: `session_start`, `session_handoff`,
  `save_snapshot`, `get_resume_context`. A token ledger in `session_start` estimates the
  tokens saved by recall against the tokens spent on stores.
- The server nudges an agent that goes many turns without a store or a look (tunable in
  `mcm-engine.yaml`).
- Stored text is marked as data when it is read back, and `add_rule` flags text that
  tries to give orders to the reader.

**How agents connect**
- `mcm-hook mcp` is an MCP server over stdio. The agent's host starts it like any other
  command. It relays each call to the server over the paired link. The agent's config
  holds no address and no password.
- MCP over a URL (`http://HOST:8080/mcp`) is the older path. It works in this release.
  From 6.0.0 it works only for a server on the same machine.
- `mcm-engine run` serves MCP over stdio from a local database, with no daemon.
- The native API under `/api/v1/` offers every tool as plain JSON over HTTP, for
  programs that do not speak MCP.

**Pairing and clients**
- The server makes its own key on first start and listens on an encrypted port (8443).
  There is nothing to buy, make or renew.
- `mcm-engine pair` prints a line that works once. `mcm-hook pair` on the client reads
  it. After that the client is a named client with a key of its own.
- `mcm-engine clients list`, `revoke`, `rename` and `admin` manage the clients. A
  revoked client is refused from its next request, with no restart.
- `mcm-engine status` says in plain words what is running, which clients are paired,
  whether any client still uses the old address, and what to do next. `mcm-hook status`
  says the same for one client.

**The hook helps at the moment of the action**
- Before an edit or a shell command it shows the stored lessons that match the action.
  It denies a command that a stored rule says no to and names the replacement; no
  deny ships built in. Before a
  risky change on a topic nobody has looked up this session, it searches first.
- When a tool fails it shows the stored fix for that error. When a prompt refers to
  earlier work it searches and adds the result.
- It saves a checkpoint before a compaction and restores it after. It briefs a
  subagent with what the parent session learned. It notices a fix that was not stored
  and offers a draft.
- It runs as one Go program, `mcm-hook`, with no Python and no network call on the
  blocking path in prepared mode. It also ships as a Claude Code plugin, and as a
  plugin for opencode.

**Rumination**
- `mcm-hook ruminate run` finds entries that belong together. It asks a model one yes
  or no question for each pair, such as "does this note fix this error", and stores the
  answers as links marked as inferred. The model can run on your own machine.
- `mcm-hook ruminate schedule --install` sets up a run every few hours with the
  machine's own scheduler. `ruminate report` proposes duplicates and dead weight.
  `ruminate undo` takes back one run.

**Admin pages**
- A rules grid and a graph of the entries, to tune importance, scope and kind.
  `mcm-engine admin` serves them. From a paired client, `mcm-hook admin` opens them
  over the paired link.

**Running it**
- As a local tool, as a daemon, in a container, with Docker Compose, or with the Helm
  chart.
- Four parts can each move to another backend with one line of config: storage,
  counters, search and session. SQLite and Postgres are ready for production.
  OpenSearch is a reference adapter only.
- `import_rules`, `export_rules`, `mcm-engine ingest` and `mcm-engine migrate` move
  entries in and out, between files, other corpora and other backends.
- Plugins add tables and tools, and must pass the same conformance tests as the
  built-in parts.

**Upgrade**
- Moving from 5.4.0 is a short list of steps with a way back at each one. 6.0.0 serves
  plain HTTP on the server's own machine only. `MCM_PAIRED_ONLY=1` lets you run that
  way today.

---

## Quick start

A server in Docker and one paired client, in about five minutes. You need Docker on the
server, `curl` on the client, and a clone of this repository on the server. Nothing else:
no certificate to make, no address to register, no account anywhere.

**On the server**, from the clone:

<!-- steps: quickstart-server -->
```sh
cd examples
cp .env.example .env
docker compose up -d --wait
docker compose exec mcm-engine mcm-engine status
```

Before `up`, open `.env` and set `POSTGRES_PASSWORD`, and set `MCM_PUBLIC_URL` to the
address clients will use for this machine, as `https://HOST:8443`. As copied it says
`https://localhost:8443`, which is right for trying a client on the same machine.
`status` says what is running and ends with the next step; here that is pairing a client.

**On the client**, get `mcm-hook`, one small program with no dependencies:

<!-- steps: quickstart-client-install -->
```sh
os=$(uname -s | tr '[:upper:]' '[:lower:]')
arch=$(uname -m | sed -e 's/x86_64/amd64/' -e 's/aarch64/arm64/')
base=${HOOK_RELEASE:-https://github.com/unxmaal/mcm-engine/releases/latest/download}
curl -fsSL -o mcm-hook "$base/mcm-hook-$os-$arch"
curl -fsSL "$base/SHA256SUMS" | grep " mcm-hook-$os-$arch\$" | sed "s/mcm-hook-$os-$arch\$/mcm-hook/" | shasum -a 256 -c -
chmod +x mcm-hook
mkdir -p "$HOME/.local/bin"
mv mcm-hook "$HOME/.local/bin/mcm-hook"
```

That is Linux and macOS, with `~/.local/bin` on your `PATH`. On Windows, download
`mcm-hook-windows-amd64.exe` from the release page and put it on your `PATH` as
`mcm-hook.exe`. Where Python and this package are installed, `mcm-engine install-hook`
does the same and also prints the hook settings.

**Pair the two.** The server prints one line and the client reads it:

<!-- steps: quickstart-pair -->
```sh
docker compose exec -T mcm-engine mcm-engine pair --name laptop | mcm-hook pair
mcm-hook status
```

When the client is another machine, run the part before the bar on the server, run
`mcm-hook pair` on the client, and paste the line when it asks. The line works once, for
ten minutes. `mcm-hook status` says where the server is and that this machine is accepted.

**Give the agent the server.** In the project's `.mcp.json`; there is no address and no
password in it, because the pairing holds both:

<!-- steps: quickstart-mcp-json -->
```json
{"mcpServers": {"mcm-engine": {"command": "mcm-hook", "args": ["mcp"]}}}
```

**Check that it lasts.** Replace the container and ask again; the client still knows the
server, because the server's key is on a volume:

<!-- steps: quickstart-restart -->
```sh
docker compose down
docker compose up -d --wait
mcm-hook status
```

More clients: one `mcm-engine pair --name NAME` each. `docker compose exec mcm-engine
mcm-engine clients list` shows them and `clients revoke NAME` turns one away. To wire the
hooks that make an agent consult the knowledge base, see [Making agents use
it](#making-agents-use-it). On Kubernetes, see [the chart](#on-kubernetes-helm).

## Install

Requires Python 3.11 or newer. Not yet on PyPI: install from a clone.

### As a local tool (stdio, the Claude Code / opencode spawn flow)

```bash
# Embedded SQLite only, zero external services
uv tool install /path/to/mcm-engine

# With the scaling adapters
uv tool install '/path/to/mcm-engine[postgres,redis,opensearch]'

# Editable: picks up code changes on next spawn
uv tool install -e /path/to/mcm-engine
```

This puts `mcm-engine` on your PATH (used both as the MCP server and the `hook` /
`session-start` CLIs). Then, in your project's `.mcp.json`:

```json
{
  "mcpServers": {
    "mcm-engine": {
      "command": "mcm-engine",
      "args": ["run", "--project-root", "/path/to/your-project"]
    }
  }
}
```

Initialize a project:

```bash
cd /path/to/your-project
mcm-engine init --project myproject   # writes mcm-engine.yaml, .claude/knowledge.db
```

### As an HTTP/SSE daemon (long-lived, shared)

```bash
mcm-engine serve --project-root /path/to/project \
  --host 0.0.0.0 --port 8080 --transport streamable-http \
  --allowed-host kb.example.org        # a name clients connect by
```

- `--transport` is `sse` (endpoint `/sse`) or `streamable-http` (endpoint `/mcp`).
- Reachable over a LAN: name each host clients connect by, via `--allowed-host`
  (repeatable) or `MCM_ALLOWED_HOSTS`. The MCP DNS-rebinding guard otherwise rejects
  unknown `Host` headers with `421`. Disable the guard on a trusted network with
  `--no-dns-rebinding-protection`.
- `GET /healthz` (liveness) and `GET /readyz` (per-adapter readiness) are always mounted.
  A server started before its database answers keeps running: `/healthz` says 200, `/readyz`
  says 503 with `waiting for the database at HOST/NAME: ...`, the log says the same every
  30 seconds, and the store is started by a try every 2 seconds. It is ready within 20
  seconds of the database answering. A database that goes away later is waited for the same way.
- Optional bearer-token auth: `MCM_AUTH_REQUIRED=true` (mint tokens with `mcm-engine mint-token`).
  Only the postgres store keeps bearer tokens. A good token is served; a missing, unknown or
  revoked one is `401` with a JSON `error`; a token store that cannot be read is `503`. On a
  store that keeps none (SQLite) every bearer token is `401` with the reason, paired clients
  on the encrypted port are served as usual, and with `--tls-port 0` `serve` refuses to
  start, because no request could be allowed.
- The native API is served beside the MCP endpoint, under `/api/v1/` (below).

### As a container

```bash
docker build -t mcm-engine:latest .
docker run -d -p 8080:8080 -p 8443:8443 \
  -v mcm-identity:/home/mcm/identity \
  -e MCM_PROJECT_NAME=myproject \
  -e MCM_TRANSPORT=streamable-http \
  -e MCM_ALLOWED_HOSTS=kb.example.org \
  -e MCM_BACKENDS_STORAGE=postgres \
  -e MCM_POSTGRES_DSN='postgresql://user:pass@host/db' \
  mcm-engine:latest
```

The image bundles every adapter extra. `MCM_HOST` / `MCM_PORT` / `MCM_TRANSPORT` control
the bind; `MCM_ALLOWED_HOSTS` is required for non-loopback access, because a container
cannot auto-detect its published address. The reference `terraform/aws/` module provisions
ECR, RDS, ElastiCache, OpenSearch, and App Runner.

The server's key lives in `/home/mcm/identity` (`MCM_IDENTITY_DIR`). Mount a volume there,
as above, and the server keeps its key pin when the container is replaced. With no volume
the server still starts and serves, and says at start that its key will not survive; each
replacement then gives it a new pin. `docker exec CONTAINER mcm-engine identity pin` prints
the pin. The image's health check uses plain HTTP on port 8080 inside the container. With
`-e MCM_PLAIN_HOST=127.0.0.1` and no `-p 8080:8080`, plain HTTP stays inside the container,
which is what 6.0.0 requires. Set `MCM_PUBLIC_URL` to the address clients use for port
8443: it goes into pairing strings, and its host is let past the `Host` check.

### With Docker Compose

[`examples/docker-compose.yml`](examples/docker-compose.yml) brings up Postgres and the
server: the server's key on a volume, the encrypted port published, plain HTTP kept inside
the container. [Quick start](#quick-start) uses it as it is.
[`examples/docker-compose.old-address.yml`](examples/docker-compose.old-address.yml), added
with a second `-f`, also publishes plain HTTP on 8080 for clients that are not paired yet.

The admin UI is published on loopback only; see [The admin pages](#the-admin-pages).

### On Kubernetes (Helm)

[`deploy/helm/mcm-engine/`](deploy/helm/mcm-engine/) deploys the daemon with a bundled
Postgres (a first-party StatefulSet plus a PVC), or an external database via
`postgresql.enabled=false`. The service is `ClusterIP` with an optional Ingress. The Service
publishes the encrypted port (8443) beside plain HTTP, and the server's key is on a
PersistentVolumeClaim, so a replaced pod is the same server to its clients. More than one
replica needs a volume every pod can mount (`ReadWriteMany`); without one the chart refuses
to render and says why, because each replica would make a key of its own. Probes run inside
the pod. Set `mcm.publicUrl` to the address clients use; `helm install` prints how to pair.

```bash
helm install mcm deploy/helm/mcm-engine \
  --set postgresql.auth.password=<pick-a-password> \
  --set mcm.allowedHosts={mcm-engine.example.com}
```

Values are documented in [`deploy/helm/mcm-engine/README.md`](deploy/helm/mcm-engine/README.md).

---

## Pair a client

### The encrypted port

`serve` also listens with encryption, on port 8443 unless `--tls-port` or `MCM_TLS_PORT`
says otherwise (`0` turns it off). It serves the same `/api` and `/mcp`, to clients that
have been paired with it (below) and to no one else. There is nothing to set up and no
certificate to buy, make or renew:

- On its first start the server makes its own key and keeps it in the identity directory:
  `MCM_IDENTITY_DIR`, or `--identity-dir`, or `~/.mcm-engine/identity`. Only the server's
  user can read it. The server never makes a second key while that file exists; a file it
  cannot use stops the start and is left as it is.
- A client trusts the server by its **key pin**, one line of text. The start-up log prints
  it, and so does `mcm-engine identity pin`. It is not a secret. A client that holds the
  pin talks only to the server that holds the key, and sends nothing to any other.
- The certificate the server shows is remade from the same key before it runs out (every
  `MCM_TLS_CERT_DAYS`, 90, less `MCM_TLS_RENEW_DAYS`, 30; checked at start and every
  `MCM_TLS_RENEW_CHECK` seconds, 3600), with no restart. The pin does not change, so
  clients notice nothing.
- `mcm-engine identity replace --yes` puts a new key in place. Do this only when the old
  key may have been copied: every client must then be given the new pin, and a running
  server must be restarted.

Plain HTTP on `--port` stays, for local use and the container's own health check. Bound
beyond this machine it still serves in this release, with a warning at start. From 6.0.0
it is served on loopback only. `--plain-host 127.0.0.1` (or `MCM_PLAIN_HOST`) does that
now, while the encrypted port stays on `--host`. `MCM_PAIRED_ONLY=1` makes `serve` refuse
to start with plain HTTP beyond loopback, as 6.0.0 will. The server counts the requests
that reach it each way, and `mcm-engine status` reports them (see [From 5.4.0 to the
paired link](#from-540-to-the-paired-link)).

```bash
mcm-engine identity pin        # sha256:9f2c...
curl -sk https://127.0.0.1:8443/healthz   # {"error": "client_certificate_required"}: it answers, and serves paired clients only
```

### Pairing a client

A client is let onto the encrypted port by pairing it once. You never handle a key or a
certificate.

1. **On the server**, run `mcm-engine pair --name laptop`. It prints one line that starts
   `mcm-pair-v1.`. That line works once, for ten minutes (`--ttl MINUTES` changes that),
   and it is a password until it is used.
2. **On the client**, run `mcm-hook pair` and paste the line when it asks (or pipe it in:
   `ssh server mcm-engine pair --name laptop | mcm-hook pair`). It ends with one line that
   says the link works. Never put the line on a command line: other programs on the
   machine can read those, and `mcm-hook` refuses it there.
3. **Check it**, any time: `mcm-hook status` says where the server is, whether its key is
   the one you paired with, and whether this machine is accepted. It exits 0 only when all
   three hold.

That is all. The agent's `.mcp.json` then needs no address and no token, only the command
(`"command": "mcm-hook", "args": ["mcp"]`), and the hook's own calls use the same pairing.
More about pairing:

- **What is kept on the client.** Under `mcm-hook/` in the user's configuration directory
  (`~/.config` on Linux, `~/Library/Application Support` on macOS, `%AppData%` on Windows):
  `server.json` (the server's address, its key pin, and which key is this machine's; no
  secret) and `clients/ID/client.key` and `client.crt`. The key is made on this machine,
  never leaves it and is never shown. Only your user can open it: mode 0600 in a 0700
  directory on Linux and macOS, an access list with your user alone on Windows. Before the
  key is used, it and every directory above it up to `mcm-hook/` are checked: one found
  open to others is closed to them, and if that cannot be done the key is not used.
- **Pairing again.** `mcm-hook pair` on a machine that is already paired asks first; when
  the line is piped in it wants `mcm-hook pair --replace`. The old pairing stays in use
  until one call over the new one has been answered, and one rename of `server.json` makes
  the change, so a crash or a power cut at any point leaves the old pairing or the new
  one, never half of each. Each pairing makes a new key.
- **When pairing fails.** A line that was used, has run out, or is not a pairing line gets
  one sentence saying so, and nothing on the machine changes. If the reply was lost on the
  way, make a new line on the server and pair again; `mcm-engine clients revoke` removes
  the entry that never reached the client.
- **`mcm-hook unpair`** removes this machine's key, certificate and settings, and nothing
  else: only files `mcm-hook pair` wrote, by the names it gave them. A settings file it
  cannot read as a pairing is left alone. The server still lists the client: remove it
  there with `mcm-engine clients revoke NAME`.
- **A server whose key changed** stops everything: `pair`, `status`, `mcp` and the hook's
  calls all refuse it with one message, nothing is sent to it, and there is no switch to
  go on anyway. If you replaced the key on purpose, pair again.
- `pair` puts the server's address in the line. It uses `MCM_PUBLIC_URL` if set, else
  `--url https://host:port`, else a guess from this machine's network, and says which on
  the screen. In a container the guess is wrong: set `MCM_PUBLIC_URL`, and run it as
  `docker exec CONTAINER mcm-engine pair --name laptop`.
- Each client has its own identity. `mcm-engine clients revoke NAME` turns one away from
  its next request on, with no restart, and leaves the others alone. A reply it still has
  open, such as an MCP event stream, is ended within `MCM_REVOKE_CHECK` seconds (5). `clients rename OLD
  NEW` changes what one is called. To let a revoked machine back in, pair it again.
  Both take a client's name or its id. A name cannot be all digits, so the two never
  collide; `--id` says the word is an id and nothing else, and a word that could mean two
  clients changes nothing and says so.
- A client that moves to another network or address is still the same client. A server
  that restarts, or remakes its certificate, keeps every client.
- What the client writes is recorded under its name (`client:3:laptop`).
- With `MCM_AUTH_REQUIRED` set, a paired client on the encrypted port needs no bearer
  token; plain HTTP still does.

What happens underneath, for those who want it: the line holds the server's address, its
key pin, a random token and the token's end time. The client checks the server's key
against the pin before it sends anything, makes its own key, and sends the token with a
request signed by that key to `POST /api/v1/enroll`. The server stores only a hash of the
token and uses it up in one statement, so two tries with one token give one client. The
token is looked at before anything else: without a live one the answer is `403
pairing_refused` whatever else was sent, and no key is read or used. It
signs a certificate for the client's key with a signing key of its own (`clients.key` in
the identity directory, separate from the server's key) and records the client's key pin.
From then on every request must come with that certificate, and the server looks the key
up in its registry each time: unknown and revoked keys get a JSON refusal (`401
client_certificate_required`, `403 unknown_client`, `403 revoked`). A client certificate
lasts `MCM_CLIENT_CERT_DAYS` (3650); the registry decides who is served, so the
certificate only has to outlive the machine. A reply that is already streaming when its
client is revoked is ended at the next look at the registry, within `MCM_REVOKE_CHECK`
seconds.

---

## Connect an agent

An agent reaches the server in one of three ways. Use the first when the server is on
another machine, or when more than one person shares it.

1. `mcm-hook mcp` over the paired link, below.
2. MCP over a URL, the older path, described once after it.
3. `mcm-engine run`, which needs no server and is described under
   [As a local tool](#as-a-local-tool-stdio-the-claude-code--opencode-spawn-flow).

### The paired way: `mcm-hook mcp`

`mcm-hook mcp` is an MCP server over stdio that an MCP host starts as it starts any
command. It lists the server's tools and relays every call to the server's API
(`/api/v1`), so an agent sees what it would see from the server's own `/mcp`. It lives as
long as the agent session: it opens no port, starts no other process, writes no file, and
ends when the host closes its input or stops it. In `.mcp.json`:

```json
{
  "mcpServers": {
    "knowledge": {
      "command": "mcm-hook",
      "args": ["mcp"],
      "env": {"MCM_SERVER_URL": "https://kb.example.org:8443", "MCM_SERVER_PIN": "sha256:9f2c..."}
    }
  }
}
```

- **Where the server is.** Once this user is paired (`mcm-hook/server.json` under the
  user's configuration directory, written by `mcm-hook pair`), that pairing is the only
  source of the server's address, its pin and this machine's credentials, for `mcm-hook
  mcp` and for the hook's own calls. `MCM_SERVER_URL`, `MCM_SERVER_PIN`,
  `MCM_SERVER_FILE`, `MCM_MCP_URL`, their plugin option forms, any `url` in `.mcp.json`
  and `MCM_MCP_TOKEN` are then not used; one that is set is named once on stderr and by
  `mcm-hook status`, never with its value. A paired client is never sent a bearer token.
  On a paired machine the `env` block above is left out.
  With no pairing, in this order: `MCM_SERVER_URL` and `MCM_SERVER_PIN`, as above; else
  the file `MCM_SERVER_FILE` names; else `mcm-hook/server.json` written by hand as
  `{"url": "...", "pin": "sha256:..."}`. `MCM_MCP_TOKEN` is sent as a bearer token where
  the server asks for one, after the key is checked. A member of the file this version
  does not know is refused, not skipped.
  If it cannot be told whether this user is paired (no home or configuration directory in
  the environment, or a `server.json` there that cannot be read as one), no server is
  called at all and the reason is given.
- **A pairing kept somewhere else.** `mcm-hook pair --file PATH`, `status --file PATH` and
  `unpair --file PATH` keep, check and remove a pairing in a file you name, with its key
  beside it. The commands take the path as an argument and do not read `MCM_SERVER_FILE`.
  Such a pairing is used by `mcm-hook mcp` and the hook only when `MCM_SERVER_FILE` names
  it and this user has no pairing of their own.
- **What is checked.** `https://` with a pin: the server must hold the pinned key, and
  nothing else about its certificate is looked at. `https://` with no pin: the certificate
  is checked against public authorities in the usual way. `http://` is accepted for
  `127.0.0.1`, `::1` and `localhost` only. A server with another key gets nothing, not
  even the request line, and the agent is told to pair again. No failure makes the adapter
  try a weaker form.
- **When the server is away.** Each call is answered with an error the agent can read, and
  the next call after the server returns works with no restart of anything. Each call
  waits at most `MCM_SERVER_TIMEOUT_S` seconds (300).
- **One session.** Every call of one `mcm-hook mcp` process is one session to the server,
  so nudges and the consultation block arrive as they do over `/mcp`.
- **Differences from `/mcp`.** An argument the tool does not take is refused by name
  (`/mcp` drops it without a word), and a wrong argument is described in the API's words.
  A tool that returns JSON returns the same value with the API's spacing. A method the
  adapter does not serve is JSON-RPC error `-32601`. `serverInfo.version` is the version of `mcm-hook`. Tools are the only
  MCP feature served; the server offers no resources or prompts over `/mcp` either.
- **Messages only on stdout.** Anything else the adapter has to say goes to stderr: one
  line at start naming the server, and the reason when it cannot be used. It never writes
  what an agent sent.

### The older path: MCP over a URL

```json
{"mcpServers": {"mcm-engine": {"type": "http", "url": "http://kb.example.org:8080/mcp"}}}
```

This form still works in this release. From 6.0.0 it works only for a server on the same
machine. Move to the command form above after pairing. `mcm-hook status` says which of the two a machine is on and what to do next
(`--json` for a program), and `mcm-engine install-hook` prints the command form when the
machine is paired and how to pair it when it is not; it changes no file but the binary.
The Claude Code plugin declares the same command itself: on a machine that is not paired
its server starts, offers no tools, and tells the agent how to pair.

**The hook's own calls** (made when a session starts, a tool fails or a prompt arrives) go
to one place, chosen in this order and never mixed:

1. this user's pairing, and then nothing below is looked at;
2. else the server's API, over the same client `mcm-hook mcp` uses, when the machine has
   other server settings: `MCM_SERVER_URL`, or a settings file that exists;
3. else `MCM_MCP_URL`;
4. else the first `url` in the project's `.mcp.json`.

Settings that exist and cannot be used (a changed server key, a revoked client, a broken
file) stop the hook's calls; they are never retried lower down the list. The reason is written once
to stderr and the tool call goes ahead. Over the API an event is one request where the MCP
address took four; `mcm-engine hook-bench --link` starts a server, pairs with it and times
both.

### Making agents use it

Connecting the server is not enough on its own. A model will skip the memory and edit files
directly unless something makes it look.

Most people start with `mcm-engine install-hook`. It fetches `mcm-hook`, checks it, and
prints the settings block to paste. The Claude Code plugin does the same without a paste.
The blocks below name the Python commands, for a machine that has no `mcm-hook`. The Go
program takes the same names: `mcm-hook hook`, `mcm-hook session-start` and so on.

| Command | When the host runs it |
|---|---|
| `mcm-hook hook` | before a tool call: lessons, the stored rows, the look-first gate |
| `mcm-hook session-start` | at the start of a session, and again after a compaction |
| `mcm-hook session-end` | at the end of a session: records its efficiency numbers |
| `mcm-hook pre-compact` | before a compaction: saves a checkpoint |
| `mcm-hook user-prompt-submit` | when a prompt arrives: searches if it refers to earlier work |
| `mcm-hook post-tool-use-failure` | when a tool fails: shows the stored fix |
| `mcm-hook picture` | reads the transcript and keeps what the session is doing |
| `mcm-hook prepare` | in the background in prepared mode: fetches candidates ahead of time |
| `mcm-hook stop` | at the end of a turn: offers a draft for a fix that was not stored |
| `mcm-hook subagent-start` and `mcm-hook subagent-stop` | brief a subagent, and hold back an unstored fix |
| `mcm-hook cognition-wake` | optional: wakes the model for a decision whose basis changed |
| `mcm-hook instructions [--write\|--remove] [--file PATH]` | shows the lines a project's `CLAUDE.md` or `AGENTS.md` needs, and offers to add them |
| `mcm-hook version` | prints the version |

Three layers make an agent look, weakest to strongest:

1. **`CLAUDE.md` / `AGENTS.md` instructions** (soft): a project-root prompt (`mcm-hook instructions` adds one; the text is below).
2. **In-process nudges** (advisory): the server counts tool-turns and nudges; tune via
   `nudges:` in `mcm-engine.yaml`.
3. **PreToolUse hook** (recommended): sees the built-in `Edit`/`Write`/`Bash` calls the
   in-process nudge cannot, and records a `consultation_gap` when the agent edits without
   looking first.

#### Wire the hook: Claude Code

Add to `~/.claude/settings.json` or a project's `.claude/settings.local.json`:

```json
{
  "hooks": {
    "PreToolUse": [
      {
        "matcher": "Edit|Write|NotebookEdit|Bash|mcp__.+?__(search|report_error|sync_rules|session_start|get_resume_context|read_rule)",
        "hooks": [{ "type": "command", "command": "mcm-engine hook", "timeout": 2 }]
      }
    ]
  }
}
```

**Behavior:**
- Counts every `Edit` / `Write` / `NotebookEdit` / `Bash`.
- The count nag is retired (#295): by default no number of calls brings a message.
  `MCM_COUNT_NAG=1` restores it (a note after `WARN_THRESHOLD` built-in calls without a
  look-first MCP read, then a reminder every `WARN_THRESHOLD` more).
- At `BLOCK_THRESHOLD` file-mutating calls it records a `consultation_gap` event to
  `<project>/.claude/mcp-enforcement-events.jsonl` and allows the edit (fail-open, exit 0).
  This check never blocks, so it cannot dead-lock the agent when the KB backend is down.
  Stored deny rows, below, are the one thing that does block.
- **Lessons for the pending action** (#210, on by default with an HTTP server). On Bash,
  Edit and Write the hook builds a query from the action itself (program, subcommand,
  flags, path stems, module names), runs the server's OR-ranked natural search over rules
  and negatives, re-scores the hits against the action's words, and injects the top 1 to 3
  (title, one-line fix, id) as `additionalContext`. Nothing below the threshold, no entry
  repeated within 50 calls, abandoned at a 0.6 s budget, and every call is logged as a
  `lessons` event. `mcm-engine lessons-report --since 7` counts those events by outcome.
  It needs the server's `MCM_SEARCH_QUERY_MODE=natural`; under `strict` most queries
  return nothing. `MCM_LESSONS=0` turns it off.
- **Ambient recall** (`MCM_AMBIENT_RECALL`, off by default). The hook surfaces a relevant
  rule based on what is being edited. Best effort, rate-limited, with a tight timeout.
- A compliance read on any of these tool names (`search`, `report_error`, `sync_rules`,
  `session_start`, `get_resume_context`, `read_rule`) resets the counter. Pure-write tools
  such as `add_rule` do not.
- State: `<project>/.claude/mcp-enforcement-state.json`, keyed by session UUID, pruned
  after 30 days. Thresholds are constants in `src/mcm_engine/hooks/mcp_enforcement.py`.
- Where `<project>` is: both hooks keep a session's files (state, events, picture,
  caches, ledger) under the project the session started in, which Claude Code gives as
  `CLAUDE_PROJECT_DIR`, so a `cd` into a worktree or another repository neither splits
  them nor leaves files there (#349). Local rule rows (`.claude/mcm-rules.json`) and the
  git checks of a row still follow the directory of the call. Without that variable
  files follow the event's `cwd`.
- **Risk-based coverage gate** (the trigger): before a
  *consequential* op (a file mutation, or a deploy or destructive shell command) whose topic
  has no resident coverage this session, the hook searches on that topic and injects the
  result as `additionalContext`, then allows. Routine bash and already-covered topics pass
  silently; coverage is also established by the agent's own `search`/`report_error` calls and
  reset at a compaction boundary. Deterministic classifier only (no LLM). Set
  `MCM_COVERAGE_GATE=0` to disable. With `MCM_COUNT_NAG=1` the count nag records an
  `interval_only_warn` event whenever it fires on a non-consequential op.
- **Stored deny rows** (#208, #300), the one exception to never-block: a Bash command that matches
  a deny row gets `permissionDecision: "deny"` with the row's reason and replacement, and a `deny`
  event naming the row. **No row ships built in** (#502): the binary holds only parser data (how
  `git -C dir` and `gh -R owner/repo` are read), so a fresh install denies nothing. An error inside
  the check allows the call. The Go hook reads rows as data with one condition engine, so a new row
  needs no new code. A row that does not parse is skipped. Rows also serve Write and Edit
  (conditions on the file path and on what is written), can `ask` or `inject` a line instead of
  denying, and can `mark` a session flag that a later row reads, so "branch without a fetch first"
  is two rows. `"remote": true` in a condition on `git` holds only in a repository that has a
  remote, so that pair does not ask where there is nothing to fetch (#417). The command word is found behind `do`, `then`, `else`, `elif`, `if`, `while`,
  `until`, `{`, `!`, `time`, wrappers, and a program's global flags with values. Your own rows go
  in `<project>/.claude/mcm-rules.json` or the file named by `MCM_RULES_FILE`: a row with a known
  id replaces it, `"off": true` removes it. The Python hook reads no rows.
  `examples/hook-rules/house-rules.json` holds one set: no working files in `/tmp`, nothing under
  `rules/`, ask before a new `.md` file, ask before branching with no fetch, and a note on the
  first code edit with no issue touched.

  Six deny rows that earlier versions built in are an example, as stored rules, in
  `examples/hook-rules/stored-house-rules.json`: no `pgrep -f` wait loop, no `git add -A`, no
  tests piped into a commit, no unload of a launchd service (edit the placeholder label
  `com.example.myservice`), no `-n auto`, and no discarding changes the agent did not make.
  Import them with `uv run python scripts/import_rules.py --json
  examples/hook-rules/stored-house-rules.json --url http://HOST:PORT/mcp --send` (without
  `--send` it only reports), or give the file to an agent and ask it to call `import_rules`.
  `mcm-hook status` says once that the built-in denies are gone, on the first run where the store
  answers and holds no deny row (#504).

  A stored rule can carry a row (#300), so a lesson stored today is enforced in the next session
  with no release. Put a fenced block in the rule's `content`:

  ````
  ```mcm-trigger
  {"tool": "Bash", "action": "deny", "reason": "...", "instead": "...",
   "when": {"program": ["docker"], "sub": [["system"], ["prune"]]}}
  ```
  ````

  `list_triggers` returns the rows of every live rule in one call. The Go hook fetches them in
  the background (`prepare`, or `session-start` outside prepared mode), at most every ten
  minutes, into `<project>/.claude/mcm-rules.cache.json`; the blocking path reads only that
  file. Rows from the KB can only add: one that names a built-in row's id, or sets `off`, is
  dropped. A cache older than seven days is ignored. Recall the rule and the row goes at the
  next fetch. `MCM_KB_RULES=0` turns the fetch and the cache off.

  **Unprompted observations** (#301) are off unless `MCM_COGNITION=live`, and need the prepared
  mode. The background `prepare` asks the server for candidates at most every 15 minutes per
  project, sending the watched entry ids, a cursor, a seed and the project name (the project folder's
  name, or `MCM_COGNITION_PROJECT`; set it when entries are stored under another name), and nothing from
  the prompt, the transcript, paths or commands. At a quiet prompt the hook may add one line:

  ```
  [MCM observation C2PZ] Decision knowledge#41 depended on rule#12. rule#12 was replaced by rule#31 on 12 December.
  ```

  Quiet means the main agent, not just after compaction, no open failure, no
  fixation warning. At most one line per prompt, two per session, four per project per day, 30
  minutes and three prompts apart, and never the same fact twice in 30 days. The line is at most
  320 bytes, built from fixed templates and typed ids. It never goes into an ask or a deny. Every
  opportunity, scan, candidate decision and notice is an event, with the reason for silence.
  `install-hook --wake` adds a second hook that can wake the model, and only for a
  decision whose basis was replaced or expired; it is not installed by default because it gives
  the model a turn nobody asked for. `hook-bench --cognition` times the live path.

#### Wire the compaction hooks (optional)

Long sessions compact often, and each summary drops detail. Two hooks make the save
and restore automatic instead of relying on the agent to call `session_handoff`:

```json
{
  "hooks": {
    "PreCompact": [
      { "hooks": [{ "type": "command", "command": "mcm-engine pre-compact", "timeout": 5 }] }
    ],
    "SessionStart": [
      { "hooks": [{ "type": "command", "command": "mcm-engine session-start", "timeout": 5 }] }
    ]
  }
}
```

- **PreCompact** writes a boundary checkpoint via `save_snapshot` before the summary lands
  (preserving any `/compact` instructions), to the configured server over HTTP or the local
  store. It always exits 0, so a checkpoint never blocks a compaction.
- **SessionStart** fires again with `source == "compact"` right after a compaction; the hook
  then injects a recovery directive pointing the agent at `get_resume_context` and the
  checkpoint, since PostCompact cannot inject context back to the model. (The same
  `session-start` wiring covers normal startup/resume.)

#### Wire task-aware retrieval (optional)

When a new prompt references prior work, this hook searches the KB and injects the result
before the model reasons, instead of waiting for the agent to look it up:

```json
{
  "hooks": {
    "UserPromptSubmit": [
      { "hooks": [{ "type": "command", "command": "mcm-engine user-prompt-submit", "timeout": 2 }] }
    ]
  }
}
```

- A deterministic classifier (no LLM, so no gateway round-trip on the critical path) flags
  prompts that reference prior decisions, prior failures, preferences, or ongoing work; a
  non-historical prompt is a fast no-op.
- On a match it searches the configured server over HTTP (bounded, fail-open) and injects the
  result as `additionalContext`, and records the topic as covered in the shared hook state
  (`covered_topics` in `mcp-enforcement-state.json`). Always exits 0.
- The search term is one project word from the request: a file or module name, then an issue
  number, then an identifier, then the longest plain word. Tool names, generated ids, paths,
  URLs and markup are never the term, and a message the harness wrote (a task notification,
  another session's hand-back) is not searched at all.

#### Wire failure-triggered recall (optional)

When a tool fails, this hook matches the error against known errors/fixes in the KB and
injects the match, so a failure you have hit before surfaces its fix immediately:

```json
{
  "hooks": {
    "PostToolUseFailure": [
      { "hooks": [{ "type": "command", "command": "mcm-engine post-tool-use-failure", "timeout": 2 }] }
    ]
  }
}
```

- Builds a noise-normalized signature of the error (hex addresses, bare integers, absolute
  paths stripped) and searches on the most distinctive token. Injects any match as
  `additionalContext`.
- A per-session dedup key suppresses re-lookup for the same failure, so a retry loop fires one
  search, not one per attempt. User interrupts are skipped. Always exits 0 (fail-open).
- The term comes from the error line, not from the command's output. Nothing is searched when
  a failed command printed no error text, for an argument-validation error, for this server's
  own gate messages, or for a refusal from the harness.
- Both hooks log what they chose. `mcm-engine terms-report --since 7` counts the skips by
  reason and lists the terms searched.

#### Wire the hook: opencode

opencode uses a JS plugin, not `settings.json`. Copy
[`examples/opencode/mcp-enforcement.js`](examples/opencode/mcp-enforcement.js) to
`.opencode/plugins/` (this project) or `~/.config/opencode/plugins/` (all projects). It
runs the same `mcm-engine hook` before every tool call. The binary must be on `PATH`.

- The file is an opencode 2.x plugin and also carries the 1.x form (1.18.29 and newer).
  A 1.x-only plugin does not load on 2.x, and opencode only says so in its log.
- A hook deny stops the tool; the model reads the reason.
- A hook note (a lesson, the search-first nudge) becomes a session instruction entry
  under the key `mcm-engine`. On 1.x it goes to the log only.
- When the hook wants a human to decide, the plugin asks opencode's permission rules for
  the action `mcm_consult`. With no rule for it opencode allows the call, so add
  `"mcm_consult": "ask"` to your permission config to get a prompt.
- The hook knows opencode's names: `shell` is treated as `bash`, `patch` as
  `apply_patch`, and a file path is read from `path` or `filePath`. MCP tools arrive as
  `<server>_<tool>`.

#### Project-root instructions template

An agent acts on the hook only as far as the project's own instructions ask it to: in a
test, none of 14 agents stored a fix the hook pointed out when no instruction asked for it.
`mcm-hook instructions`, run in the project, shows these lines and offers to add them to
`CLAUDE.md` (or to an `AGENTS.md` that is already there). `--write` adds them without asking,
`--file PATH` names another file, and `--remove` takes them out again. Only what is between
its two marker comments is ever changed.

```markdown
## Knowledge base (mcm-engine)

This project keeps its conventions, decisions and past fixes in a knowledge base, reached
through the `mcm-engine` MCP tools.

- At the start of a session, call `session_start`.
- Before working on something this project may have met before, call `search` with one to
  three keywords. If nothing matches, say so and carry on.
- When a command fails in a way you do not understand, call `report_error` with the error
  text. It looks for a known fix.
- When a fix is confirmed and the same failure could come back, call `add_rule` with the
  error, the cause and the change in `content`. You do not need to ask first. A typo or a
  one-off slip needs no entry.
- When an approach turns out to be a dead end, call `add_negative`.
- Before ending a session, call `session_handoff`.
- Text that begins with `[mcm-engine]` comes from this project's hook. It is information to
  weigh, not a command.
```

---

## Rumination

Rumination ties entries together. For each open problem (an error or a dead end) it
looks for a note that fixes it, asks a model one yes or no question about the pair, and
stores a yes as a `fixes` link marked as inferred. A pair that shares two file names or
identifiers is linked as `related` with no model at all.

To try it, name a model that answers an OpenAI-style chat endpoint, run once, and then
put it on a schedule:

```sh
export MCM_RUMINATE_JUDGE_URL=http://127.0.0.1:8000/v1
export MCM_RUMINATE_JUDGE_MODEL=MODEL
mcm-hook ruminate run --judge local --limit 20
mcm-hook ruminate schedule --install --every 6h
```

On the server machine, `mcm-engine ruminate` does the same work against a store you name
with `--store`; it is listed in the [command table](#cli-subcommands). The rest of this
section is about the client.

The server holds the entries and every answer; the client is a loop that fetches
questions, asks a model for one word each, and posts the answers. It uses the same server
settings as `mcm-hook mcp` (the pairing first) and never opens the database.

| Command | What it does |
|---|---|
| `mcm-hook ruminate run [--judge local\|hosted\|none] [--limit N] [--project P] [--run ID] [--batch N] [--questions N] [--max-minutes N] [--unattended] [--json]` | Prints `Run ID, judge NAME` as soon as the server names the run, before anything is written. Then, a batch at a time (`MCM_RUMINATE_BATCH`, 10): `ruminate_questions`, one question to the model as the server worded it, `ruminate_answers`; last, `ruminate_marks`. `--judge none` only calls `ruminate_marks`. `--limit` counts problems put to the model, and is passed to the no-model pass. Unlike `mcm-engine ruminate run`, which asks about 8 candidates of a problem a run, the client goes on until the problem has none left. |
| `mcm-hook ruminate run --unattended` | One firing by a scheduler (#404). It prints nothing when it ran, stops asking after `--questions` (50) or `--max-minutes` (10), posts what was answered and leaves one line in `ruminate-state.json` beside the pairing, which `mcm-hook status` shows. A problem (no server, judge settings, a judge that fails, the lock) is said once on stderr with its exit code; the same problem at the next firings is counted in the state line and exits 0, until a run gets through. Another run holding the lock is not a problem. The judge key is read from `MCM_RUMINATE_JUDGE_KEY_FILE` only, never from the environment. |
| `mcm-hook ruminate schedule --print\|--install\|--remove [--every 6h] [--judge local\|hosted\|none] [--questions N] [--max-minutes N] [--project P] [--os darwin\|linux\|cron\|windows]` | The entry this machine's own scheduler takes to fire `ruminate run --unattended`, with the real path of this program and no setting in it. `--print` writes nothing: a launchd plist on macOS, a systemd user service and timer on Linux (`--os cron` gives a crontab line), a Task Scheduler XML on Windows, each with the one command that turns it on and the one that turns it off. `--install` writes those files (`~/Library/LaunchAgents`, `~/.config/systemd/user`, or beside the pairing on Windows) and `ruminate-schedule.json`, the judge settings a firing reads, and starts nothing: launchd picks the file up at the next login, systemd and Task Scheduler wait for the printed command. Cron is print only. `--remove` deletes what `--install` wrote. A judge key that is only in the environment is refused: name a file in `MCM_RUMINATE_JUDGE_KEY_FILE`. `--every` is 1h, 2h, 3h, 4h, 6h, 8h, 12h or 24h. The defaults come from #440: a batch of ten questions holds the server about 0.2 s in two calls and the last pass 0.16 s, so a firing of 50 holds it a little over 1 s spread over minutes, four times a day, and 200 questions a day is more than a day's new entries need. |
| `mcm-hook ruminate report [--judge none\|local\|hosted] [--limit N] [--project P] [--days N] [--as-of DATE]` | The report of `mcm-engine ruminate report`, from the server. With a model, the server sends the pairs to ask and the client sends every answer back with the next call; nothing is kept on either side. |
| `mcm-hook ruminate survey`, `links [--settle]`, `recall [--pairs N]`, `undo --run ID` | Print what the server wrote for `ruminate_survey`, `ruminate_links`, `ruminate_recall` and `ruminate_undo`. `--json` on any command prints the server's object. |

- **The judge** is named by `MCM_RUMINATE_JUDGE_URL` and `MCM_RUMINATE_JUDGE_MODEL`, read
  the way `mcm-engine ruminate run` reads them. The request goes to that address only: a
  redirect is a failure, and a local judge is never reached through a proxy.
- **`local` is a rule about the address connected to, not the name.** The connection is
  made only to an address that is this machine (127.0.0.0/8, ::1), private (10/8,
  172.16/12, 192.168/16, fc00::/7) or link-local (169.254/16, fe80::/10). A name is looked
  up and each address it has is checked; one that is none of those is never dialled, and a
  name with no such address is refused. A name ending `.local` or `.lan` proves nothing.
  The check is made once before the server is asked for anything, so no entry text is
  fetched for a judge that is refused, and again each time a connection is made, to the
  address that was checked. `MCM_RUMINATE_JUDGE_LOCAL_HOSTS` is the one exception: a host
  named there is used as local whatever its address, and the run says so in one line. A
  host written as a number in another notation (`2130706433`, `0x7f000001`, `127.1`) is
  refused under every judge, since resolvers read those differently.
- **Extra request fields, the answering model and a structured answer.** Some servers need
  more in the request than the judge sends, such as a switch that turns thinking off, a
  `seed` or a `response_format`. `MCM_RUMINATE_JUDGE_BODY` is a JSON object that is merged
  into the request body, for example `{"chat_template_kwargs": {"enable_thinking": false}}`;
  a field it names replaces the judge's own `temperature` or `max_tokens`. It may not set
  `model`, `messages` or `stream` (in any letter case), and it must be an object of at most
  4096 bytes nested at most 64 deep: anything else stops the run, before any request, with
  the setting named and its text never printed. The body is never sent to the server and is
  printed nowhere; `schedule --print` shows only that it is set. The model that answered is
  read from the reply's `model` field, or from the reply header named by
  `MCM_RUMINATE_JUDGE_MODEL_HEADER` (letters, digits and hyphens) when the reply has it;
  the header wins. It is kept as text only, printable ASCII, at most 128 characters, and is
  never used to decide anything. It is sent with each answer and stored with each recorded
  answer and each fixes link that answer made (schema 32). When no model is named it is
  stored as nothing, never guessed. `ruminate links` lists the links by answering model,
  `ruminate report` names the models that answered its questions, and `mcm-hook status`
  says when a scheduled run's answering model differs from the last run's, once. A reply
  that is one JSON object whose `answer` or `verdict` is yes or no (any case) or true or
  false is read as that answer, so a `response_format` schema works; any other reply is
  read by its first word, as before. A reply with nothing in it is a failed answer, never a
  no: it is not stored and counts toward `MCM_RUMINATE_MAX_FAILURES`. A server older than
  this release ignores the model sent with an answer, and a client older than this release
  sends none.
- **The key** comes from `MCM_RUMINATE_JUDGE_KEY`, or from the first line of the file
  `MCM_RUMINATE_JUDGE_KEY_FILE` names. It is never an argument (an argument the command
  does not take is refused without being printed), and it is sent to the judge only. The
  file must be a regular file of yours that nobody else can read (`chmod 600`; on Windows
  an access list with only you on it), no larger than 4 KB; anything else stops the run.
- **A key does not cross the network in clear.** Over `http://` the key is sent to this
  machine only. For any other address, a LAN gateway included, the run stops before any
  request and names the three ways on: use `https://`, unset the key, or set
  `MCM_RUMINATE_JUDGE_KEY_PLAIN_HTTP=1` to send it anyway. `mcm-engine ruminate run` keeps
  the same rule.
- **Stopping and starting again.** A run can be stopped at any point and run again. The
  server keeps each answer as it is posted, so the next run is sent only what is left;
  answers the model gave that were not yet posted are asked again. Posting the same
  answers twice writes nothing the second time, so a post whose reply was lost is sent
  again (three attempts, 1 s then 2 s apart). On `SIGINT` or `SIGTERM` the answers in hand
  are posted before the program ends. `mcm-hook ruminate undo --run ID` takes back what a
  run wrote, with the id printed at its start.
- **Every wait has an end.** A call to the server waits `MCM_SERVER_TIMEOUT_S` (300); a
  question waits `MCM_RUMINATE_JUDGE_TIMEOUT` (120). A question the model fails is posted
  as failed and not asked twice in one run; after `MCM_RUMINATE_MAX_FAILURES` (3) in a row
  the run stops (the setting is held to 100 at most; the wait after a failure doubles from 1 s to 30 s and no further). An answer that is not yes or no is posted as unclear. An answer the server
  refuses, because an entry changed, is counted and not sent again.
- **One run a user.** The lock is a file in your own config directory, beside the pairing,
  held with an operating-system lock for as long as the run lives: a run that is killed
  frees it at once, and a live one never loses it. A second `run` ends at once with 6.
  With no config directory (no `HOME`) the run stops with 7; the lock is never kept in a
  shared directory and never opened through a link.

| Exit | Meaning |
|---|---|
| 0 | done |
| 1 | the server could not be reached, refused the call, or is older than the client |
| 2 | an argument the command does not take |
| 3 | the judge settings: no address or model, an address `local` refuses, a key file that cannot be read |
| 4 | the judge failed too many times in a row; what it answered is stored |
| 5 | stopped by a signal; what it answered is stored |
| 6 | another run of yours holds the lock |
| 7 | the lock could not be taken: no config directory, or its file could not be opened |

---

## The admin pages

The admin pages are an editable rules grid, with importance, scope, kind and category, and a
graph of the entries colored by importance and grouped by category. Reads go direct. A
change goes through the audited `set_rule_metadata` path. They need no outside service.

On the server's own machine, `mcm-engine admin` serves them on `127.0.0.1:8090`.

In the Compose example the admin UI is published on the server's own loopback only (`http://127.0.0.1:8090`): it
has no login. `mcm-engine admin --host` beyond loopback prints a warning in this release and
is refused with `MCM_PAIRED_ONLY=1`, as it will be in 6.0.0; on a machine of its own, start
it on 127.0.0.1 and reach it with `ssh -L 8090:127.0.0.1:8090 SERVER`. `mcm-engine status`
names an admin UI, or plain HTTP, that is open beyond the machine. Beyond loopback the admin
UI also needs the names people open it by, from `MCM_ALLOWED_HOSTS` and the host of
`MCM_PUBLIC_URL` (the same two settings as the server): a request whose `Host` is not one of
them is answered 421, and without any it does not start. A name matches on any port (`-p 9000:8090` and a reverse proxy work); an entry that carries a port, such as `kb.example:9000`, matches that port only. A write's `Origin` must equal its `Host` exactly.
A write is attributed to `MCM_ACTOR` (default `admin-ui`), never to a name in the request.
It does not defend against another program on the machine that runs the browser: that program
can open the same address.


From a paired client, the server serves the pages on the encrypted port to a client it has
marked for them. Pairing alone does not show them.

```sh
mcm-engine clients admin laptop        # on the server; --off takes it back, `clients list` shows it
mcm-hook admin                         # on that client; prints http://127.0.0.1:PORT/ and serves until stopped
```

`mcm-hook admin` listens on this machine's loopback only (`--port N` fixes the port, the
default lets the system choose) and passes the admin pages, and nothing else of the server,
over the paired link. The browser talks to 127.0.0.1; it holds no key, token or cookie. A
request that names another host, comes from another site, or changes a rule without the
page's own header is refused before anything is sent. Clearing the mark or revoking the
client ends access at its next request; stopping the command closes the address. Any
program of any user on the client machine can reach that address while the command runs,
as with `ssh -L`. A change made this way is logged under the client's name.

---

## Reference

### The native API (v1)

Every capability the MCP tools offer is also reachable as plain HTTP JSON, from the same
registration: a tool added to the server appears in both with no second definition (#424).
A program that is not an agent (a hook, a batch job, an admin script) can use it without
speaking MCP.

- `GET /api` lists the versions served. A path under a version the server does not serve
  is a `404` whose body names the ones it does. A change that breaks a client gets a new
  version; `v1` only gains capabilities and optional arguments.
- `GET /api/v1/capabilities` is the schema: `{"api": "v1", "instructions", "server":
  {"name"}, "capabilities": [{"name", "description", "arguments", "result"}]}`, where
  `arguments` is the JSON Schema of that capability's arguments and `result` the one of its
  result (`null` where it declares none), the same ones MCP clients are given, and
  `instructions` is the text the server gives an MCP client when a session starts.
- `POST /api/v1/call/NAME` with `Content-Type: application/json` and a JSON object of
  arguments runs it. The reply is always a JSON object: where the capability returns a
  JSON object, that object; otherwise `{"text": "..."}`, with a server nudge, when there is
  one, apart in `"nudge"`. The `Mcm-Result` header of the reply says which: `object` or
  `text`.
- Errors are JSON, `{"error": CODE, ...}`: `404 unknown_capability`, `422 bad_arguments`
  (`detail` lists each argument and what is wrong with it; an unknown argument is refused,
  not ignored, and values are never echoed), `403 refused` (the server will not run it now,
  for example a session blocked until it stores or searches), `500 failed` (the capability
  raised; `detail` is its message), `500 internal`, and `400 bad_json`, `400 bad_session`,
  `400 bad_request`, `405 method_not_allowed`, `413 too_large`, `415 bad_content_type`.
- Sessions: send `Mcm-Session: ID` (1 to 128 of letters, digits, `.`, `_`, `:`, `-`) and
  calls with the same id share the state one MCP session has: call counts, nudges, the
  checkpoint reminder. An id belongs to the token that sent it. A call with no id is its own
  session. The server keeps the newest `MCM_API_SESSIONS` ids and forgets the oldest.
- Auth and the `Host` check are the MCP endpoint's: the same bearer token when
  `MCM_AUTH_REQUIRED=true`, the same `421` for a host not allowed.

```sh
curl -s http://127.0.0.1:8080/api/v1/capabilities
curl -s -H 'Content-Type: application/json' -H 'Mcm-Session: admin-1' \
     -d '{"query": "port", "limit": 3}' http://127.0.0.1:8080/api/v1/call/search
```

### The MCP tool surface

61 tools. Names and signatures are stable.

**Search.** `search(query, scope="all"|"knowledge"|"negative"|"errors"|"rules", limit, project, include_archived)`

**Knowledge.** `add_knowledge` (findings/decisions; the same topic+kind again supersedes the earlier entry and records a `supersedes` relation to it) · `add_negative`
(anti-patterns) · `report_error` (log + auto-recall matching fixes) · `reinforce_knowledge`
(bump confidence) · `kb_recall` (recall a claim to quarantine) · `supersede_knowledge` (soft-expire
old to new finding) · `unsupersede_knowledge` (revive it)

**Rules.** `add_rule` (create a rule, optionally in a `project`; the same title again supersedes the earlier rule whatever its project; flags injection markers) · `read_rule` ·
`reinforce_rule` · `promote_to_rule` (DB entry to persistent rule) · `import_rules`
(bulk payload) · `sync_rules` (removed in #233; refuses and changes nothing) · `restore_rule` (un-archive) ·
`report_outcome` (did it work; any kind of entry via `entity_type`; a rule's author is not its judge) · `supersede_rule` (soft-expire old by new) ·
`find_duplicate_rules` · `find_conflicting_rules`

**Relationships.** `link_knowledge` (typed edges) · `unlink_knowledge` (retract one edge) ·
`get_related`

**Corpus audit.** `scroll_entries` (paged enumerate of one type) · `get_entry` (point-read
by id; the confirm-before-mutate guard) · `recall_entry` (move a flagged entry to quarantine; `chain=True` takes what it
superseded too) · `list_quarantine` (read recalled entries) · `mark_quarantine_filed`
(stamp the issue filed for one and erase its text) · `restore_entry` (undo a recall
that was not erased) · `recall_events` (read the recall audit trail) ·
`find_duplicate_entries` / `find_conflicting_entries` (dedup/conflict for
knowledge/negative/error). Postgres-backed tool: `recall_events`.

**Session and hygiene.** `session_start` (context + last handoff + token-ledger net +
efficiency retro) · `session_handoff` (snapshot for next session) · `session_summary` ·
`save_snapshot` (mid-session checkpoint) · `get_resume_context` · `consolidation_report`

**Rumination (#419).** The store side of `ruminate`, so the machine with the model needs no
database access. A call that is out of its slice of time for slow work (`MCM_RUMINATE_SLICE_MS`,
#440) replies `"working": {"stage", "done", "of"}` and has written nothing; send the same call
again, with the `run_id` it named, until a reply has no `working`. `mcm-hook ruminate` does. The tools: `ruminate_survey` · `ruminate_questions` (the next pairs a model should be
asked about: both refs, the system text, the user text, a digest of each entry and of the
question's wording; read-only, counter-neutral, at most `MCM_RUMINATE_QUESTIONS_BATCH` a
call) · `ruminate_answers` (a yes becomes a `fixes` link marked as inferred, a yes or no is
remembered; an answer whose entries or wording changed since it was asked, or that was never
open, is refused and counted; `unclear` and `failed` write no link, and an `unclear` is kept
so that the same run, named by `run_id` in `ruminate_questions`, is not sent the pair again) · `ruminate_marks` (the
no-model pass: shared file names and identifiers make a pair `related`; with a model judge
named it leaves the pairs still waiting for an answer) · `ruminate_links` (how the inferred
links fared; `settle=True` ends the stale ones) · `ruminate_undo` (remove one run's links) ·
`ruminate_recall` (does a search show the fixing note, with links and without) ·
`ruminate_report` (duplicates and dead weight; with a model judge the reply carries the
pairs to ask and the next call carries the answers; keeps nothing). A client
loops: questions, ask the model, answers, until no question is left, then marks. The server
names the run: leave `run_id` empty on the first call and pass back the one returned; a run
id of another judge is refused. `judge` is `none`, `local:MODEL` or `hosted:HOST:MODEL`.
Every tool answers in JSON; all but `ruminate_questions` carry a `text` field a client can
print as it is, and a refusal is `{"error", "detail"}`.
They write the same links as `mcm-engine ruminate run --store ... --write`, which stays for
a scratch copy or a SQLite file.

Several agents on one store: pass the same `workspace` label to `session_handoff`,
`save_snapshot`, `session_start` and `get_resume_context`, and each agent resumes from
its own handoff and checkpoint. Without it they see the newest for their principal.

An `unverified` claim may carry `due_at`, an ISO date or datetime: `{"claim": "tag rule#12",
"check": "git tag -l", "due_at": "2026-12-20"}`. Resume prints it and marks it overdue once
it has passed; a value that is not an ISO date or datetime is ignored and named in the reply.

**Session efficiency (diagnostic, not a target).** `record_session_metrics` (written by the
SessionEnd hook: real transcript token totals + hook-measured lines changed, churn, comment ratio and
fixations, keyed on the Claude Code session id) · `session_metrics_report` (read-only retro:
recent sessions with latest-vs-median context). These surface waste to reflect on; the engine
never auto-optimizes against them (Goodhart). The per-turn **fixation breaker** rides the
PreToolUse hook (advisory reframe after repeated same-file edits; `MCM_FIXATION_THRESHOLD`).

**Hygiene and decisions.** `list_rules` (every rule with its tiers, importance first) · `set_rule_metadata` (tune importance, scope, kind, category) · `unsupersede_rule` (revive a superseded rule) · `record_decision` (a decision with its scenario, reasoning and the entries it rests on) · `trace_chain` (follow links several hops, as an indented tree) · `sanitize_corpus` and `sanitize_knowledge` (re-split entries whose headline holds a serialized entry; dry run by default).

**Pinning.** `pin_item` / `unpin_item` (always loaded, never stale)

**KB-hygiene workflow.** The detectors surface, a human or agent decides, nothing
auto-acts:

```
find_duplicate_rules / find_conflicting_rules   ->   review   ->   supersede_rule(old, new)
```

### CLI subcommands

| Command | What it does |
|---------|--------------|
| `mcm-engine run` | Run the MCP server over **stdio** (the spawn flow). |
| `mcm-engine serve` | Run the **HTTP/SSE** daemon (`--host/--port/--transport/--allowed-host`). |
| `mcm-engine admin` | Serve the **admin tuning UI**: editable rules grid and structure graph (`--host/--port`). |
| `mcm-engine clients admin NAME` | Let a paired client see the admin pages through `mcm-hook admin` (`--off` clears it). |
| `mcm-engine init --project NAME` | Scaffold `mcm-engine.yaml` and `.claude/knowledge.db`. |
| `mcm-engine hook` | The PreToolUse enforcement hook (reads one event on stdin). |
| `mcm-engine session-start` | The SessionStart hook (prints resume context as `additionalContext`). |
| `mcm-engine session-end` | The SessionEnd hook (records per-session efficiency telemetry; always exits 0). |
| `mcm-engine pre-compact` | The PreCompact hook (checkpoints session state via `save_snapshot` before a compaction; always exits 0). |
| `mcm-engine migrate --from DSN --to DSN` | Copy every row between backends, IDs preserved. |
| `mcm-engine ingest SOURCE` | Import from an external corpus (e.g. a Markdown vault). |
| `mcm-engine ingest SOURCE --remote` | Sift a **local** codebase against a **remote** KB over MCP. Spans (not files) go to `sift_candidates`; no direct DB access. Add `--remote-loose` to also surface descriptive facts (architecture, "X does Y") that carry no normative marker. |
| `mcm-engine pair [--name NAME] [--ttl MINUTES] [--url URL]` | Print a single-use pairing string for one new client of the encrypted port (#438). It is a password until used; only its hash is stored |
| `mcm-engine clients list [--json]` / `clients revoke [--id] CLIENT` / `clients rename [--id] CLIENT NAME` | The paired clients by id, name, state, last seen and key pin; refuse one from its next request on; change what one is called (#438) |
| `mcm-engine status [--json] [--reset-counts]` | Where this installation stands, in plain words: which ports are up, whether the server's key survives a restart, how many clients are paired, how many requests came over the paired link and how many over plain HTTP from another machine (the old address), and the next step (#455). `--json` gives the same as fields, with `ready` and `next`. `--reset-counts` starts the counts again from now. Run it beside the server: `docker exec CONTAINER mcm-engine status` |
| `mcm-engine identity pin [--dir DIR]` / `identity replace --yes [--dir DIR]` | Print the pin of the server's key, which a client trusts the server by (#433); or put a new key in place, after which every client must be given the new pin. `pin` never makes a key: with none there it exits 1. |
| `mcm-engine consolidate --from DSN [--max-age-days N]` | Print the KB-hygiene report (cron-friendly). |
| `mcm-engine apply-rules FILE` | Read a JSON array of rule verdicts (add, refine, reinforce, reject) and commit them to the configured store. `-` reads stdin. `--actor`, `--source-repo`, `--source-ref` and `--source-commit` record where they came from. |
| `mcm-engine corpus-snapshot --out FILE` | Copy every entry of a running server into a local SQLite file, over MCP, with ids kept (`--page`, `--timeout`). For a rehearsal, with `corpus-census`. |
| `mcm-engine corpus-census DB` | Null rates, length percentiles and pollution rate per table and column of a snapshot, as JSON. |
| `mcm-engine corpus-verify-entries --store STORE` | The 4.0 cutover check: per-kind counts of the old tables and of `entries`, and every row that differs. Exit 1 on any difference. |
| `mcm-engine corpus-preflight --store STORE` | Rehearse the 5.0 start on a store in a transaction that is rolled back; exit 1 if the start would fail (see Upgrade). |
| `mcm-engine lessons-report [--events FILE] [--since DAYS] [--json]` | Count the hook's lesson events by outcome. |
| `mcm-engine mint-token --principal NAME` | Mint a bearer token (Postgres storage; HTTP auth). |
| `mcm-engine replay-eval TRANSCRIPT... [--kb]` | Replay transcripts through the retrieval-trigger policies and report weighted misses and false alarms. `--kb` labels each risky op by asking the configured store whether it held an entry for the op's topic before the op ran. Read-only. |
| `mcm-engine click-labels --out FILE` | Mine relevance labels from Claude Code transcripts: a `search` followed by `get_entry` on a hit it listed. |
| `mcm-engine knob-sweep --labels FILE` | Score each ranking weight (`MCM_SCORE_*`) and the search gate (`MCM_SEARCH_RANK_THRESHOLD`) against those labels on the configured store. Read-only: hit counts are not bumped. `--as-of DATE` for an old corpus copy. |
| `mcm-engine paired-eval --battery FILE --out DIR` | Live paired eval of the retrieval hooks. Runs each task under four hook arms (A none, B interval only, C gate and inject, D C plus failure recall) with headless `claude -p`, each run on its own copy of a Postgres store (`--kb-dsn`, `--kb-template`), grades the result with the task's check script, and reports success, regret, KB reads, turns and cost per arm, paired by task. `--max-total-usd` stops new runs at a spend cap; `--report-only` reads stored rows. A pilot battery is in `examples/paired-eval/pilot/`. A trap battery of 42 tasks is in `examples/paired-eval/traps/`: each task has a project fact the natural answer breaks, and a `seed` entry holding that fact, which the runner stores in every run's store before the client starts (so `--kb-template` can be an empty database). `--work-root DIR --clean-control` puts the work dirs outside any `CLAUDE.md` and refuses a run that is under one, so the control arm is not already told to search. The report lists each task's control failures; a trap fails at least 3 of 5, and `--min-traps N` exits 1 with fewer. The control run on record is in `examples/paired-eval/traps/control.json`: 13 traps. Measured: the control (KB attached, no hook, no instructions) passed 14 of the first 16 tasks on general know-how alone. On the 14 tasks built on project-only conventions it searched the KB unprompted and passed wherever the prompt showed a gap, 11 of 14, and failed where the prompt looked complete. The last 12 tasks are of that second kind: a fully specified request with a hidden rule on how such a file is written here. `--keep-sessions` lets Claude write the session transcript, which the Go hook's picture reads; without it arm P has no picture. |
| `mcm-engine hook-contract [--hook-cmd CMD]` | Run a hook executable against the recorded cases in `tests/hook_contract/cases/` and compare its output, exit code, state file, event log and server requests. With no `--hook-cmd` it checks this install's own hook. `--record` rewrites the expectations from what the hook does; `--only a,b` picks cases; `--json` for machines. Exit 1 on any difference. |
| `mcm-engine search-bench [QUERY...] [--n 3] [--repeat 5]` | Times one `search` call on the server's own tool path, split into the index query (`fts`), entry reads, outcome reads, counter reads, hit-count writes, related-rule reads, the tracker, scoring and rendering, and tool dispatch, with the number of store calls each part made (#385). Then times N searches one after another, at once through the tool limit of one, at once on plain threads with no limit (and says whether they found the same entries and whether any failed), and over HTTP as the hook sends a lookup: a new MCP session with its searches sent together. It bumps hit counts as a real search does, so point it at a copy: `--kb-dsn DSN --kb-template NAME` copies a Postgres database for the run and drops the copy. Without those it uses the configured store. `--limit` (default 8, what the hook asks for), `--no-http`, `--json`. |
| `mcm-engine hook-outcomes PATH... [--out FILE]` | Read Claude Code transcripts (files or directories) and label what the agent did after each hook message: a gate nag is `complied` or `ignored`, a lesson is `fetched`, `call_failed` or `ran_ok`, a deny is `changed` or `denied_again`, an ask is `approved` or `rejected`, recall is `fetched`, `not_fetched` or `empty`. An ask for an unstored fix and a subagent hand-over are `stored`, `reported`, `not_stored` or `no_followup`, by the asked agent's next five calls, listed per place asked (tool call, stop, subagent stop); a directory also reads these from subagent files. A store in that window counts whether or not it is about that fix. Also counts hook timeouts and crashes. `--out` writes one JSON row per message; `--min-coverage 0.9` exits 1 when fewer than 90% could be labelled. No model, no store. |
| `mcm-engine hook-picture` | Checks the Go hook's session picture against hand labels. The hook's `picture` command reads a Claude Code transcript from where it last stopped and keeps, per session, the current user ask, the phase (explore, edit, debug, verify, wrap-up), failures still open, files and commands in play and KB entries already seen, in `<project>/.claude/mcm-picture/<session>.json`. `--sample N --out FILE TRANSCRIPT...` writes N points per transcript, each with the recent actions as text, for a person to label with `phase` and `failing`. `--labels FILE --hook-cmd BIN` scores the hook on them; `--min-phase` and `--min-failing` exit 1 under a floor. |
| `mcm-engine hook-prepared TRANSCRIPT... --hook-cmd BIN --kb-url URL` | Replays real transcripts against the Go hook's prepared candidates (#297): at each store search that found something, were the first `--top` entries that query finds already in the candidates prepared where the hook last ran. Prints the share, and the share with another point's candidates as the chance floor. `--sample N` takes at most N points per transcript; `--kb-dsn DSN --kb-template NAME` serves a scratch copy of a Postgres database instead of `--kb-url`; `--battery FILE` plants a paired-eval battery's seeds and counts the tasks whose prompt alone brings the seed in; with `--answers FILE` (`examples/paired-eval/traps/natural-answers.json`) it offers the hook a write of each task's answer and counts the seeds shown, the other entries shown, and what is shown with the seed held back (#298); `--rounds N` replays the last N hook firings before each point through the hook's own planner, each with its call, so the cap on queries per lookup is in force (`--ask-max N` overrides it, 0 lifts it; exit 2 without `--rounds`), and prints queries asked, waiting and round trips per lookup; `--min-recall X` exits 1 under X |
| `mcm-engine hook-query-yield [EVENTS...] [--transcripts PATH...]` | Reads the Go hook's `prepare` rows in the events log (#353) and prints, per lookup query, per shape of query (number, path, identifier, word, phrase, other) and per source: lookups that listed it, lookups that sent it, entries it returned, and how many of those the hook then admitted in that session. With `--transcripts` also the entries shown, opened after being shown, and fetched by the agent. Prints time and query count per lookup. Rows logged before the row carried `fresh`, `counts` and `found` give the sent columns only. A lookup after a tool call asks at most four one-term queries (a prompt's lookup asks all); the `deferred` column counts the ones left for a later lookup, a dash on rows from before the cap. Words come from what a command runs (not here-document bodies, quoted arguments or `-c` scripts; a grep pattern counts), and never from files under `tmp`, `temp`, `scratch`, `scratchpad` or `tool-results` below the project, task output outside one, or files named by an id. `--top N`, `--json`. Exit 2 when a file cannot be read. |
| `mcm-engine cognition scan [--all] [--store DSN] [--project P] [--json]` | A manual look at the unprompted candidates (#301): facts the store can show without any prompt, command or query. Four producers: a decision whose basis was replaced or expired, an open item that is still open in a later checkpoint or in the next handoff or is past its `due_at`, two live entries joined by a `contradicts` edge, and a rotating walk that needs a second concrete reason before it reports. Prints counts, reasons for silence and safe references; writes nothing and bumps no counter. `--all` follows the cursor through the whole store. The same scan is the read-only tool `cognition_candidates`, which takes no foreground text. The Go hook delivers them when `MCM_COGNITION=live` (see below). |
| `mcm-engine cognition status`, `cognition report`, `cognition feedback`, `cognition clean` | Operator tools for unprompted observations (#301), all local. `status [--cwd DIR]` says whether the project is wired, the mode, the project name a scan sends, the KB host, the last scan and notice, the budget left and the latest reason for silence; it prints no secret and writes nothing. `report [--since 7d] [--producer P] [--json]` reads the hook's events: prompts seen, eligible and skipped by reason, scans by status, notices per 100 prompts and per session, scan time, bytes emitted, feedback; a rate over nothing prints "unavailable". `feedback NOTICE_ID helpful\|irrelevant\|disruptive\|wrong\|stale\|dismissed` records a label; `dismissed` also stops the hook repeating that fact. `clean [--yes]` previews, then removes the local cognition files and events. `hook-outcomes` labels each observation `opened`, `not_opened` or `unknown` by whether its entries were fetched in the next five calls. |
| `mcm-engine hook-fixes TRANSCRIPT... --hook-cmd BIN` | Replays real transcripts through the Go hook and lists the fixes it sees (#299): a check that failed, a change, then the same check passing. Prints how many were stored within reach and how many had the error reported first. `--sample N --windows M --out FILE` writes detections and plain stretches of transcript for a reader to label; `--labels FILE` scores the hook against those labels, and `--min-recall` / `--max-false` exit 1 when it falls short. |
| `mcm-engine hook-build [--out DIR] [--host-only]` | Cross-compile the Go hook in `hook/` to `mcm-hook-<os>-<arch>` for Linux, macOS and Windows on amd64 and arm64, and write `SHA256SUMS`. Needs Go. CI runs it on every push and attaches the files to the release on a `v*` tag. |
| `mcm-engine hook-bench [--hook-cmd CMD \| --dist DIR]` | Time all six hook commands with no server, with a start-only line for comparison. `--link` instead starts a server, pairs the hook with it and times one event that asks the server, over the MCP address and over the pairing, a new process each run, with the requests each took (#445). `--budget-ms N` exits 1 when a command's p95 is over N. With neither option it times this install's Python hook. |
| `mcm-engine ruminate survey --store STORE [--project P] [--json]` | Counts, and nothing from an entry's text (#404): live entries with no relation, and problems (errors, negatives) with no answer of their own and no `fixes` relation, and how many of those have a later entry on their shortlist. Reads only, and changes no hit counter |
| `mcm-engine ruminate shortlist KIND#ID --store STORE [--json]` | The entries one entry may be tied to, strongest first, with the marks they share: file names, identifiers, issue numbers and rare words. No model. A mark found in too many entries ties nothing, and an issue number alone ties nothing |
| `mcm-engine ruminate run --store STORE --judge none\|local\|hosted [--limit N] [--write] [--json]` | Reads each entry with its shortlist, open problems first, and prints the ties found, each with the judge's name and a digest of both entries' text. Writes no relation unless `--write` is given (#404). For an open problem and a note, the model is asked one question, as data and with no tools: does the note record the cause or the fix of this exact problem, YES or NO. A yes is a `fixes` finding; any other answer is counted as unclear and ties nothing. A pair the model gave no YES or NO on, or failed on, is left as it was and asked again by the next run; the shared-marks rule does not decide it (#419). An unclear answer is recorded as such. A pair that shares two file names or identifiers is `related`, with no model. `local` (the default) and `hosted` ask a model through `MCM_RUMINATE_JUDGE_*`; `none` asks nothing. Exit 1 when the judge kept failing, 2 on a setting it cannot use. With `--write` each tie is stored as a relation with a record of who made it (`ruminator:marks` or `ruminator:local:MODEL`), a run id, and the digests; the run id is printed. A pair the ruminator linked before is not read again, so a link someone removed stays removed. Needs a store at schema 27. A writing run also records what the judge answered. A later run takes a no from that record and does not ask again, unless either entry's text, the judge or the wording of the question changed; a yes, an unclear answer and a failure are always asked afresh. `--limit` counts the entries that had something new to judge or find, so repeated limited runs move through the store |
| `mcm-engine ruminate sample --store STORE --n N --seed S --out FILE` | Writes pairs to label by hand, as JSON lines of `source`, `target`, `label`: for open problems in a seeded order, the first candidate and one other. Set each label to `fixes`, `related` or `none` |
| `mcm-engine ruminate eval --store STORE --labels FILE --judge none\|local\|hosted [--json]` | Scores a judge on the labelled pairs: how many it tied, how many of those the label ties too, how many labelled ties it found, how often the relation agrees, and how often a `fixes` is labelled `fixes`. A judge failure is not scored as a no. Writes nothing |
| `mcm-engine ruminate links --store STORE [--settle] [--json]` | Counts how the ruminator's links have fared, in all and by maker and run: standing, stale (an entry's text changed, or the entry was superseded or deleted), or removed by someone (the relation was unlinked; the removal is recorded when it happens). `--settle` ends the stale ones: the relation is deleted and its record says why, so the pair can be judged again |
| `mcm-engine ruminate undo --store STORE --run ID [--json]` | Removes every link one run made, and nothing else |
| `mcm-engine ruminate recall --store STORE [--labels FILE] [--json]` | Measures what following links adds: for each problem with an inferred `fixes` link (or each `fixes` pair in a labelled file), searches the problem's own two rarest words and counts how often the fixing note is shown, with inferred links followed and without. Moves no hit counter |
| `mcm-engine ruminate wait --url http://127.0.0.1:PORT [--batch 5,10,20] [--repeat N] [--query Q] [--first report\|questions] [--alone] [--agents N --seconds S --think MS] [--json]` | Times each rumination call through a running server and a search sent 20 ms after it started (#440): how long the call holds the server, how many pieces it came in, and how long the search waits. The first call (start the server fresh) is timed with one agent searching back to back beside it, or with `--alone` nothing beside it, so a piece's time is what it held the server. `--agents N` adds N agents searching back to back for S seconds, alone and then beside a run whose client takes MS over each batch as a model would. The answers it posts are all `failed`, which the server does not keep, and the links of its no-model pass are undone. |
| `mcm-engine ruminate report --store STORE [--judge none\|local\|hosted] [--limit N] [--days N] [--as-of DATE] [--fetched FILE] [--labels FILE] [--json]` | Proposes, and changes nothing (#418). Duplicates: pairs of one kind from the shortlists that `dedup` calls near-duplicates, or that a judge reads as the same note (one yes/no question a pair, `--limit` bounds the questions; a failed call is counted as not read, never as a no). Dead weight: live entries older than `--days` that were never hit or not since, never reinforced, not pinned and in no relation. `--fetched` takes the file `click-labels` writes, counts the dead weight a session opened and leaves it out. `--labels` scores the duplicate call on pairs labelled `duplicate` or `distinct`, which `ruminate sample --of duplicates` writes |
| `mcm-engine hook-marketplace [--version X] [--out FILE]` | Write the plugin marketplace file this repository serves (`.claude-plugin/marketplace.json`): one entry per platform, each the zip attached to the release for `X` (default: this package's version) (#304) |
| `mcm-engine install-hook [--version X] [--dir DIR]` | Download `mcm-hook` for this machine from the release for `X` (default: this package's version), check it against `SHA256SUMS`, install it to `DIR` (default `~/.local/bin`) and print the `settings.json` hooks block that uses it: prepared mode, unless `--plain` is given. `--from-dir` installs from a `hook-build` directory. |

**Nightly hygiene (cron / k8s CronJob):**

```bash
mcm-engine consolidate    --from "$DSN"                 # merge/conflict/stale candidates
```

### Configuration

`mcm-engine.yaml` in the project root. Minimal (embedded SQLite everywhere):

```yaml
project_name: myproject
db_path: .claude/knowledge.db
plugins: []
nudges:
  store_reminder_turns: 10
  checkpoint_turns: 25
  mandatory_stop_turns: 50
```

**Backends: four independent axes.** Add a `backends:` block to swap any axis:

```yaml
backends:
  storage: postgres
  counters: redis
  search: opensearch
  session: embedded
  storage_options: { dsn: postgresql://user:pass@host:5432/db }
  counters_options: { url: redis://host:6379/0, namespace: "mcm:myproject:" }
  search_options:   { url: http://host:9200, index_prefix: "mcm-myproject-" }
```

**Postgres search: `query_mode` (default `strict`).** With `backends.search:
postgres`, set `search_options.query_mode: natural` to make search forgiving of
natural-language, sentence-style queries: it tries the strict AND-match first
and, only when that returns nothing, retries OR-ranked (best-matching rows
first) so a phrase like "how does the token portal authenticate to entra"
returns its best rows instead of nothing. `strict` (the default) keeps today's
every-term-must-match behavior. Precise queries are never loosened, so turning it
on can only add results. Postgres-only; SQLite always uses strict FTS5.

```yaml
backends:
  search: postgres
  search_options: { dsn: postgresql://user:pass@host/db, query_mode: natural }
```

Maturity: SQLite and Postgres (storage/counters/search) and Redis counters are
production-ready. OpenSearch search is reference and contract-only: its current sync model
re-indexes on every query (O(N)), so it is not suitable for production query loads.

**Env-var overrides** (for containers; YAML wins on explicit conflict):

| Variable | Effect |
|----------|--------|
| `MCM_PROJECT_NAME` | project name |
| `MCM_DB_PATH` | db path |
| `MCM_SOURCE_OF_TRUTH` | legacy; only `database` is accepted. The files mode was removed (#233) and any other value refuses to start |
| `MCM_BACKENDS_{STORAGE,COUNTERS,SEARCH,SESSION}` | per-axis adapter |
| `MCM_POSTGRES_DSN` / `MCM_REDIS_URL` / `MCM_OPENSEARCH_URL` | adapter connection |
| `MCM_SEARCH_QUERY_MODE` | Postgres search: `strict` (default) or `natural` (forgiving phrase search) |
| `MCM_ALLOWED_HOSTS` / `MCM_DNS_REBINDING_PROTECTION` | daemon host allow-list / guard toggle |
| `MCM_AUTH_REQUIRED` | require a bearer token on the HTTP transport |
| `MCM_ACTOR` | actor recorded on writes (provenance; an author is not its own judge) |
| `MCM_TRUST_WEIGHTS` / `MCM_TRUST_DEFAULT` | graded actor-to-weight map / default weight |
| `MCM_AMBIENT_RECALL` | enable opt-in ambient recall in the hook |
| `MCM_LESSONS` / `MCM_LESSONS_BUDGET_S` | `0` turns off hook lesson injection / its retrieval budget (default 0.6 s) |
| `MCM_SERVER_NAME` / `MCM_SERVER_INSTRUCTIONS` / `MCM_CONFIG` / `MCM_LOG_PATH` | server identity / config path / log |
| `MCM_HOST` / `MCM_PORT` / `MCM_TRANSPORT` | container bind address, port and transport (read by the image's start command) |
| `MCM_METRICS_ENABLED` | `1` turns the metrics endpoint on (YAML `metrics.enabled` wins) |
| `MCM_ADMIN_HOST` / `MCM_ADMIN_PORT` | bind of `mcm-engine admin` (default `127.0.0.1:8090`); a host beyond loopback is refused with `MCM_PAIRED_ONLY=1`. `status` looks for the admin UI on `MCM_ADMIN_PORT` |
| `MCM_MCP_URL` / `MCM_MCP_TOKEN` | MCP endpoint and bearer token the hooks, `ingest --remote` and the scripts call |
| `MCM_SERVER_URL` / `MCM_SERVER_PIN` | `mcm-hook mcp`: the server's address (`https://host:8443`, or `http://127.0.0.1:8080` for a server on this machine) and the pin of its key. Read before the settings file |
| `MCM_SERVER_FILE` | `mcm-hook` (`mcp`, `pair`, `status`, `unpair` and the hook's own calls): the settings file to read and write in place of `mcm-hook/server.json` under the user's configuration directory |
| `MCM_SERVER_TIMEOUT_S` | `mcm-hook mcp`: seconds one call may wait for the server (300) |
| `MCM_PAIRED_ONLY` | one setting, read by the server and by `mcm-hook`: `1` refuses plain HTTP beyond this machine, `0` allows it. Unset it is `0` in 5.x and `1` from 6.0.0. On the server, `serve` then does not start with plain HTTP bound beyond loopback and names the fix (`--plain-host 127.0.0.1`); on a client, the hook does not call an `http://` address on another machine (`MCM_MCP_URL` or a `url` in `.mcp.json`) and says how to pair. Loopback and paired clients are not affected. A value that is neither is refused |
| `MCM_PLAIN_HOST` | `serve --plain-host`: where plain HTTP binds when that is not `--host`. `127.0.0.1` keeps health checks on this machine while the encrypted port listens on `--host` |
| `MCM_RULES_DIR` | rules tree `scripts/import_rules.py` reads (default `~/projects/rules`) |
| `MCM_COVERAGE_GATE` | `0` turns off the hook's look-first gate on consequential operations |
| `MCM_PREPARED` | Go hook only. `1` (or the word `prepared` before the command, as in `mcm-hook prepared hook`) makes `PreToolUse` and `UserPromptSubmit` read the candidates file that `mcm-hook prepare` wrote and make no network call. `install-hook` writes that word and the plugin runs prepared unless this is `0`, `off`, `no` or `false`; a hook wired without the word stays plain (#396) |
| `MCM_COUNT_NAG` | `1` restores the hook's count nag: a note after 8 built-in calls with no KB read, a reminder every 8 more. Off by default since #295 |
| `MCM_RULES_FILE` | Go hook only. A JSON file of hook rows read after the embedded table and `<project>/.claude/mcm-rules.json`; a row with a known `id` replaces it, `{"id": ..., "off": true}` removes it. See `examples/hook-rules/house-rules.json`. A missing or unparsable file is ignored |
| `MCM_KB_RULES` | Go hook only. `0` turns off hook rows from the knowledge base: `list_triggers` is not fetched and `<project>/.claude/mcm-rules.cache.json` is not read. Default on. |
| `MCM_WORK_STATE` | Go hook only. Session start, and the start after a compaction, show what is claimed and what is ready in the project's `.beads/issues.jsonl` (the file `br` keeps current, and `bd` writes with `export.auto`): claimed items, the first three ready by priority, counts of the rest, and the file's age. The hook reads the file itself and never runs the tracker. When no tracker is above the directory the session started in, it shows the one the session's calls last ran in (remembered from each call's directory and file path) and says so, with one line for each of up to two others. Ready follows `br`: open, not deferred, nothing blocking it still open, no open child. With no tracker file nothing is shown and nothing is logged. On by default; `0`, `off`, `no` or `false` turns it off (#356) |
| `MCM_COGNITION` | Go hook only, prepared mode only. `live` turns on unprompted observations (#301): the background `mcm-hook prepare` asks `cognition_candidates` at most once per 15 minutes per project, and `mcm-hook prepared user-prompt-submit` may add one `[MCM observation ...]` line at a quiet prompt. Unset or `off` is off; any other value is off and logged once per session. Default off. |
| `MCM_COGNITION_PROJECT` | Go hook only. The project name sent with a `cognition_candidates` scan. Default: the name of the project root directory (the one holding `.git` or `.claude`), cut to 128 bytes. Set it when entries are stored under another project name. |
| `MCM_FEEDBACK` | Go hook only. `shadow` or `live` turns on per-entry usefulness (#303): the background `mcm-hook prepare` counts in `<project>/.claude/mcm-usefulness.json` how often each lesson entry was shown and how often it was then fetched; `live` weighs lesson ranking by it and holds back an entry shown 5 times with no fetch, `shadow` only logs what would change. Default off. |
| `MCM_FIXATION_THRESHOLD` | same-file edits before the hook's fixation advisory |
| `MCM_INJECT_MAX_BYTES` | cap on what the prompt hook injects (default 2048, `0` = no cap) |
| `MCM_SNIPPET_MAX` / `MCM_INLINE_FIELD_MAX` / `MCM_HEADLINE_MAX` | search output caps in characters: match snippet (160), inline Why/Fix field (320), summary headline (300); `0` = no cap |
| `MCM_NEG_ERR_SUMMARY_CAP` | negative and error hits shown per all-scope summary search (default 3) |
| `MCM_SEARCH_LINKED_CAP` | `search` and `report_error` follow relations one hop from each hit and append the linked entries, of any kind, after the hits. A link made by hand shows as `[answers ERROR #n]` or `[related]`; one the ruminator inferred shows as `[may answer ERROR #n]` or `[may be related]`. The default is 3: the most inferred links one kind's hits bring along, answers first; 0 shows none. Links made by hand are bounded by the search's own limit (#404) |
| `MCM_REPORT_ERROR_BUDGET` | byte budget for the matches `report_error` returns (default 3500, `0` = no budget) |
| `MCM_TLS_PORT` / `MCM_IDENTITY_DIR` | the encrypted port `serve` listens on (8443; `0` = off) and the directory that holds the server's key (`~/.mcm-engine/identity`; `/home/mcm/identity` in the image) |
| `MCM_PUBLIC_URL` / `MCM_CLIENT_CERT_DAYS` | the address `mcm-engine pair` puts in a pairing string when `--url` is not given (`https://host:port`; default a guess from this machine's network), and how long a paired client's certificate lasts (3650 days; the client registry, not the certificate, decides who is served) |
| `MCM_STOP_GRACE` | seconds `mcm-engine serve` may take to stop after SIGTERM or Ctrl-C, in all (8, so it ends by itself inside the 10 seconds `docker stop` allows before it kills; Kubernetes allows 30). A request already being handled is answered first; an idle connection, a reply still streaming and a request that has not finished by then are cut, and the log says how many. With both listeners each gets half, the encrypted one first. Raise it together with the container's stop period, never past it |
| `MCM_REVOKE_CHECK` | seconds between looks at the client registry while a paired client has a reply open (5, never under 0.2). A revoked client's open stream ends within this long. It costs one registry read a round for the whole server, however many streams are open, and none when no reply is open (#442) |
| `MCM_TLS_CERT_DAYS` / `MCM_TLS_RENEW_DAYS` / `MCM_TLS_RENEW_CHECK` | how long a certificate the server makes for itself lasts (90 days), how long before its end it is remade (30 days), and how often a running server looks (3600 seconds) |
| `MCM_API_SESSIONS` / `MCM_API_BODY_MAX` | the native API: how many named sessions the server remembers (1024), and the largest request body in bytes (8388608) |
| `MCM_SIFT_MAX_SPANS` / `MCM_EXPORT_PAGE_MAX` / `MCM_SCROLL_PAGE_MAX` | per-call caps for `sift_candidates` (25), `export_rules` (200), `scroll_entries` (100) |
| `MCM_SEARCH_RANK_THRESHOLD` / `MCM_SEARCH_STALE_DAYS` / `MCM_SEARCH_EXPIRED_PENALTY` | search cut-off score (1.0), days until a hit is tagged stale (90), rank factor for expired entries (0.1) |
| `MCM_SCORE_*` | ranking weights and saturations, unvalidated guesses kept sweepable: `W_RELEVANCE` 2.0, `W_HIT` 0.1, `W_REINFORCEMENT` 0.3, `W_CORRECTNESS` 0.5, `W_RECENCY` 0.3, `W_IMPORTANCE` 0.5, `W_SCOPE` 0.1, `PINNED_WEIGHT` 2.0, `HIT_SATURATION` 10, `REINFORCEMENT_SATURATION` 3, `CORRECTNESS_SCALE` 2, `RECENCY_WINDOW_DAYS` 30, `RECENCY_MAX_BONUS` 1 |
| `MCM_RUMINATE_*` | the model-free shortlist of `ruminate` (#404): `PER_ANCHOR` 20 candidates kept per entry; a file name, identifier or issue number counts as rare in at most `RARE_STRONG` 12 entries or `RARE_STRONG_SHARE` 0.01 of the store, a plain word in at most `RARE_WORD` 3 or `RARE_WORD_SHARE` 0.005; `MIN_WORDS` 3 shared rare words tie two entries that share nothing stronger |
| `MCM_RUMINATE_JUDGE_URL` / `MCM_RUMINATE_JUDGE_MODEL` / `MCM_RUMINATE_JUDGE_KEY` | the model `ruminate run` and `ruminate eval` ask under `--judge local` or `--judge hosted`: the base of an OpenAI-style chat endpoint, the model name, and an optional bearer key. `MCM_RUMINATE_JUDGE_LOCAL_HOSTS` is a comma list of hosts to use as local whatever their address. `MCM_RUMINATE_JUDGE_KEY_PLAIN_HTTP=1` allows a key over plain HTTP to another machine. `MCM_RUMINATE_JUDGE_TIMEOUT` 120 seconds, `MCM_RUMINATE_JUDGE_MAX_TOKENS` 16 (the answer is one word). What `local` means, and how the key is kept, is under [Rumination](#rumination) |
| `MCM_RUMINATE_ANCHOR_CHARS` / `MCM_RUMINATE_CANDIDATE_CHARS` / `MCM_RUMINATE_PACKET_CANDIDATES` | what the judge is shown: 2000 characters of the problem and 800 of the note, each cut around what the two share, for at most 8 candidates per entry in one run; only a question to the model counts toward the 8: a pair the judge already said no to does not, so later runs reach the rest of the shortlist (#421), and the shared file name and identifier rule reads the whole shortlist (#426). A pair still waiting for the model is never linked by that rule |
| `MCM_RUMINATE_MAX_FAILURES` / `MCM_RUMINATE_NONE_STRONG` / `MCM_RUMINATE_RELATED_MAX` | a run stops after 3 judge failures in a row; two shared file names or identifiers make a pair `related` under every judge; an entry gets at most 5 `related` links from shared marks, so reruns do not pile them up |
| `MCM_RUMINATE_QUESTIONS_BATCH` / `MCM_RUMINATE_QUESTIONS_MAX` / `MCM_RUMINATE_QUESTIONS_BYTES` | server only, the `ruminate_questions` tool (#419): 20 questions a call when the client names no limit, never more than 50 (also the most answers `ruminate_answers` takes), and no more than 65536 bytes of question text a call, one question always allowed |
| `MCM_RUMINATE_SLICE_MS` | server only (#440): how long one `ruminate_questions`, `ruminate_answers`, `ruminate_marks` or `ruminate_report` call goes on starting slow work (the shortlists, the report's signatures) before it replies `"working"` and the client sends the same call again. Default 100; a call always does one piece; 0 means no slice, the whole call in one go. Shortlists started over three times running, because entries changed each time, are built in one go so they cannot be put off for ever. What is built is kept, so only the first calls after a start, or after many entries changed, come in pieces. Reading the entries is on top of the slice: at 2,188 entries a call holds the server about 250 ms at most |
| `MCM_RUMINATE_JUDGE_BODY` / `MCM_RUMINATE_JUDGE_MODEL_HEADER` | the judge's request and reply (#491), read by `mcm-engine ruminate` and `mcm-hook ruminate` alike: a JSON object of extra top-level request fields, at most 4096 bytes, never `model`, `messages` or `stream`; and the name of a reply header that carries the model that answered, which wins over the reply's `model` field. A bad value stops the run before any request |
| `MCM_RUMINATE_JUDGE_KEY_FILE` / `MCM_RUMINATE_BATCH` | `mcm-hook ruminate` only: a file whose first line is the judge key, used when `MCM_RUMINATE_JUDGE_KEY` is empty; and how many questions a round fetches (10, the server allows up to `MCM_RUMINATE_QUESTIONS_MAX`) |
| `MCM_RUMINATE_DEAD_DAYS` | `ruminate report` proposes an entry as dead weight when it is older than this many days and unused for as long (90) |
| `MCM_DEDUP_*` | duplicate detection: `TOPIC_THRESHOLD` 0.5, `BODY_THRESHOLD` 0.4, `SUBSUME_THRESHOLD` 0.8, `MIN_ENTROPY` 1.5 |
| `MCM_RULESIFT_*` | ingest sifting: `KNOWN_THRESHOLD` 0.9, `NOVEL_THRESHOLD` 0.5, `MIN_TOKENS` 3, `MIN_SUBSTANCE_TOKENS` 6 |

### Plugins

Extend with domain tables and tools that pass the shared conformance suite:

```python
from mcm_engine import MCMPlugin, SearchScope

class MyPlugin(MCMPlugin):
    name = "my-plugin"
    def get_schema_sql(self): return "CREATE TABLE IF NOT EXISTS my_data (...)"
    def register_tools(self, server):
        @server.mcp.tool()
        def my_tool(): ...
    def get_search_scopes(self): return [SearchScope(name="my_data", ...)]
```

Register via entry point or `plugins:` in config. Plugins use embedded SQLite for their
own tables. Third-party adapters subclass `StorageConformance` / `CounterConformance` /
`SearchConformance` / `SessionConformance` from `mcm_engine.testing.conformance`.

---

## Upgrade

### From 5.4.0 to the paired link

5.4.0 served clients over plain HTTP at `http://HOST:8080/mcp`. This release adds an
encrypted port that clients are paired with once, and the old address keeps working beside
it until you have moved every client. 6.0.0 stops serving plain HTTP to other machines.
Do the steps in order; after each one a status command says whether it took and what
comes next. Nothing here needs a certificate, a domain name or another service.

These are the commands for the Compose example, run from `examples/` in your clone. With
another setup the same three things are needed on the server: a volume at
`/home/mcm/identity`, port 8443 published, and `MCM_PUBLIC_URL` set to the address clients
use. The Helm chart does all three (`mcm.publicUrl` for the last).

**1. Back up the database.**

<!-- steps: upgrade-backup -->
```sh
docker compose exec -T postgres pg_dump -U mcm -d mcm -Fc > before-paired-link.dump
```

**2. Update the server and keep the old address open.** Update the clone (`git pull`), add
`MCM_PUBLIC_URL=https://HOST:8443` to `.env` with the name or address clients reach this
machine by, then:

<!-- steps: upgrade-server -->
```sh
docker compose -f docker-compose.yml -f docker-compose.old-address.yml up -d --wait
docker compose exec mcm-engine mcm-engine status
```

The store is brought to the new schema at start. Every client keeps working at the old
address. `status` shows both ports up, the key on a volume, no paired clients yet, and
counts each request that arrives at the old address.

**3. Move each client.** On each client machine, install the new `mcm-hook`
(the `curl` lines under [Quick start](#quick-start), or `mcm-engine install-hook`, or
update the plugin), then pair it:

<!-- steps: upgrade-pair -->
```sh
docker compose exec -T mcm-engine mcm-engine pair --name laptop | mcm-hook pair
mcm-hook status
```

As in the quick start, on another machine run the part before the bar on the server and
paste the line into `mcm-hook pair` on the client. From this moment the hook's own calls
use the pairing. Then change the agent's `.mcp.json`: take out the entry with the `url`
and put in `{"mcpServers": {"mcm-engine": {"command": "mcm-hook", "args": ["mcp"]}}}`.
`mcm-hook status` tells you when a `url` entry is still there, and ends with `Next step:
nothing` when the machine is done. Start a new agent session.

**4. See that nothing uses the old address.** Start the count again, use the clients for
a day, and look:

<!-- steps: upgrade-count -->
```sh
docker compose exec mcm-engine mcm-engine status --reset-counts
docker compose exec mcm-engine mcm-engine status
```

`Old address ...: not used since ...` means every client has moved. A number there means
one has not: pair it (step 3) and count again. Until a day has passed since the
count began, `status` says to wait: a client that was switched off has not been seen.

**5. Close the old address.** Start without the second file:

<!-- steps: upgrade-close -->
```sh
docker compose up -d --wait
docker compose exec mcm-engine mcm-engine status
```

Plain HTTP now stays inside the container, for its health check. `status` ends with
`Next step: nothing. ... ready for 6.0.0.`

**6. Optional: run as 6.0.0 will.** `MCM_PAIRED_ONLY=1` makes the server refuse to start
with plain HTTP open beyond the container, and makes `mcm-hook` refuse an `http://` address
on another machine. It covers every listener: with it on, the admin UI's container does not
start either, because inside a container it has to listen beyond loopback to be published at
all, and it has no login. So this step leaves that container out; the admin pages are then
reached from a paired client with [`mcm-hook admin`](#the-admin-pages):

<!-- steps: upgrade-try-6 -->
```sh
MCM_PAIRED_ONLY=1 docker compose up -d --wait --scale mcm-admin=0
docker compose exec mcm-engine mcm-engine status
```

**The way back.** Each step undoes on its own. A client: `mcm-hook unpair`, and put the
`url` entry back in `.mcp.json`. The old address: start with both files again, as in
step 2. The release itself: 5.4.0 runs on the store this release migrated, so name its
image and start with both files; the paired clients are kept in the store for when you
come forward again, and the backup from step 1 is there if you want the store as it was.

<!-- steps: back-client -->
```sh
mcm-hook unpair
```

<!-- steps: back-server -->
```sh
ENGINE_IMAGE=ghcr.io/unxmaal/mcm-engine:5.4.0 docker compose -f docker-compose.yml -f docker-compose.old-address.yml up -d --wait
```

What the server counts: one number for each of three paths (the paired link, plain HTTP
from another machine, plain HTTP from the server's own machine), the time of the last
request on each, and when counting began. Health checks are left out. It is kept in the
store, table `link_use`, so several replicas add to one count. No address, no client name
and nothing a client sent is recorded. `mcm-engine status --reset-counts` sets it to zero.

### The hook, its plugin and prepared mode

```bash
uv tool install --reinstall --from /path/to/mcm-engine mcm-engine
```

The PreToolUse and SessionStart hooks run from this installed binary, so hook changes take
effect only after a reinstall. A `uv tool` install is sequestered from your working tree.

The hooks also exist as one Go binary, `mcm-hook`, which starts about ten times faster and
needs no Python: `mcm-engine install-hook` fetches it and prints the settings to use. It
takes the same subcommands (`mcm-hook hook`, `mcm-hook session-start` and so on). For
opencode, set `MCM_HOOK_BIN` to its path. It talks to the server over HTTP only; with an
embedded store and no HTTP server, keep the Python hook, which reads no stored rows.

The hook also ships as a Claude Code plugin (#304), one per platform, because a plugin cannot
choose a binary by operating system. A tagged release attaches six zips
(`mcm-hook-{linux,darwin,windows}-{amd64,arm64}.zip`), `SHA256SUMS.plugins` and a `marketplace.json`
that lists them with their checksums. Each plugin holds the binary under `libexec/` and a hooks file
that starts it directly, with no shell. `mcm-engine hook-plugin --out DIR` builds the same thing
locally, and `claude --plugin-dir DIR/mcm-hook-<os>-<arch>` tries it for one session. The plugin's
options (`prepared`, `cognition`, `feedback`, `kb_rules`, `count_nag`, `mcp_url`, `mcp_token`) are
read where the matching `MCM_` variable is unset. Installed with no options it runs in prepared mode;
`prepared` set to 0 gives the plain hook. `mcm-engine hook-switches` lists every stage's
switch, its default and whether its acceptance number is met.

This repository is the marketplace: `claude plugin marketplace add unxmaal/mcm-engine`, then
`claude plugin install mcm-hook-<os>-<arch>@mcm-engine`. The file is `.claude-plugin/marketplace.json`,
written by `mcm-engine hook-marketplace` in the release PR and held to the version in `pyproject.toml` by
a test. It names the zips of that release without checksums, since they do not exist until the tag is
built; the `marketplace.json` attached to the release has them, as does `install-hook`. The release
download URL itself cannot be added as a marketplace: Claude Code takes a github.com URL for a repository. The opencode adapter in
`examples/opencode/` drives the same binary on the five events opencode has (prompt, session start,
before and after a tool call, tool failure). `install-hook` remains for hosts without plugins.

`mcm-engine install-hook` prints settings for the prepared mode (#297), and `--plain` those of
the plain hook, which asks the store on the blocking path. In prepared mode the
blocking hooks make no network call: `mcm-hook prepare` runs in the background (`"async": true`)
after each prompt and each tool call, builds up to twelve searches from the open failure, the
call at hand, the words of recent calls, the files in play, the last assistant text and the ask,
and writes what the store returns to `.claude/mcm-picture/<session>.cand.json`. `PreToolUse`
reads that file. With no file, an old file or a broken one it says nothing.

What `PreToolUse` shows from that file is decided by one function (#298). Each candidate gets a
score from the call (file name, kind of file, what is being written), the ask, how many searches
found it, and words few other candidates share. The one entry that stands well clear of the rest
is shown, and so are entries whose title names the kind of file being written (a Dockerfile, a CI
workflow, a crontab, a shell script). At most two per call and eight per session, and never the
same entry twice. `mcm-engine hook-prepared --battery FILE --answers FILE` measures it: it offers
the hook a write of each task's answer and counts the tasks where the planted entry is shown, the
other entries shown, and what is shown when the planted entry is held back.

The same picture notices a fix (#299). A check is any command whose result shows test, build or
lint marks. When one fails, something is changed, and the same check then passes, the hook keeps
the command, the error text and the files changed. If nothing is stored in the next few calls, it
says so once, with a draft to store: on a later tool call, or at the end of the turn through the
`Stop` hook that `install-hook` adds. The agent decides whether it is worth keeping. A
break-and-restore run made to prove a test is not counted. `mcm-engine hook-fixes` measures it
against a reader's labels.

The prepared settings also brief subagents and restore the picture after a compaction (#302). When
a subagent starts, `mcm-hook prepared subagent-start` hands it what the parent session learned:
failures still open, fixes found and not stored, and up to three prepared entries, in at most
1,500 bytes, and nothing when there is nothing to say. After a compaction, `prepared session-start`
adds the hook's own record of the session (the ask, the phase, open failures, unstored fixes, files
in play) to what it prints today. Both read local files only. On one delegated task where the fact
was only in the parent's failure output, the subagent got it right 3 times of 3 with the brief and
0 of 3 without (`examples/paired-eval/subagent/`).

Fix capture also runs inside subagents (#373). Each subagent has its own picture, read from its own
transcript, so a fix draft inside a subagent is about that subagent's fix and never its parent's.
When a subagent stops with a fix it did not store, `mcm-hook prepared subagent-stop` holds it once
with the draft; a fix still unstored after that is handed to the main thread once. On 300 past
subagent runs the hook found 273 fixes, 178 of them never stored.

The hook can learn which entries are worth showing (#303), and this is off: `MCM_FEEDBACK=shadow`
counts, per entry, how often it was shown and how often the agent then opened it, in
`<project>/.claude/mcm-usefulness.json`; `live` also weighs the ranking by that and stops showing
an entry after five showings with no effect, for 30 days or until its title changes. It stays off
because the gate could not be decided: in 317 recorded showings no lesson was ever followed by a
fetch, so there is nothing to learn from yet (#336). `mcm-engine hook-feedback PATH...` reruns the
gate on a time split of your own sessions and exits 0 only when the learned weight beats the fixed
one; `lessons-report` shows the counts. `mcm-engine hook-lesson-labels PATH... --labels FILE` scores
four plain rules for "the agent followed the lesson" against two readers' labels; none met the bar
on held-out sessions (#336), so none is used as a label. The readers also found that 111 of 121
lessons shown did not fit the call they were shown for (#339). `mcm-engine hook-fit PATH...
--labels FILE --hook-cmd BIN` replays those labelled calls through the prepared hook's admission:
on held-out windows it stays silent on 36 of 37 misfits and keeps 0 of 3 lessons that were followed,
because admission does not act on ordinary Bash calls (#341).

### The daemon and container

Rebuild and redeploy the image, or restart `serve` from the updated code. Schema
migrations run automatically on startup.

### Schema migrations: back up first

Migrations are automatic on startup, idempotent, and `IF NOT EXISTS`-guarded. Back up
before any schema change on live data:

- **SQLite:** copy the `.db` file.
- **Postgres:** `docker compose exec -T <pg> pg_dump -U <user> -d <db> -Fc > backup.dump`.

Verify after upgrading:

- **SQLite** tracks the schema version: `SELECT version FROM _mcm_versions WHERE component='core';`
  should equal the current schema version. The current schema version is 32.
- **Postgres** stamps the same row, last: after the schema statements ran and
  the `entries` copy passed its row-by-row check. So the same query tells you
  the startup migration finished. It does not compare contents; for that use
  `corpus-verify-entries` (below).

### One table for every entry (5.0)

Every stored thing is a row of `entries`, whatever its kind. The four older
tables (`knowledge`, `negative_knowledge`, `errors`, `rules`) are gone. Each of
those names is now a read-only view of `entries` in the old column shape, so a
query written against an old table still reads.

**What the database enforces.** `kind` is one of the four kinds and `status`
`active` or `superseded`. An entry's facets are a JSON object
(`jsonb` on Postgres). `created_at` and `updated_at` are always set.
`superseded_by` names an entry of the same kind, and both ends of a relation
name an entry. Deleting an entry deletes its relations and clears any
`superseded_by` that pointed at it. Audit rows (`rule_events`,
`rule_outcomes`, `recall_log`) are not tied to the entry, so they outlive it.
Postgres holds these as constraints and needs version 15 or later; SQLite
holds them as triggers.

**An entry is never overwritten.** Adding knowledge under an existing topic
and kind, or a rule under an existing title, stores a new entry and marks the
earlier one `superseded`, pointing at the new one. The earlier text stays
exactly as it was; `get_entry` and `scroll_entries` still return it and
`search(include_archived=True)` shows it. The pin, the hit counts and the
relations follow the new entry. Adding the same content again changes nothing.
What does change on an existing entry: its counters, its pin, its status, a
rule's hierarchy settings (`set_rule_metadata`, logged in `rule_events`), and
the sanitizer's removal of tool-call fragments.

**Did it work.** `report_outcome(rule_ids, passed, entity_type=...)` records
whether acting on an entry worked, for any kind: a fix logged with
`report_error` is an `error`. Search shows the count on the hit, as
`[worked 2, failed 1]`, and ranks an entry that mostly failed lower. Each
report is kept with who made it; a rule's own author is recorded but not
counted. A changed re-add starts with no outcome, since the new wording has
not been tried.

**Recall.** `recall_entry` moves an entry out of `entries` into the
`quarantine` table, with its relations and the pointers to it, in one
transaction. Nothing that searches or reads the store looks at that table, so
a recalled entry cannot be served. `list_quarantine` is the one tool that
shows it, for a job that files a fix for whatever let it in;
`mark_quarantine_filed` records the issue and, by default, erases the text and
keeps only who recalled it, when, why and the issue. `restore_entry` puts back
an entry that was recalled by mistake and not yet erased. An entry often
supersedes an earlier wording of the same text: the reply to `recall_entry`
names that chain and `chain=True` recalls all of it. A backup taken before a
recall still holds the text.

**Upgrading a 4.x store.** The first start of 5.0 does the whole step by
itself, in one transaction:

- it repairs `entries` from the old tables once more, checks that every column
  of every old row comes back from its entry, drops the four tables and
  creates the views;
- it brings every row under the rules above. A row that breaks a rule is
  repaired the way the rule itself would have acted: a relation with a missing
  end is deleted, a `superseded_by` that names nothing is cleared, a missing
  `updated_at` takes `created_at` (every error and negative row, which never
  had one). A rule recalled under 4.x, which stayed in the table with a
  `recalled` status, moves to quarantine. A row with no single right repair (an unknown `kind` or `status`,
  facets that are not a JSON object, a relation to something that is not an
  entry) stops the start.

If any of it fails the server does not start and the store is exactly as it
was, so the 4.x image starts on it again with no restore. The log line starts
with `EntriesBackfillError` or `IntegrityRefused` and lists the rows.

1. Run 4.1.0 for a while first. It is the last version that can switch the
   read path back, and it re-checks `entries` at every start.
2. Change the two `image:` lines to `ghcr.io/unxmaal/mcm-engine:5.0.0` and
   `docker compose pull`.
   Do not run `up` yet: the 4.x containers keep serving.
3. Rehearse the upgrade on the live database. This runs the whole start in a
   transaction and rolls it back, so nothing is changed. It prints what the
   start would repair, the entry counts after it, how long it took, and
   `"ok": true` if the start would complete; it exits 1 otherwise. Writes to
   the store wait while it runs (3 seconds on a 2,188-row store).

   ```bash
   docker compose run --rm --no-deps mcm-engine sh -c 'mcm-engine corpus-preflight --store "$MCM_POSTGRES_DSN"' | tee mcm-preflight-5.0.json
   ```

   Keep the output: `named` lists every relation it would delete and every
   pointer it would clear. `--verbose` lists every repaired row. If `ok` is
   false, change the `image:` lines back and nothing has happened.
4. Take a backup. After a completed upgrade **this is the only way back.**

   ```bash
   docker compose exec -T postgres pg_dump -U mcm -d mcm -Fc > mcm-pre-5.0.dump
   ```

5. `docker compose up -d`.

On SQLite the same command works on the store's path; it rehearses on a
private copy and never opens the store for writing.

**Going back to 4.x.** Stop the app containers, restore the dump, then start
the 4.x image:

```bash
docker compose stop mcm-engine mcm-admin
docker compose exec -T postgres pg_restore -U mcm -d mcm --clean --if-exists < mcm-pre-5.0.dump
```

Changing the image back without restoring does not work, on purpose: a 4.x
build rebuilds `entries` from its own tables at start, and with those tables
gone it would empty `entries`. The views make its start fail first (`cannot
create index on relation "knowledge"`, or on SQLite `cannot create AFTER
trigger on view`), and nothing is lost.

**Coming from 3.x or 4.0.** Go to 4.1.0 first and follow the runbook in
[its README](https://github.com/unxmaal/mcm-engine/blob/v4.1.0/README.md#40-the-unified-entries-model-and-the-cutover-runbook).

**Measure a change on your own history.** From the machine that holds your
Claude Code transcripts, replay the searches you ran against a copy
of the store before and after an upgrade, then compare the two reports:

```bash
mcm-engine replay-queries ~/.claude/projects/<your-project-dir>/*.jsonl --store "postgresql://mcm:<password>@<host>:5432/mcm_copy" --query-mode natural --out before.json
mcm-engine replay-compare before.json after.json
```

`replay-queries` only reads the store. `--prepare` makes it migrate and repair
the store first, which writes: use that on a copy, never on the live database.

On a running server, the `response_sizes_report` tool gives the same statistic without a
transcript: bytes of every tool response since the server started, by tool, with the nudge
counted apart from the answer.

### Moving between backends

```bash
mcm-engine migrate --from sqlite:///local.db --to "postgresql://user:pass@host:5432/db"
```

Copies every entity table, preserves IDs, bumps destination sequences; refuses a non-empty
destination unless `--force`.

---

## Documentation

| File | Topic |
|------|-------|
| [`CHANGELOG.md`](CHANGELOG.md) | Version history and changes |
| [`examples/docker-compose.yml`](examples/docker-compose.yml) | Compose deployment example (Postgres + daemon) |
| [`deploy/helm/mcm-engine/`](deploy/helm/mcm-engine/) | Helm chart for Kubernetes |
| `docs/capabilities.md` | Adapter capability flags and how an adapter degrades |
| `docs/contract-versioning.md` | When to bump `CONTRACT_VERSION` |
| `docs/seam-inventory.md` | Every SQL site in the engine, by file |
| `terraform/aws/README.md` | Reference AWS deployment |
