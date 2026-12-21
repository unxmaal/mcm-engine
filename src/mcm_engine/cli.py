"""CLI entry point: mcm-engine run / mcm-engine init."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import time
from pathlib import Path

from . import __version__


def cmd_run(args):
    """Run the MCP server."""
    from .config import load_config
    from .server import MCMServer
    config_path = Path(args.config) if args.config else None
    project_root = Path(args.project_root) if args.project_root else None

    config = load_config(config_path=config_path, project_root=project_root)
    server = MCMServer(config, project_root=project_root or Path.cwd())
    server.run()


def cmd_init(args):
    """Create mcm-engine.yaml and .claude/ directory."""
    import yaml
    project_root = Path(args.project_root) if args.project_root else Path.cwd()
    config_file = project_root / "mcm-engine.yaml"
    claude_dir = project_root / ".claude"

    if config_file.exists() and not args.force:
        print(f"Config already exists: {config_file}", file=sys.stderr)
        print("Use --force to overwrite.", file=sys.stderr)
        sys.exit(1)

    # Create .claude directory
    claude_dir.mkdir(parents=True, exist_ok=True)

    # Write config
    config_data = {
        "project_name": args.project,
        "db_path": ".claude/knowledge.db",
        "plugins": [],
        "nudges": {
            "store_reminder_turns": 10,
            "checkpoint_turns": 25,
            "mandatory_stop_turns": 50,
        },
    }
    with open(config_file, "w", encoding="utf-8") as f:
        yaml.dump(config_data, f, default_flow_style=False, sort_keys=False)

    print(f"Created {config_file}")
    print(f"Created {claude_dir}/")
    print()
    print("Add to your .mcp.json:")
    print('  {')
    print('    "mcpServers": {')
    print('      "knowledge": {')
    print('        "command": "mcm-engine",')
    print('        "args": ["run"]')
    print('      }')
    print('    }')
    print('  }')


def cmd_serve(args):
    """Run the engine as a long-lived HTTP/SSE daemon."""
    from .config import load_config
    from .server import MCMServer
    import os

    from .transport import serve

    config_path = Path(args.config) if args.config else None
    project_root = Path(args.project_root) if args.project_root else None

    config = load_config(config_path=config_path, project_root=project_root)
    server = MCMServer(config, project_root=project_root or Path.cwd())

    # Env fallbacks for container deploys, where the reachable host (a docker
    # -p published address) is not visible from inside the container and can't
    # be auto-detected. MCM_ALLOWED_HOSTS is comma/space separated.
    allowed_hosts = list(args.allowed_host)
    env_hosts = os.environ.get("MCM_ALLOWED_HOSTS", "")
    allowed_hosts.extend(h for h in env_hosts.replace(",", " ").split() if h)

    # The address clients are given is one they may connect by (#455).
    from urllib.parse import urlsplit

    named = urlsplit(os.environ.get("MCM_PUBLIC_URL", "").strip()).hostname
    if named:
        allowed_hosts.append(named)

    protection = not args.no_dns_rebinding_protection
    if os.environ.get("MCM_DNS_REBINDING_PROTECTION", "").strip().lower() in (
        "0", "false", "no", "off",
    ):
        protection = False

    from . import oldpath
    from .identity import IdentityError
    from .transport import StartRefused

    try:
        serve(
            server,
            host=args.host,
            port=args.port,
            transport=args.transport,
            allowed_hosts=allowed_hosts,
            dns_rebinding_protection=protection,
            tls_port=args.tls_port,
            identity_dir=Path(args.identity_dir) if args.identity_dir else None,
            plain_host=args.plain_host,
        )
    except (IdentityError, StartRefused) as e:
        print(f"mcm-engine serve: {e}", file=sys.stderr)
        sys.exit(1)
    except (oldpath.Refused, ValueError) as e:
        print(f"mcm-engine serve: {e}", file=sys.stderr)
        sys.exit(2)


def cmd_identity(args):
    """Show the pin of the server's key, or put a new key in its place (#433)."""
    from . import identity

    home = Path(args.dir) if args.dir else identity.directory()
    try:
        if args.identity_command == "pin":
            print(identity.pin(home))
            return
        if not args.yes:
            print(f"This puts a new key in {home}. Every client that trusts this server must re-trust it "
                  "before it can connect again. Run it again with --yes to go ahead.", file=sys.stderr)
            sys.exit(2)
        ident = identity.replace(home)
        print(f"New server key in {home}.\nKey pin: {ident.pin}\nEvery client must re-trust the server with "
              "this pin. If the server is running, restart it: it serves the old key until then.")
    except identity.IdentityError as e:
        print(f"mcm-engine identity: {e}", file=sys.stderr)
        sys.exit(1)


def _registry(args, what: str):
    """The store the server uses, for a command run beside it."""
    from .backends import Capability
    from .config import load_config
    from .server import MCMServer

    project_root = Path(args.project_root) if args.project_root else None
    config = load_config(config_path=Path(args.config) if args.config else None, project_root=project_root)
    storage = MCMServer(config, project_root=project_root or Path.cwd()).ctx.storage
    if Capability.CLIENT_REGISTRY not in getattr(storage, "capabilities", ()):
        print(f"mcm-engine {what}: this store keeps no client registry", file=sys.stderr)
        sys.exit(1)
    return storage


def _public_url() -> tuple[str, bool]:
    """Where clients reach the TLS listener: MCM_PUBLIC_URL, else this machine's first address (a guess)."""
    import os

    from .transport import _local_ipv4s
    from .tunables import env_int

    named = os.environ.get("MCM_PUBLIC_URL", "").strip()
    if named:
        return named, False
    return f"https://{(_local_ipv4s() or ['127.0.0.1'])[0]}:{env_int('MCM_TLS_PORT', 8443)}", True


def cmd_pair(args):
    """Print a pairing string for one new client (#438). It is a password until used; it works once."""
    from . import clients, identity

    home = Path(args.dir) if args.dir else identity.directory()
    url, guessed = (args.url, False) if args.url else _public_url()
    if not url.startswith("https://"):
        print("mcm-engine pair: a client pairs over https only; give --url https://host:port", file=sys.stderr)
        sys.exit(2)
    try:
        identity.pin(home)
        text = clients.new_pairing(_registry(args, "pair"), home, url=url, name=args.name, ttl=args.ttl)
    except clients.ClientError as e:
        print(f"mcm-engine pair: {e}", file=sys.stderr)
        sys.exit(2)
    except identity.IdentityError as e:
        print(f"mcm-engine pair: {e}", file=sys.stderr)
        sys.exit(1)
    print(text)
    said = (f"That line is the pairing string{' for ' + repr(args.name) if args.name else ''}. It works once and for "
            f"{args.ttl} minutes, and it is a password until then: give it to `mcm-hook pair` on the client, which "
            f"asks for it, and nowhere else.\nThe client will connect to {url}.")
    if guessed:
        said += (" That address is a guess from this machine's network; if clients reach the server another way, "
                 "run pair again with --url https://host:port, or set MCM_PUBLIC_URL.")
    print(said, file=sys.stderr)


def cmd_status(args):
    """Where this installation stands on the move to the paired link, and the next step (#455)."""
    import json
    import time

    from . import identity, status
    from .backends import Capability
    from .config import load_config
    from .server import MCMServer

    project_root = Path(args.project_root) if args.project_root else None
    config = load_config(config_path=Path(args.config) if args.config else None, project_root=project_root)
    storage = MCMServer(config, project_root=project_root or Path.cwd()).ctx.storage
    home = Path(args.dir) if args.dir else identity.directory()
    if args.reset_counts:
        if Capability.LINK_USE not in getattr(storage, "capabilities", ()):
            print("mcm-engine status: this store keeps no count of requests", file=sys.stderr)
            sys.exit(1)
        storage.reset_link_use(int(time.time()))
        print("The counts start again from now. Run `mcm-engine status` after the clients have been used for a "
              "while: an old address that still shows requests has a client left on it.")
        return
    try:
        said = status.gather(storage, home, port=args.port, tls_port=args.tls_port, version=_package_version(),
                             admin_port=args.admin_port)
    except ValueError as e:
        print(f"mcm-engine status: {e}", file=sys.stderr)
        sys.exit(2)
    print(json.dumps(said, indent=2) if args.json else status.render(said))


def _when(seconds) -> str:
    from datetime import datetime, timezone

    return "-" if seconds is None else datetime.fromtimestamp(seconds, timezone.utc).strftime("%Y-%m-%d %H:%M")


def cmd_clients(args):
    """List the enrolled clients, revoke one, rename one (#438), or set and clear its admin mark (#475)."""
    import json
    import time
    from dataclasses import asdict

    from . import clients

    storage = _registry(args, "clients")
    try:
        if args.clients_command == "list":
            rows = storage.list_clients()
            if args.json:
                print(json.dumps([asdict(r) for r in rows], indent=2))
                return
            print(f"{'ID':>4}  {'NAME':<24} {'STATE':<8} {'ADMIN':<5} {'ENROLLED (UTC)':<17} {'LAST SEEN (UTC)':<17} KEY PIN")
            for r in rows:
                state = "active" if r.revoked_at is None else "revoked"
                print(f"{r.id:>4}  {r.name:<24} {state:<8} {'yes' if r.admin else 'no':<5} {_when(r.enrolled_at):<17} "
                      f"{_when(r.last_seen_at):<17} {r.spki}")
            if not rows:
                print("No clients yet. `mcm-engine pair` prints a pairing string for one.", file=sys.stderr)
            return
        row = clients.find(storage, args.client, by_id=args.by_id)
        if args.clients_command == "revoke":
            if not storage.revoke_client(row.id, int(time.time())):
                print(f"mcm-engine clients: client {row.id} ({row.name}) was already revoked", file=sys.stderr)
                sys.exit(1)
            print(f"Revoked client {row.id} ({row.name}). Its next request is refused; no restart is needed.")
            return
        if args.clients_command == "admin":
            if row.revoked_at is not None:
                print(f"mcm-engine clients: client {row.id} ({row.name}) is revoked; pair the machine again first",
                      file=sys.stderr)
                sys.exit(1)
            storage.set_client_admin(row.id, not args.off)
            if args.off:
                print(f"Client {row.id} ({row.name}) is no longer shown the admin pages, from its next request on.")
            else:
                print(f"Client {row.id} ({row.name}) may read and change the rules through the admin pages. On that "
                      "machine, `mcm-hook admin` opens them at an address of its own. "
                      f"`mcm-engine clients admin {row.name} --off` takes this back.")
            return
        name = clients.checked_name(args.name)
        storage.rename_client(row.id, name)
        print(f"Client {row.id} is now named {name}.")
    except clients.ClientError as e:
        print(f"mcm-engine clients: {e}", file=sys.stderr)
        sys.exit(1)


def cmd_admin(args):
    """Run the KB admin tuning UI (issue #64, Phase 3).

    A small co-located HTTP service: an editable grid of the rules with
    realtime colorize, reading directly from storage and writing hierarchy
    metadata through set_rule_metadata (the audited shared write path)."""
    from .config import load_config
    from .admin.app import serve as admin_serve

    config_path = Path(args.config) if args.config else None
    project_root = Path(args.project_root) if args.project_root else None
    from . import oldpath

    config = load_config(config_path=config_path, project_root=project_root)
    try:
        admin_serve(config, host=args.host, port=args.port)
    except (oldpath.Refused, ValueError) as e:
        print(f"mcm-engine admin: {e}", file=sys.stderr)
        sys.exit(2)


def cmd_migrate(args):
    """Copy every row from --from DSN into --to DSN, ids preserved."""
    from .migrate import format_report
    from .migrate import migrate
    from .migrate import open_storage
    source = open_storage(args.source)
    dest = open_storage(args.dest)
    try:
        report = migrate(source, dest, force=args.force)
    except ValueError as e:
        print(f"migration aborted: {e}", file=sys.stderr)
        sys.exit(2)
    print("Migration complete:")
    print(format_report(report))


def cmd_consolidate(args):
    """Read-only KB-hygiene consolidation report (issue #31)."""
    from .migrate import open_storage
    from .consolidate import consolidation_report, format_report

    storage = open_storage(args.source)
    rep = consolidation_report(storage, max_age_days=args.max_age_days)
    print(format_report(rep))


def _ruminate_storage(args):
    from .replay_queries import open_context
    if "://" not in args.store and not Path(args.store).is_file():
        print(f"ruminate: no store at {args.store}", file=sys.stderr)
        sys.exit(2)
    return open_context(args.store, ensure=False).storage


def _ruminate_source(args):
    from . import ruminate
    return ruminate.reads_of(_ruminate_storage(args))


def cmd_ruminate_survey(args):
    """Counts of what is untied and which errors have no answer (#404). Reads only."""
    import json as _json
    from . import ruminate

    doc = ruminate.survey(_ruminate_source(args), project=args.project)
    print(_json.dumps(doc, indent=2) if args.json else ruminate.format_survey(doc))


def cmd_ruminate_shortlist(args):
    """The entries one entry may be tied to, with the marks they share (#404). Reads only."""
    import json as _json
    from . import ruminate

    kind, _, num = args.ref.partition("#")
    ref = (kind, int(num)) if kind in ruminate.KINDS and num.isdigit() else None
    entries = ruminate.corpus(_ruminate_source(args), project=args.project)
    if ref is None or ref not in {(e.kind, e.id) for e in entries}:
        print(f"ruminate shortlist: no live entry {args.ref}", file=sys.stderr)
        sys.exit(2)
    ties = ruminate.shortlists(entries).get(ref, [])
    doc = {"ref": args.ref, "candidates": [{"ref": f"{t.ref[0]}#{t.ref[1]}", "score": t.score,
                                            "reasons": [list(r) for r in t.reasons]} for t in ties]}
    if args.json:
        print(_json.dumps(doc, indent=2))
        return
    for c in doc["candidates"]:
        print(f"{c['ref']}\t{c['score']}\t" + ", ".join(f"{k}:{t}" for k, t in c["reasons"]))


def cmd_ruminate_run(args):
    """Judge each entry's shortlist and print the ties found (#404); --write stores them as relations."""
    import json as _json
    import os
    from . import ruminate, ruminate_judge, ruminate_links

    try:
        judge, identity = ruminate_judge.make_judge(args.judge, os.environ)
    except ruminate_judge.JudgeError as e:
        print(f"ruminate run: {e}", file=sys.stderr)
        sys.exit(2)
    storage = _ruminate_storage(args)
    try:
        skip = ruminate_links.settled(storage) if args.write else ()
        doc = ruminate_judge.run(ruminate.reads_of(storage), judge, identity, project=args.project, limit=args.limit,
                                 skip=skip, remembered=ruminate_links.remembered(storage, identity))
        if args.write:
            doc.update(ruminate_links.write(storage, doc, ruminate_links.new_run_id()))
        doc.pop("verdicts")
    except ruminate_links.LinkError as e:
        print(f"ruminate run: {e}", file=sys.stderr)
        sys.exit(2)
    print(_json.dumps(doc, indent=2) if args.json else ruminate_judge.format_run(doc))
    sys.exit(1 if doc["stopped"] else 0)


def cmd_ruminate_links(args):
    """Count how the ruminator's links have fared (#404); --settle ends the stale ones."""
    import json as _json
    from . import ruminate, ruminate_links

    storage = _ruminate_storage(args)
    try:
        if args.settle:
            n = ruminate_links.settle(storage, ruminate.reads_of(storage))
            print(_json.dumps({"ended": n}) if args.json else f"{n} stale links ended")
            return
        doc = ruminate_links.audit(storage, ruminate.reads_of(storage))
    except ruminate_links.LinkError as e:
        print(f"ruminate links: {e}", file=sys.stderr)
        sys.exit(2)
    print(_json.dumps(doc, indent=2) if args.json else ruminate_links.format_audit(doc))


def cmd_ruminate_recall(args):
    """Count how often a search for a problem shows the note that fixes it, links followed and not (#404)."""
    import json as _json
    from . import ruminate_links
    from .jsonl import lines as jsonl_lines
    from .replay_queries import open_context

    _ruminate_storage(args)
    try:
        pairs = None if not args.labels else [
            _json.loads(line) for line in jsonl_lines(Path(args.labels).read_text(encoding="utf-8"))]
        doc = ruminate_links.recall(open_context(args.store, ensure=False), pairs)
    except (ruminate_links.LinkError, OSError, ValueError) as e:
        print(f"ruminate recall: {e}", file=sys.stderr)
        sys.exit(2)
    print(_json.dumps(doc, indent=2) if args.json else ruminate_links.format_recall(doc))


def cmd_ruminate_undo(args):
    """Remove every link one run made (#404)."""
    import json as _json
    from . import ruminate_links

    try:
        n = ruminate_links.undo(_ruminate_storage(args), args.run)
    except ruminate_links.LinkError as e:
        print(f"ruminate undo: {e}", file=sys.stderr)
        sys.exit(2)
    print(_json.dumps({"run_id": args.run, "removed": n}) if args.json else f"{n} links of run {args.run} removed")


def cmd_ruminate_report(args):
    """Propose duplicates and dead weight (#418). Writes nothing."""
    import json as _json
    import os
    from datetime import datetime, timezone
    from . import ruminate_judge, ruminate_report
    from .jsonl import lines as jsonl_lines

    try:
        now = datetime.fromisoformat(args.as_of).replace(tzinfo=timezone.utc) if args.as_of else None
        judge, identity = ruminate_judge.make_judge(args.judge, os.environ, ruminate_report.SAME)
        if args.labels:
            unused = [f for f, v in (("--limit", args.limit), ("--days", args.days), ("--as-of", args.as_of),
                                     ("--fetched", args.fetched)) if v not in (None, "")]
            if unused:
                raise ValueError(f"{', '.join(unused)} would be ignored with --labels, which only scores the pairs")
            labels = [_json.loads(line) for line in jsonl_lines(Path(args.labels).read_text(encoding="utf-8"))
                      if line.strip()]
            doc = ruminate_report.evaluate(_ruminate_source(args), judge, identity, labels, project=args.project)
            print(_json.dumps(doc, indent=2) if args.json else ruminate_report.format_eval(doc))
            return
        fetched = ruminate_report.fetched_refs(args.fetched) if args.fetched else None
        doc = ruminate_report.report(_ruminate_source(args), judge, identity, project=args.project, limit=args.limit,
                                     days=args.days, now=now, fetched=fetched)
    except (ruminate_judge.JudgeError, OSError, ValueError, KeyError) as e:
        print(f"ruminate report: {e}", file=sys.stderr)
        sys.exit(2)
    print(_json.dumps(doc, indent=2) if args.json else ruminate_report.format_report(doc))


def cmd_ruminate_wait(args):
    """Time each rumination call through a running server, and a search beside it (#440)."""
    import json as _json
    from .eval import ruminate_wait

    try:
        batches = tuple(int(b) for b in args.batch.split(","))
        if not batches or min(batches) < 1 or args.repeat < 1:
            raise ValueError("--batch and --repeat are 1 or more")
        if args.agents < 0 or args.seconds <= 0 or args.think < 0:
            raise ValueError("--agents and --think are 0 or more, --seconds more than 0")
        doc = ruminate_wait.measure(args.url, batches=batches, repeat=args.repeat, query=args.query,
                                    first=f"ruminate_{args.first}", agents=args.agents, seconds=args.seconds,
                                    think=args.think / 1000, alone=args.alone)
    except (ruminate_wait.WaitError, ValueError, KeyError) as e:
        print(f"ruminate wait: {e}", file=sys.stderr)
        sys.exit(2)
    print(_json.dumps(doc, indent=2) if args.json else ruminate_wait.format_report(doc))


def cmd_ruminate_sample(args):
    """Write pairs to label by hand (#404): open problems, each with its first candidate and one other."""
    import json as _json
    from . import ruminate_judge, ruminate_report

    of = ruminate_report if args.of == "duplicates" else ruminate_judge
    rows = of.sample(_ruminate_source(args), n=args.n, seed=args.seed, project=args.project)
    Path(args.out).write_text("".join(_json.dumps(r) + "\n" for r in rows), encoding="utf-8", newline="\n")
    print(f"{len(rows)} pairs written to {args.out}; set each label to "
          + ("duplicate or distinct" if args.of == "duplicates" else "a relation or none"))


def cmd_ruminate_eval(args):
    """Score a judge against hand-labelled pairs (#404). Writes nothing to the store."""
    import json as _json
    import os
    from . import ruminate_judge
    from .jsonl import lines as jsonl_lines

    try:
        labels = [_json.loads(line) for line in jsonl_lines(Path(args.labels).read_text(encoding="utf-8"))]
        judge, identity = ruminate_judge.make_judge(args.judge, os.environ)
        doc = ruminate_judge.evaluate(_ruminate_source(args), judge, identity, labels, project=args.project)
    except (ruminate_judge.JudgeError, OSError, ValueError) as e:
        print(f"ruminate eval: {e}", file=sys.stderr)
        sys.exit(2)
    print(_json.dumps(doc, indent=2) if args.json else ruminate_judge.format_eval(doc))
    sys.exit(1 if doc["stopped"] else 0)


def cmd_cognition_scan(args):
    """One manual scan for unprompted observations (#301): counts and references, nothing written."""
    import json as _json
    from . import cognition

    if args.store:
        from .replay_queries import open_context
        if "://" not in args.store and not Path(args.store).is_file():
            print(f"cognition scan: no store at {args.store}", file=sys.stderr)
            sys.exit(2)
        storage, project = open_context(args.store, ensure=False).storage, args.project
    else:
        from .config import load_config
        from .wiring import build_verified_context
        config_path = Path(args.config) if args.config else None
        project_root = Path(args.project_root) if args.project_root else Path.cwd()
        config = load_config(config_path=config_path, project_root=project_root)
        if config.backends.storage == "embedded":
            db_path = Path(config.backends.storage_options.get("db_path")
                           or config.resolve_db_path(project_root))
            if not db_path.is_file():
                print(f"cognition scan: no store at {db_path}", file=sys.stderr)
                sys.exit(2)
            config.backends.storage_options["db_path"] = str(db_path)
        storage, project = build_verified_context(config).storage, args.project or config.project_name

    def split(value: str) -> list[str]:
        return [v.strip() for v in value.split(",") if v.strip()]

    def one(cursor: str, seed: int) -> dict:
        return cognition.scan_store(
            storage, workspace=args.workspace, project=project, principal=args.principal or None,
            watched=split(args.watched), producers=split(args.producers) or None,
            cursor=cursor, seed=seed, limit=args.limit)

    if args.all:
        doc, show = cognition.scan_all(one, seed=args.seed, max_scans=args.max_scans), cognition.format_scan_all
    else:
        doc, show = one(args.cursor, args.seed), cognition.format_scan
    print(_json.dumps(doc, indent=2) if args.json else show(doc))
    if doc.get("error"):
        sys.exit(2)


def cmd_cognition_report(args):
    """What the hook logged about unprompted observations in this project (#301)."""
    from . import cognition_ops as ops
    from .cognition import PRODUCERS

    if args.producer and args.producer not in PRODUCERS:
        print(f"cognition report: unknown producer {args.producer!r}; one of: {', '.join(PRODUCERS)}", file=sys.stderr)
        sys.exit(2)
    events = ops.root_of(Path(args.cwd) if args.cwd else Path.cwd()) / ops.EVENTS
    try:
        rep = ops.report(events, since=args.since, now=time.time(), producer=args.producer)
    except OSError as e:
        print(f"cognition report: cannot read {events}: {e.strerror or e}", file=sys.stderr)
        sys.exit(2)
    print(json.dumps(rep) if args.json else ops.format_report(rep))


def cmd_cognition_feedback(args):
    """Record what the operator said about one notice (#301)."""
    from . import cognition_ops as ops

    try:
        got = ops.feedback(ops.root_of(Path(args.cwd) if args.cwd else Path.cwd()), args.notice, args.label, now=time.time(),
                           wait=ops.LOCK_WAIT)
    except (ops.OpsError, OSError) as e:
        print(f"cognition feedback: {e}", file=sys.stderr)
        sys.exit(getattr(e, "code", 1))
    print(f"notice {got['notice']}: {got['label']}" + ("" if got["recorded"] else " (already recorded)")
          + (f"; the hook will not repeat {got['fingerprint']}" if got["fingerprint"] else ""))


def cmd_cognition_status(args):
    """How this project is set up for unprompted observations; writes nothing (#301)."""
    from . import cognition_ops as ops

    doc = ops.status(Path(args.cwd) if args.cwd else Path.cwd(), now=time.time())
    print(json.dumps(doc) if args.json else ops.format_status(doc))


def cmd_cognition_clean(args):
    """Preview, or with --yes remove, this project's cognition files and events (#301)."""
    from . import cognition_ops as ops

    try:
        doc = ops.clean(ops.root_of(Path(args.cwd) if args.cwd else Path.cwd()), yes=args.yes)
    except OSError as e:
        print(f"cognition clean: {e}", file=sys.stderr)
        sys.exit(1)
    print(ops.format_clean(doc, args.yes))


def _exit_fail_open(hook_main) -> None:
    """Run a hook entry point; an unexpected fault allows the call and says nothing (#305)."""
    try:
        rc = hook_main()
    except Exception:
        rc = 0
    sys.exit(rc)


def cmd_hook(args):
    """Run the PreToolUse enforcement hook. Reads a single event from
    stdin and exits 0 (allow) or 2 (block). Wire into your agent
    harness's settings.json — see README "Making agents actually use it"
    section."""
    from .hooks.mcp_enforcement import main as hook_main
    _exit_fail_open(hook_main)


def cmd_mint_token(args):
    """Mint a bearer token for the HTTP/streamable-HTTP transport.

    Writes one row to the tokens table and prints the plaintext token
    to stdout exactly once. The plaintext is not recoverable from the
    database; the operator captures it here, hands it to the
    consumer, then discards their local copy.
    """
    from .config import load_config
    from .server import MCMServer
    from . import tokens as token_mod

    config_path = Path(args.config) if args.config else None
    project_root = Path(args.project_root) if args.project_root else None
    config = load_config(config_path=config_path, project_root=project_root)

    if config.backends.storage != "postgres":
        print(
            f"mint-token requires the postgres storage backend "
            f"(found {config.backends.storage!r}). Set MCM_BACKENDS_STORAGE=postgres.",
            file=sys.stderr,
        )
        sys.exit(2)

    server = MCMServer(config, project_root=project_root or Path.cwd())
    try:
        # Borrow a connection from the storage pool for this out-of-band write
        # (issue #83): `_conn` is now the current call-chain's borrowed
        # connection, so mint on an explicitly-borrowed one.
        with server.ctx.storage._pool.connection() as conn:
            minted = token_mod.mint_token(conn, principal=args.principal)
    except ValueError as e:
        print(f"mint-token: {e}", file=sys.stderr)
        sys.exit(2)

    print(minted.plaintext)
    print(
        f"# minted for principal={minted.principal!r}. "
        f"Show this token once; revoke via UPDATE tokens SET revoked_at = now() "
        f"WHERE token_hash matches.",
        file=sys.stderr,
    )


def cmd_session_start(args):
    """Run the SessionStart hook. Reads a SessionStart event from stdin and
    prints resume context as additionalContext JSON. Always exits 0 (a hook
    error must never block a session from starting)."""
    from .hooks.session_start import main as ss_main
    _exit_fail_open(ss_main)


def cmd_session_end(args):
    """Run the SessionEnd hook. Reads a SessionEnd event from stdin, parses the
    transcript for token totals, reads the PreToolUse hook's accumulated code
    metrics, and records one session_metrics row (remote MCP tool or local
    store). Always exits 0 (telemetry must never disrupt session teardown)."""
    from .hooks.session_end import main as se_main
    _exit_fail_open(se_main)


def cmd_pre_compact(args):
    """Run the PreCompact hook. Reads a PreCompact event from stdin and saves a
    boundary checkpoint via save_snapshot (remote MCP tool or local store)
    before the compaction summary replaces working detail. Always exits 0 (a
    checkpoint write must never block or delay a compaction)."""
    from .hooks.pre_compact import main as pc_main
    _exit_fail_open(pc_main)


def cmd_user_prompt_submit(args):
    """Run the UserPromptSubmit hook (#157). Reads a UserPromptSubmit event from
    stdin; when the prompt references history, searches the KB and injects the
    result as additionalContext, recording the topic as covered. Always exits 0
    (a retrieval hook must never block a prompt)."""
    from .hooks.user_prompt_submit import main as ups_main
    _exit_fail_open(ups_main)


def cmd_post_tool_use_failure(args):
    """Run the PostToolUseFailure hook (#158). Reads a PostToolUseFailure event
    from stdin; matches the error against known errors/fixes and injects the
    match as additionalContext, deduping repeated identical failures within a
    session. Always exits 0 (a recall hook must never block)."""
    from .hooks.post_tool_use_failure import main as ptuf_main
    _exit_fail_open(ptuf_main)


def cmd_corpus_snapshot(args):
    """Snapshot the live corpus through MCP scroll_entries into a local SQLite
    (issue #177). Endpoint from MCM_MCP_URL / .mcp.json, like the hooks."""
    import json as _json
    from pathlib import Path as _Path
    from .corpus_snapshot import snapshot
    from .hooks.mcp_enforcement import _mcp_http_endpoint, mcp_http_call_tool

    url, headers = _mcp_http_endpoint(_Path.cwd())
    if not url:
        print(_json.dumps({"error": "no MCP HTTP endpoint (set MCM_MCP_URL or .mcp.json)"}))
        sys.exit(2)

    def call(name, arguments):
        return mcp_http_call_tool(url, name, arguments, headers=headers,
                                  timeout=args.timeout)

    report = snapshot(call, args.out, page=args.page)
    print(_json.dumps({"out": args.out, "url": url, **report.as_dict()}, indent=2))


def cmd_corpus_census(args):
    """Census a corpus SQLite (issue #177): what the tables actually hold."""
    from .adapters.sqlite.storage import SqliteStorage
    from .corpus_snapshot import census, format_census

    storage = SqliteStorage(db_path=args.db)
    print(format_census(census(storage)))


def cmd_corpus_verify_entries(args):
    """On a 4.x store, prove `entries` reproduces the four old tables: per-kind
    counts on both sides plus every row that differs or does not keep a raw
    column. Exit 1 on any divergence. `unreadable` lists old values no reader
    could ever parse (not a failure; they do not survive the drop). On a store
    whose old tables are gone it prints the entries counts and exits 0."""
    import json as _json
    from .backends import EntityType
    from .legacy import divergence, unreadable
    from .replay_queries import open_context, redact_store

    ctx = open_context(args.store, ensure=False)  # observe, never repair
    problems, unread = [], []
    with ctx.storage.transaction():  # one connection, one state, for the whole read
        old = ctx.storage.old_tables()
        counts = {et.value: {"entries": ctx.storage.count_entries(et.value)}
                  for et in EntityType}
        if old is not None:
            for et in EntityType:
                counts[et.value] = {"legacy": sum(1 for _ in old.iter_raw(et.value)),
                                    "entries": counts[et.value]["entries"]}
            problems = divergence(ctx.storage, old)
            unread = unreadable(old)
    print(_json.dumps({"store": redact_store(args.store), "old_tables": old is not None,
                       "counts": counts, "divergence": problems, "unreadable": unread},
                      indent=2))
    if problems:
        sys.exit(1)


def cmd_corpus_preflight(args):
    """Run the start this version would make on a store and keep none of it
    (issue #272): Postgres in one rolled-back transaction, SQLite on a private
    copy. Prints what the start would repair and what would stop it. Exit 1 if
    the start would not complete."""
    import json as _json
    from dataclasses import asdict
    from .integrity import preflight
    from .replay_queries import redact_store

    report = preflight(args.store)
    out = {"store": redact_store(args.store), **asdict(report)}
    if not args.verbose:  # one line per row is a long list; the counts say the same
        out["repairs"] = len(report.repairs)
    print(_json.dumps(out, indent=2))
    if not report.ok:
        sys.exit(1)


def cmd_replay_queries(args):
    """Replay real transcript queries against one store (issue #182)."""
    import json as _json
    from .replay_queries import extract, format_report, open_context, redact_store, replay

    extraction = extract(args.transcript, server=args.server)
    queries = extraction.queries
    # #237: read the store as it is. --prepare migrates and repairs it first,
    # which is only right for a copy.
    ctx = open_context(args.store, query_mode=args.query_mode, ensure=args.prepare)
    from .integrity import schema_version
    from .schema import CORE_VERSION
    have = schema_version(ctx.storage)
    if have != CORE_VERSION:
        # This code reads its own schema only; reading never migrates.
        fix = ("Run with --prepare on a COPY to migrate and backfill it first."
               if have is None or have < CORE_VERSION else
               "Use the build that wrote it.")
        print(f"error: this store cannot be replayed as it is (its schema is version "
              f"{have}, this build reads version {CORE_VERSION}). {fix}", file=sys.stderr)
        sys.exit(2)
    report = replay(ctx, queries, store=redact_store(args.store), project_name=args.project,
                    extraction=extraction)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as fh:
            _json.dump(report.as_dict(), fh, indent=2, default=str)
    print(format_report(report))


def cmd_replay_compare(args):
    """Two replay-queries reports of the same queries: what changed in the returned ids."""
    import json as _json
    from .replay_queries import compare_reports, format_comparison

    with open(args.before, encoding="utf-8") as fb, open(args.after, encoding="utf-8") as fa:
        print(format_comparison(compare_reports(_json.load(fb), _json.load(fa))))


def cmd_lessons_report(args):
    """Lesson lookups in the hook event log, by outcome (issue #264)."""
    import json as _json
    from .hooks.lessons import format_summary, summarize_events
    from .hooks.mcp_enforcement import _events_path

    path = Path(args.events) if args.events else _events_path(Path.cwd())
    since = time.time() - args.since * 86400 if args.since else 0.0
    rep = summarize_events(path, since)
    from .eval import feedback

    rep["usefulness"] = feedback.usefulness_report(path.parent / "mcm-usefulness.json", path, now=time.time(),
                                                   since_ts=since)
    print(_json.dumps(rep, indent=2) if args.json
          else f"{path}\n{format_summary(rep)}\n{feedback.format_usefulness(rep['usefulness'])}")


def cmd_terms_report(args):
    """What the failure and prompt hooks searched on, from the event log (#204, #205)."""
    import json as _json
    from .hooks.mcp_enforcement import _events_path
    from .hooks.terms import format_summary, summarize_events

    path = Path(args.events) if args.events else _events_path(Path.cwd())
    since = time.time() - args.since * 86400 if args.since else 0.0
    rep = summarize_events(path, since)
    print(_json.dumps(rep, indent=2) if args.json else f"{path}\n{format_summary(rep)}")


def cmd_click_labels(args):
    """Mine search-then-get_entry relevance labels from transcripts (#168)."""
    from .eval.click_labels import dump, mine

    paths = [Path(p) for p in args.transcript]
    if not paths:
        paths = sorted(Path(args.root).expanduser().rglob("*.jsonl"))
    labels = mine(paths)
    with open(args.out, "w", encoding="utf-8") as fh:
        dump(labels, fh)
    print(f"{len(labels)} labels from {len(paths)} transcripts -> {args.out}")


def cmd_hook_contract(args):
    """Judge a hook executable against the recorded contract cases (#294)."""
    import shlex

    from .eval import hook_contract as hc

    cmd = shlex.split(args.hook_cmd) if args.hook_cmd else [sys.executable, "-m", "mcm_engine.cli"]
    only = [n for n in (args.only or "").split(",") if n]
    try:
        results = hc.run(Path(args.cases), cmd, record=args.record, only=only or None,
                         jobs=args.jobs, step_timeout=args.step_timeout)
    except KeyError as e:
        print(f"hook-contract does not know case: {e.args[0]}", file=sys.stderr)
        sys.exit(2)
    passed = sum(1 for r in results if r.ok)
    if args.json:
        print(json.dumps({"passed": passed, "failed": len(results) - passed, "cases": [
            {"name": r.name, "ok": r.ok, "diffs": r.diffs} for r in results]}))
    else:
        print(hc.format_report(results))
    sys.exit(0 if passed == len(results) else 1)


def cmd_search_bench(args):
    """Time one search by its parts, and N searches one after another and at once (#385)."""
    import tempfile
    from contextlib import ExitStack

    from .config import load_config
    from .eval import search_bench as sb
    from .server import MCMServer

    if bool(args.kb_dsn) != bool(args.kb_template):
        print("search-bench: --kb-dsn DSN and --kb-template NAME go together", file=sys.stderr)
        sys.exit(2)
    if args.n < 1 or args.repeat < 1:
        print("search-bench: --n and --repeat must be 1 or more", file=sys.stderr)
        sys.exit(2)
    with ExitStack() as stack:
        project_root = Path(args.project_root) if args.project_root else None
        if args.kb_dsn:
            try:
                from .eval import paired
                _, dsn = stack.enter_context(paired.scratch_database(args.kb_dsn, args.kb_template, "sb"))
            except Exception as e:
                print(f"search-bench: cannot copy {args.kb_template}: {e}", file=sys.stderr)
                sys.exit(2)
            for axis in ("STORAGE", "SEARCH", "COUNTERS"):
                os.environ[f"MCM_BACKENDS_{axis}"] = "postgres"
            os.environ["MCM_POSTGRES_DSN"] = dsn
            os.environ.setdefault("MCM_PROJECT_NAME", "search-bench")
            project_root = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="search-bench-")))
        config = load_config(config_path=Path(args.config) if args.config else None,
                             project_root=project_root)
        server = MCMServer(config, project_root=project_root or Path.cwd())
        rep = sb.run(server, args.query or list(sb.DEFAULT_QUERIES), n=args.n, repeat=args.repeat,
                     limit=args.limit, http=not args.no_http)
        for adapter in (server.ctx.storage, server.ctx.search, server.ctx.counters):
            if args.kb_dsn and callable(getattr(adapter, "close", None)):
                adapter.close()
    if args.kb_template:
        rep["store"] = f"copy of {args.kb_template} ({rep['store']})"
    print(json.dumps(rep, indent=2) if args.json else sb.format_report(rep))


def cmd_hook_outcomes(args):
    """Label what the agent did after each hook message in transcripts (#293)."""
    from .eval import hook_outcomes as ho

    try:
        rows = ho.label_paths([Path(p) for p in args.transcript], window=args.window)
    except OSError as e:
        print(f"hook-outcomes: cannot read {e.filename}: {e.strerror}", file=sys.stderr)
        sys.exit(2)
    if args.out:
        Path(args.out).write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8", newline="\n")
    rep = ho.summarize(rows)
    print(json.dumps(rep) if args.json else ho.format_report(rep))
    short = args.min_coverage is not None and (rep["coverage"] or 0.0) < args.min_coverage
    sys.exit(1 if short else 0)


def cmd_hook_query_yield(args):
    """Per lookup query of the Go hook: how often it was sent, what it returned and what of that paid off (#353)."""
    from .eval import query_yield as qy
    from .hooks.mcp_enforcement import _events_path

    paths = [Path(p) for p in args.events] or [_events_path(Path.cwd())]
    try:
        rows, stats = qy.load(paths)
        facts = qy.transcript_facts(args.transcripts, window=args.window) if args.transcripts else None
    except OSError as e:
        print(f"hook-query-yield: cannot read {e.filename}: {e.strerror}", file=sys.stderr)
        sys.exit(2)
    rep = qy.measure(rows, stats, facts)
    print(json.dumps(rep, sort_keys=True) if args.json else qy.format_report(rep, top=args.top))


def cmd_hook_feedback(args):
    """The gate for the learned usefulness weight: train on the early sessions, replay the late ones (#303)."""
    from .eval import feedback

    try:
        sessions = feedback.load_sessions([Path(p) for p in args.transcript], window=args.window)
    except OSError as e:
        print(f"hook-feedback: cannot read {e.filename}: {e.strerror}", file=sys.stderr)
        sys.exit(2)
    rep = feedback.gate(sessions, share=args.split, seed=args.seed)
    ledger = rep.pop("ledger")
    if args.out:
        out = Path(args.out)
        out.mkdir(parents=True, exist_ok=True)
        (out / "usefulness.json").write_text(json.dumps(ledger), encoding="utf-8", newline="\n")
        (out / "report.json").write_text(json.dumps(rep, indent=2), encoding="utf-8", newline="\n")
    print(json.dumps(rep) if args.json else feedback.format_report(rep))
    sys.exit(0 if rep["verdict"] == "passes" else 1)


def cmd_hook_fixes(args: argparse.Namespace) -> None:
    """Fixes the hook finds in transcripts, and how they hold against labels (#299)."""
    import shlex
    import subprocess

    from .eval import fixes

    hook = shlex.split(args.hook_cmd, posix=os.name != "nt")
    try:
        files = fixes.transcripts(args.transcript)
        if args.sample or args.windows:
            if not args.out:
                print("hook-fixes: --sample and --windows need --out", file=sys.stderr)
                sys.exit(2)
            n = fixes.sample(files, hook, Path(args.out), fixes_n=args.sample, windows_n=args.windows,
                             window_lines=args.window_lines, seed=args.seed)
            print(f"{n} rows from {len(files)} transcripts written to {args.out}")
            sys.exit(0)
        labels = fixes.load_labels(Path(args.labels)) if args.labels else []
        rep = fixes.score(fixes.detect(files, hook), labels, tolerance=args.tolerance)
    except (OSError, ValueError, subprocess.SubprocessError) as e:
        print(f"hook-fixes: {e}", file=sys.stderr)
        sys.exit(2)
    print(json.dumps(rep) if args.json else fixes.format_report(rep, len(files)))
    low = args.min_recall is not None and (rep["recall"] is None or rep["recall"] < args.min_recall)
    high = args.max_false is not None and (rep["false_rate"] is None or rep["false_rate"] > args.max_false)
    sys.exit(1 if low or high else 0)


def cmd_hook_fit(args):
    """What the prepared hook's admission would do at the calls two readers already labelled (#339)."""
    import shlex
    import shutil
    import tempfile
    from contextlib import contextmanager

    from .eval import fit
    from .eval import lesson_labels as ll

    if not args.hook_cmd or not args.labels:
        print("hook-fit: give --labels FILE and --hook-cmd BIN", file=sys.stderr)
        sys.exit(2)
    try:
        files = ll.transcripts(args.transcript)
        pts = fit.points(files, ll.load_labels(Path(args.labels)))
    except (OSError, ValueError) as e:
        print(f"hook-fit: {e}", file=sys.stderr)
        sys.exit(2)

    label = [args.store]

    @contextmanager
    def served():
        if not args.store or args.store.startswith(("http://", "https://")):
            yield args.store
            return
        from psycopg.conninfo import conninfo_to_dict, make_conninfo

        from .eval import paired
        engine = args.engine_bin or shutil.which("mcm-engine") or "mcm-engine"
        template = conninfo_to_dict(args.store)["dbname"]
        label[0] = f"a copy of the database {template}"
        with paired.scratch_kb(make_conninfo(args.store, dbname="postgres"), template,
                               engine, Path(tempfile.mkdtemp(prefix="hook-fit-"))) as url:
            yield url

    with served() as url:
        rows = fit.replay(pts, shlex.split(args.hook_cmd, posix=os.name != "nt"), kb_url=url)
    rep = {"store": label[0], **fit.report(rows)}
    if args.out:
        out = Path(args.out)
        out.mkdir(parents=True, exist_ok=True)
        (out / "rows.jsonl").write_text("".join(json.dumps(r, ensure_ascii=False, sort_keys=True) + "\n" for r in rows),
                                        encoding="utf-8", newline="\n")
        (out / "report.json").write_text(json.dumps(rep, indent=1) + "\n", encoding="utf-8", newline="\n")
    print(json.dumps(rep) if args.json else fit.format_report(rep))
    sys.exit(0)


def cmd_hook_lesson_labels(args):
    """Candidate rules for a followed lesson, scored against two readers' labels (#336)."""
    from .eval import lesson_labels as ll

    try:
        files = ll.transcripts(args.transcript)
        found = ll.windows_of(files, window=args.window)
        labels = ll.load_labels(Path(args.labels)) if args.labels else []
    except (OSError, ValueError) as e:
        print(f"hook-lesson-labels: {e}", file=sys.stderr)
        sys.exit(2)
    rep = ll.score(found, labels)
    print(json.dumps(rep) if args.json else ll.format_report(rep, len(files)))
    sys.exit(1 if args.labels and not any(r["passes"] for r in rep["rules"].values()) else 0)


def cmd_hook_picture(args):
    """Sample transcript points to label, or score the hook's session picture against labels (#296)."""
    import shlex

    from .eval import picture as pic

    try:
        if args.sample:
            if not args.transcript or not args.out:
                print("hook-picture: --sample needs --out and at least one transcript", file=sys.stderr)
                sys.exit(2)
            files = []
            for p in map(Path, args.transcript):
                files.extend(sorted(p.glob("*.jsonl")) if p.is_dir() else [p])
            points = pic.sample(files, per_session=args.sample, seed=args.seed)
            Path(args.out).write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in points),
                                      encoding="utf-8", newline="\n")
            print(f"{len(points)} points from {len(files)} transcripts written to {args.out}")
            return
        if not args.labels or not args.hook_cmd:
            print("hook-picture: give --sample N --out FILE TRANSCRIPT..., or --labels FILE --hook-cmd CMD",
                  file=sys.stderr)
            sys.exit(2)
        rows = pic.load_labels(Path(args.labels))
    except (OSError, ValueError) as e:
        print(f"hook-picture: {e}", file=sys.stderr)
        sys.exit(2)
    rep = pic.score(rows, shlex.split(args.hook_cmd, posix=os.name != "nt"))
    print(json.dumps(rep) if args.json else pic.format_report(rep))
    short = ((args.min_phase is not None and (rep["phase_agreement"] or 0.0) < args.min_phase)
             or (args.min_failing is not None and (rep["failing_agreement"] or 0.0) < args.min_failing))
    sys.exit(1 if short else 0)


def _package_version() -> str:
    from importlib.metadata import PackageNotFoundError, version
    try:
        return version("mcm-engine")
    except PackageNotFoundError:
        return "0.0.0"


def cmd_hook_build(args):
    """Cross-compile the Go hook and write its checksums (#294)."""
    from . import hookbin

    targets = [hookbin.host_target()] if args.host_only else hookbin.TARGETS
    try:
        built = hookbin.build(Path(args.src), Path(args.out), version=args.version or _package_version(),
                              targets=targets)
    except hookbin.HookBinaryError as e:
        print(f"hook-build: {e}", file=sys.stderr)
        sys.exit(1)
    for p in built:
        print(p)


def _replay_store(args):
    """The store a replay runs against: the URL given, or a scratch copy of a Postgres template."""
    import shutil
    import tempfile
    from contextlib import contextmanager

    @contextmanager
    def given():
        yield args.kb_url

    if args.kb_url:
        return given()
    from .eval import paired
    engine = args.engine_bin or shutil.which("mcm-engine") or "mcm-engine"
    return paired.scratch_kb(args.kb_dsn, args.kb_template, engine, Path(tempfile.mkdtemp(prefix="hook-prepared-")))


def cmd_hook_prepared(args):
    """Replay: at each search an agent made, did the hook's prepared candidates hold what it found (#297)."""
    import shlex

    from .eval import prepared as prep

    if not args.hook_cmd or not (args.kb_url or (args.kb_dsn and args.kb_template)):
        print("hook-prepared: give --hook-cmd BIN and a store: --kb-url URL, or --kb-dsn DSN --kb-template NAME",
              file=sys.stderr)
        sys.exit(2)
    if args.rounds < 0 or (args.ask_max is not None and (args.ask_max < 0 or not args.rounds)):
        print("hook-prepared: --ask-max N (0 or more) is read only with --rounds N (1 or more)", file=sys.stderr)
        sys.exit(2)
    hook = shlex.split(args.hook_cmd, posix=os.name != "nt")
    if args.battery:
        from .eval import paired
        from .hooks.mcp_http import call_tools
        try:
            tasks = paired.load_battery(Path(args.battery))
        except (OSError, ValueError) as e:
            print(f"hook-prepared: {e}", file=sys.stderr)
            sys.exit(2)
        with _replay_store(args) as url:
            for t in tasks:
                for s in t.seed:
                    call_tools(url, [(s["tool"], s["args"])], timeout=60)
            if args.answers:
                rep = prep.battery_admission(tasks, json.loads(Path(args.answers).read_text(encoding="utf-8")),
                                             hook, kb_url=url)
            else:
                rep = prep.battery_recall(tasks, hook, kb_url=url, first_lookup=bool(args.rounds), ask_max=args.ask_max)
        if args.json:
            print(json.dumps(rep))
        elif args.answers:
            print(f"offered a write of each task's answer, the hook showed the task's seed: "
                  f"{rep['seed_shown']} of {rep['tasks']} (seed among candidates: {rep['seed_in_candidates']})")
            print(f"other entries shown across those writes: {rep['others_shown']}; "
                  f"entries shown with the seed withheld: {rep['shown_without_seed']}")
            for r in rep["rows"]:
                if not r["seed_shown"]:
                    print(f"  not shown {r['task']} ({r['file']}): seed score {r['seed_score']}, best other {r['best_other']}")
            sys.exit(1 if args.min_recall is not None and rep["seed_shown"] < args.min_recall * max(rep["tasks"], 1) else 0)
        else:
            print(f"candidates prepared from the prompt held the task's seed: {rep['held']} of {rep['tasks']}")
            for m in rep["missed"]:
                print(f"  missed {m['task']}: {', '.join(m['queries'])}")
        sys.exit(1 if args.min_recall is not None and rep["held"] < args.min_recall * max(rep["tasks"], 1) else 0)
    try:
        if args.points:
            points = prep.load_points(Path(args.points))
        else:
            files = []
            for p in map(Path, args.transcript):
                files.extend(sorted(p.glob("*.jsonl")) if p.is_dir() else [p])
            if not files:
                raise ValueError("no transcripts given")
            points = [t for f in files for t in prep.targets(f)]
            if not points:
                print(f"no searches that found anything in {len(files)} transcripts")
                return
        points = prep.sample(points, args.sample, seed=args.seed)
        if args.save_points:
            Path(args.save_points).write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in points),
                                              encoding="utf-8", newline="\n")
    except (OSError, ValueError) as e:
        print(f"hook-prepared: {e}", file=sys.stderr)
        sys.exit(2)

    with _replay_store(args) as url:
        rep = prep.score(points, hook, kb_url=url, top=args.top, rounds=args.rounds, ask_max=args.ask_max)
    if args.json:
        print(json.dumps(rep))
    else:
        print(prep.format_report(rep))
    sys.exit(1 if args.min_recall is not None and (rep["recall"] or 0.0) < args.min_recall else 0)


def cmd_hook_marketplace(args):
    """Write the marketplace file the repository serves (#304)."""
    from . import hookbin

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(hookbin._json_bytes(hookbin.repo_marketplace(args.version or _package_version())))
    print(out)


def cmd_hook_plugin(args):
    """Package the Go hook as one Claude Code plugin per target (#304)."""
    from . import hookbin

    try:
        zips = hookbin.plugin_build(Path(args.src), Path(args.out), version=args.version or _package_version(),
                                    targets=hookbin.parse_targets(args.targets), base_url=args.base_url,
                                    wake=args.wake, dist=Path(args.dist) if args.dist else None)
    except hookbin.HookBinaryError as e:
        print(f"hook-plugin: {e}", file=sys.stderr)
        sys.exit(1)
    for p in zips:
        print(p)


def cmd_hook_switches(args):
    """Every stage switch of the hook: its default and whether its acceptance is met (#304)."""
    from . import hookbin

    try:
        stages = hookbin.switches(Path(args.src))["stages"]
    except hookbin.HookBinaryError as e:
        print(f"hook-switches: {e}", file=sys.stderr)
        sys.exit(1)
    print(json.dumps(stages, indent=2) if args.json else hookbin.format_switches(stages))


def cmd_hook_bench(args):
    """Time every hook command with no server (#294)."""
    import shlex

    from . import hookbin

    try:
        if args.dist:
            cmd = [str(Path(args.dist) / hookbin.asset_name(*hookbin.host_target()))]
        else:
            cmd = shlex.split(args.hook_cmd) if args.hook_cmd else [sys.executable, "-m", "mcm_engine.cli"]
        rep = (hookbin.bench_link(cmd, runs=args.runs) if args.link
               else hookbin.bench(cmd, runs=args.runs, cognition=args.cognition))
    except hookbin.HookBinaryError as e:
        print(f"hook-bench: {e}", file=sys.stderr)
        sys.exit(2)
    if args.json:
        print(json.dumps(rep))
    elif args.link:
        print(hookbin.format_link(rep, args.budget_ms))
    else:
        print(hookbin.format_bench(rep, args.budget_ms, hookbin.start_ms(cmd, runs=args.runs)))
    sys.exit(1 if args.budget_ms is not None and hookbin.over_budget(rep, args.budget_ms) else 0)


def cmd_install_hook(args):
    """Install the Go hook binary for this machine and print the settings that use it (#294)."""
    from . import hookbin

    if args.plain and (args.prepared or args.wake):
        print("install-hook: --plain goes with neither --prepared nor --wake", file=sys.stderr)
        sys.exit(2)
    dest = Path(args.dir).expanduser() if args.dir else Path.home() / ".local" / "bin"
    try:
        path = hookbin.install(dest, version=args.version or _package_version(),
                               from_dir=Path(args.from_dir) if args.from_dir else None)
    except hookbin.HookBinaryError as e:
        print(f"install-hook: {e}", file=sys.stderr)
        sys.exit(1)
    print(f"installed {path}\nhooks block for settings.json:")
    print(json.dumps(hookbin.settings_snippet(path, prepared=not args.plain, wake=args.wake), indent=2))
    print("\n" + hookbin.link_guidance(path, hookbin.link_state(path)), file=sys.stderr)


def cmd_paired_eval(args):
    """Run the live paired eval of the retrieval hooks, or report stored rows (#168)."""
    import shutil
    from functools import partial
    from .eval import paired

    out = Path(args.out)
    tasks = paired.load_battery(args.battery)
    memory = {t.id: t.memory for t in tasks}
    arms = args.arms.split(",")
    wanted = args.tasks.split(",") if args.tasks else list(memory)
    unknown = [a for a in arms if a not in paired.ARMS] + [t for t in wanted if t not in memory]
    if unknown:
        print(f"paired-eval does not know: {', '.join(unknown)}", file=sys.stderr)
        sys.exit(2)
    tasks = [t for t in tasks if t.id in wanted]
    if args.report_only:
        rows = list(paired._load_rows(out / "results.jsonl").values())
    else:
        if not args.kb_dsn or not args.kb_template:
            print("paired-eval needs --kb-dsn and --kb-template to run", file=sys.stderr)
            sys.exit(2)
        engine = args.engine_bin or shutil.which("mcm-engine") or "mcm-engine"
        kb = partial(paired.scratch_kb, args.kb_dsn, args.kb_template, engine, out / "kb")

        def show(row):
            print(f"{row['task']} {row['arm']} rep {row['rep']}: "
                  f"{row.get('error') or ('pass' if row.get('success') else 'fail')}, "
                  f"{row.get('turns', 0)} turns, ${row.get('cost_usd', 0.0):.2f}", flush=True)

        rows = paired.run(tasks, arms, out=out, kb=kb, repeats=args.repeats,
                          seed=args.seed, max_total_usd=args.max_total_usd, on_row=show,
                          claude_bin=args.claude_bin, engine_bin=engine, model=args.model,
                          timeout=args.timeout, max_budget_usd=args.max_budget_usd,
                          work_root=Path(args.work_root).expanduser() if args.work_root else None,
                          clean_control=args.clean_control, hook_bin=args.hook_bin,
                          keep_sessions=args.keep_sessions)
    found = paired.traps(rows)
    if args.json:
        print(json.dumps({**paired.summarize(rows), "traps": found}, indent=1))
    else:
        print(paired.format_report(rows, memory))
        if found:
            print(paired.format_traps(found))
    if args.min_traps and sum(t["trap"] for t in found.values()) < args.min_traps:
        sys.exit(1)


def cmd_knob_sweep(args):
    """Score ranking weights and the search gate against click labels (#168)."""
    import json as _json
    from datetime import datetime, timezone
    from .config import load_config
    from .eval.click_labels import load
    from .eval.knob_sweep import Harness, answerable, format_report, sweep, threshold_curve
    from .server import MCMServer

    project_root = Path(args.project_root) if args.project_root else None
    config = load_config(config_path=Path(args.config) if args.config else None,
                         project_root=project_root)
    server = MCMServer(config, project_root=project_root or Path.cwd())
    as_of = (datetime.fromisoformat(args.as_of).replace(tzinfo=timezone.utc)
             if args.as_of else None)
    h = Harness(server, limit=args.limit, as_of=as_of)
    every = load(args.labels)
    labels = answerable(h, every)
    rep = sweep(h, labels, seed=args.seed)
    rep["store"] = str(server.ctx.storage.identity)
    rep["labels_in_file"] = len(every)
    rep["gate"] = threshold_curve(h, labels)
    if args.json:
        print(_json.dumps(rep, indent=2))
    else:
        print(f"{rep['store']}: {len(labels)} of {len(every)} labels point at an entry in this store")
        print(format_report(rep, rep["gate"]))


def cmd_replay_eval(args):
    """Replay Claude Code transcripts through candidate retrieval-trigger
    policies and print a weighted FN/FP report (issue #160)."""
    import json as _json
    from .eval.replay import default_policies, evaluate_sessions, should_retrieve
    from .eval.trace_transcript import load_transcript

    sessions, seen = [], set()
    for path in args.transcript:
        try:
            sessions.append(load_transcript(path, seen))
        except OSError as e:
            print(f"error: cannot read transcript {path}: {e}", file=sys.stderr)
            sys.exit(2)
    trace = [e for s in sessions for e in s]
    if not trace:
        print(_json.dumps({"error": "no tool-call events parsed", "events": 0}))
        return

    kb = None
    if args.kb:
        from .config import load_config
        from .eval.kb_oracle import kb_oracle, label_traces
        from .server import MCMServer
        project_root = Path(args.project_root) if args.project_root else None
        config = load_config(config_path=Path(args.config) if args.config else None,
                             project_root=project_root)
        server = MCMServer(config, project_root=project_root or Path.cwd())
        kb = {"kb_labeled": label_traces(sessions, kb_oracle(server)),
              "kb_store": str(server.ctx.storage.identity)}
        kb["kb_positive"] = sum(1 for e in trace if e.kb_has_hit)

    scores = evaluate_sessions(
        sessions, default_policies(),
        fn_weight=args.fn_weight, fp_weight=args.fp_weight,
        failure_multiplier=args.failure_multiplier,
    )
    unlabeled = scores[0].unlabeled
    conseq = [e for e in trace if e.consequential]
    report = {
        "sessions": len(sessions),
        "events": len(trace),
        "consequential": len(conseq),
        "consequential_unlabeled": sum(1 for e in conseq if should_retrieve(e) is None),
        "lookups": sum(1 for e in trace if e.looked_up),
        "failures": sum(1 for e in trace if e.led_to_failure),
        "unlabeled": unlabeled,
        "unlabeled_share": round(unlabeled / len(trace), 3),
        "note": "fp counts fires on labeled events only; fires_unlabeled is not judged",
        "fn_weight": args.fn_weight,
        "policies": [s.as_dict() for s in scores],
        "best_by_weighted_cost": min(scores, key=lambda s: s.weighted_cost).name,
    }
    report.update(kb or {})
    print(_json.dumps(report, indent=2))


def _collect_remote_spans(groups, *, strict: bool = True) -> list[dict]:
    """Client side of remote ingest (#72): extract rule-like spans locally from
    the already-walked ingester rows. Pure/corpus-free — only the spans that
    pass the rule-likeness gate are kept, so we ship candidates, never whole
    files. ``strict`` selects the gate (issue #80): True keeps the tight
    normative-marker gate; False also admits descriptive-but-substantive spans
    so a downstream adjudicator, not the gate, decides."""
    from .ingest import rulesift

    spans: list[dict] = []
    for ing, rows in groups:
        raw_code = ing.name == "text-dir"
        for row in rows:
            detail = getattr(row, "detail", "") or ""
            for span in rulesift.extract_spans(detail, raw_code=raw_code):
                if rulesift.passes_gate(span, strict=strict):
                    spans.append({"text": span, "source_topic": getattr(row, "topic", "")})
    return spans


_REMOTE_ATTEMPTS = 4
_sleep = time.sleep  # indirection so tests can neutralize backoff


class _RemoteAuthError(Exception):
    """A 4xx (auth / malformed) — not transient. Abort the run, don't retry."""


class _RemoteTimeout(Exception):
    """A per-batch timeout tripped — split the batch and retry (issue #75)."""


class _RemoteBatchError(Exception):
    """A batch that failed permanently after retries — skip it, fail-open."""


def _remote_endpoint(project_root):
    """(url, headers) for the remote KB, or (None, {}). Indirection for tests."""
    from .hooks.mcp_enforcement import _mcp_http_endpoint

    return _mcp_http_endpoint(project_root or Path.cwd())


def _sift_remote_call(url, spans, *, headers=None, timeout=None, strict=True):
    """Call the remote sift_candidates tool. Indirection so tests stub transport.

    Only sends `strict` when it departs from the server default (issue #80), so a
    strict (default) run ships the exact same payload as before and still works
    against a server that predates the toggle."""
    from .hooks.mcp_enforcement import mcp_http_call_tool

    arguments: dict = {"candidates": spans}
    if not strict:
        arguments["strict"] = False
    return mcp_http_call_tool(
        url, "sift_candidates", arguments, headers=headers, timeout=timeout)


def _span_hash(span) -> str:
    h = hashlib.sha1()
    h.update((span.get("text", "") + "\x00" + span.get("source_topic", "")).encode("utf-8"))
    return h.hexdigest()


def _chunk(seq, n):
    step = max(1, n)
    for i in range(0, len(seq), step):
        yield seq[i:i + step]


def _classify_remote_error(exc) -> str:
    """Classify a transport failure, unwrapping ExceptionGroup / __cause__:
    'timeout' | 'transient' (retry) | 'auth' (abort) | 'other' (skip batch)."""
    import asyncio

    try:
        import httpx
    except Exception:
        httpx = None

    stack = [exc]
    seen: set = set()
    while stack:
        e = stack.pop()
        if id(e) in seen:
            continue
        seen.add(e)
        if isinstance(e, asyncio.TimeoutError):
            return "timeout"
        if httpx is not None:
            if isinstance(e, httpx.TimeoutException):
                return "timeout"
            if isinstance(e, httpx.HTTPStatusError):
                code = e.response.status_code
                if 400 <= code < 500:
                    return "auth"
                if 500 <= code < 600:
                    return "transient"
            if isinstance(e, httpx.TransportError):
                return "transient"
        for attr in ("exceptions", "__cause__", "__context__"):
            v = getattr(e, attr, None)
            if isinstance(v, (list, tuple)):
                stack.extend(v)
            elif v is not None:
                stack.append(v)
    return "other"


def _backoff(attempt: int) -> float:
    return min(8.0, 0.5 * (2 ** (attempt - 1)))


def _sift_batch_retry(url, headers, batch, timeout, *, strict=True):
    """Sift one batch with retry-on-transient. Returns the result text, or raises
    _RemoteAuthError (abort) / _RemoteTimeout (split) / _RemoteBatchError (skip)."""
    attempt = 0
    while True:
        attempt += 1
        try:
            return _sift_remote_call(
                url, batch, headers=headers, timeout=timeout, strict=strict)
        except (_RemoteAuthError, _RemoteTimeout, _RemoteBatchError):
            raise
        except BaseException as e:
            kind = _classify_remote_error(e)
            if kind == "auth":
                raise _RemoteAuthError(str(e) or "4xx")
            if kind == "timeout":
                raise _RemoteTimeout(str(e) or "timeout")
            if kind == "transient" and attempt < _REMOTE_ATTEMPTS:
                _sleep(_backoff(attempt))
                continue
            raise _RemoteBatchError(str(e) or type(e).__name__)


def _ingest_state_path(project_root) -> Path:
    root = Path(project_root) if project_root else Path.cwd()
    return root / ".mcm-engine" / "ingest-state.json"


_INGEST_STATE_TTL_S = 7 * 86400


def _ingest_key(source: str, url: str, strict: bool) -> str:
    return f"{source}|{url}|{'strict' if strict else 'loose'}"


def _load_ingest_state(path: Path, source_key: str) -> set:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        expired = time.time() - float(data.get("saved_at", 0)) > _INGEST_STATE_TTL_S
        if isinstance(data, dict) and data.get("source") == source_key and not expired:
            return set(data.get("done", []))
    except Exception:
        pass
    return set()


def _save_ingest_state(path: Path, source_key: str, done: set) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps({"source": source_key, "saved_at": time.time(), "done": sorted(done)}),
            encoding="utf-8")
    except Exception:
        pass


def _clear_ingest_state(path: Path) -> None:
    try:
        path.unlink()
    except Exception:
        pass


def _ingest_remote(groups, project_root, raw_total: int, *, source_key: str,
                   batch_size: int = 5, batch_timeout: float = 30.0,
                   strict: bool = True) -> None:
    spans = _collect_remote_spans(groups, strict=strict)
    gate = "strict (normative)" if strict else "loose (descriptive ok)"
    print("# mode:     remote sift (spans -> sift_candidates over MCP)", file=sys.stderr)
    print(f"# gate:     {gate}", file=sys.stderr)
    print(f"# funnel:   {raw_total} raw candidates -> {len(spans)} rule-like span(s)",
          file=sys.stderr)
    if not spans:
        print("# result:   nothing rule-shaped to sift", file=sys.stderr)
        return
    url, headers = _remote_endpoint(project_root)
    if not url:
        print("error: --remote needs an MCP HTTP endpoint — set MCM_MCP_URL or a "
              "`type: http` server in .mcp.json", file=sys.stderr)
        sys.exit(2)
    print(f"# server:   {url}", file=sys.stderr)

    source_key = _ingest_key(source_key, url, strict)
    state_path = _ingest_state_path(project_root)
    done = _load_ingest_state(state_path, source_key)
    pending = [s for s in spans if _span_hash(s) not in done]
    if len(pending) < len(spans):
        print(f"# resume:   {len(spans) - len(pending)} span(s) already sifted — skipping",
              file=sys.stderr)
    if not pending:
        print("# result:   nothing new to sift (all done in a prior run)", file=sys.stderr)
        _clear_ingest_state(state_path)
        return

    stack = list(reversed(list(_chunk(pending, batch_size))))
    print(f"# batches:  up to {batch_size} span(s) each, {batch_timeout:.0f}s timeout",
          file=sys.stderr)
    print(file=sys.stderr)

    n = 0
    failed_topics: list[str] = []
    while stack:
        batch = stack.pop()
        n += 1
        try:
            result = _sift_batch_retry(
                url, headers, batch, batch_timeout, strict=strict)
        except _RemoteAuthError as e:
            print(f"error: authentication failed ({e}) — set MCM_MCP_TOKEN or a "
                  "`headers` block in .mcp.json", file=sys.stderr)
            _save_ingest_state(state_path, source_key, done)
            sys.exit(1)
        except _RemoteTimeout:
            if len(batch) > 1:
                mid = len(batch) // 2
                stack.append(batch[mid:])
                stack.append(batch[:mid])  # popped next
                print(f"# batch {n}: timed out — split into "
                      f"{mid}+{len(batch) - mid} span(s)", file=sys.stderr)
                n -= 1
                continue
            failed_topics.append(batch[0].get("source_topic", "?"))
            print(f"# batch {n}: single span timed out — skipped "
                  f"({batch[0].get('source_topic', '?')})", file=sys.stderr)
            continue
        except _RemoteBatchError as e:
            failed_topics.extend(s.get("source_topic", "?") for s in batch)
            print(f"# batch {n}: failed after retries — skipped ({e})", file=sys.stderr)
            continue
        for s in batch:
            done.add(_span_hash(s))
        _save_ingest_state(state_path, source_key, done)
        print(result)
        print(f"# batch {n}: ok ({len(batch)} span(s)), {len(stack)} batch(es) left",
              file=sys.stderr)

    if failed_topics:
        print(f"# done with {len(failed_topics)} permanently-failed span(s); "
              f"re-run --remote to resume: {failed_topics}", file=sys.stderr)
        sys.exit(1)
    _clear_ingest_state(state_path)
    print("# done:     all batches sifted", file=sys.stderr)


def cmd_ingest(args):
    """Surface candidates from an external source for agent evaluation.

    Default mode (curated): emits candidate blocks to stdout. NO DB writes.
    The agent reads each candidate and decides — via the same methods used
    at session-end — whether it's a new finding (`add_knowledge`), a rule
    (`add_rule`), an anti-pattern (`add_negative`), or nothing worth storing.

    --bulk mode: skips per-item evaluation and upserts every candidate
    directly through the configured storage backend. Use only when the
    source IS your declared authoritative corpus (e.g. an Obsidian vault
    you've already accepted as canonical). The default refuses to bulk-load
    because the resulting noise drowns the high-signal KB.

    Idempotent in either mode (--bulk dedups on topic+kind; default mode
    leaves the decision to the agent's add_* calls, which dedup themselves).
    """
    from .config import load_config
    from .ingest import (
        NoMatchingIngester,
        UnknownIngester,
        find_all as find_ingesters,
        registered as list_registered,
    )
    from .wiring import build_verified_context

    if args.list_types:
        names = [cls.name for cls in list_registered()]
        if not names:
            print("(no ingesters registered)")
        for n in names:
            print(n)
        return

    if not args.source:
        print("error: source path required (or pass --list-types)", file=sys.stderr)
        sys.exit(2)

    project_root = Path(args.project_root) if args.project_root else Path.cwd()
    config_path = Path(args.config) if args.config else None
    config = load_config(config_path=config_path, project_root=project_root)

    resolved_db = _wire_embedded_db_paths(config, project_root)

    try:
        ingesters = find_ingesters(args.source, explicit_name=args.type)
    except (UnknownIngester, NoMatchingIngester) as e:
        print(f"ingest: {e}", file=sys.stderr)
        sys.exit(2)

    if getattr(args, "remote", False) and (args.bulk or args.auto or args.adjudicate):
        print("error: --remote is a curated remote sift (over MCP); it is "
              "incompatible with --bulk / --auto / --adjudicate", file=sys.stderr)
        sys.exit(2)
    if args.rules and args.bulk:
        print("error: --rules and --bulk are incompatible (rules mode is "
              "curated / no-write)", file=sys.stderr)
        sys.exit(2)
    if args.auto and args.bulk:
        print("error: --auto and --bulk are incompatible", file=sys.stderr)
        sys.exit(2)
    if args.auto and args.adjudicate:
        print("error: --auto and --adjudicate are incompatible (--auto runs the "
              "model itself; --adjudicate delegates to your agent)", file=sys.stderr)
        sys.exit(2)

    # --auto needs a configured adjudicator; fail fast before sifting.
    auto_adjudicator = None
    if args.auto:
        from .ingest import adjudicate as _adj
        try:
            auto_adjudicator = _adj.build_adjudicator(config)
        except ValueError as e:
            print(f"error: {e}", file=sys.stderr)
            sys.exit(2)
        if auto_adjudicator is None:
            print("error: --auto needs a configured [adjudicator] in "
                  "mcm-engine.yaml (provider / base_url / model).", file=sys.stderr)
            sys.exit(2)

    skip = set(args.skip.split(",")) if args.skip else None
    opts = {
        "kind": args.kind,
        "project": args.project,
        "skip": skip,
    }

    # Union ingestion (#53): walk EVERY matching ingester in precedence order,
    # accumulating the extensions each one owns and handing that set to the
    # lower-precedence ones so no file is surfaced twice. Streamers are cheap
    # generators, but `--bulk` needs counts and `--offset`/`--batch` needs
    # slicing, so we materialize per ingester.
    groups: list[tuple[Any, list]] = []
    claimed_ext: set[str] = set()
    for ing in ingesters:
        ing_opts = {**opts, "exclude_extensions": frozenset(claimed_ext)}
        rows = list(ing.stream(args.source, ing_opts))
        groups.append((ing, rows))
        claimed_ext |= set(ing.owned_extensions())

    # Flatten with a precedence-preserving dedup on (topic, kind): if two
    # ingesters somehow yield the same entry, the higher-precedence one wins.
    candidates = []
    _seen_topics: set[tuple[str, str]] = set()
    for _ing, rows in groups:
        for row in rows:
            key = (row.topic, row.kind or "")
            if key in _seen_topics:
                continue
            _seen_topics.add(key)
            candidates.append(row)
    raw_total = len(candidates)

    # --remote (#72): the KB is a remote MCP server and the code is local. Walk +
    # extract + gate here; ship only the rule-like spans to the sift_candidates
    # tool, which bands them against the live corpus. No local DB is touched — the
    # branch returns before build_verified_context.
    if getattr(args, "remote", False):
        _ingest_remote(
            groups, project_root, raw_total, source_key=str(args.source),
            batch_size=args.remote_batch, batch_timeout=args.remote_batch_timeout,
            strict=not getattr(args, "remote_loose", False))
        return

    # --rules: run the mechanical funnel, then page over the SURVIVORS (not the
    # raw files) — the whole point is that far fewer things come out than went in.
    existing_by_id: dict[int, str] = {}
    ctx = None
    if args.rules or args.auto:
        from .ingest import rulesift
        from .wiring import build_verified_context

        _ensure_embedded_schema(config)
        ctx = build_verified_context(config)
        existing = rulesift.load_existing_rules(ctx.storage)
        existing_by_id = dict(existing)
        # Each ingester carries its own extraction mode: text-dir yields whole
        # source files (raw_code), curated ingesters yield prose/docstrings.
        items = rulesift.sift_groups(
            [(rows, ing.name == "text-dir") for ing, rows in groups],
            existing,
        )
    else:
        items = candidates

    total = len(items)
    start = max(0, args.offset)
    end = total if args.bulk else min(start + args.batch, total)
    window = items[start:end]

    print(f"# ingester: {', '.join(ing.name for ing, _ in groups)}", file=sys.stderr)
    print(f"# source:   {args.source}", file=sys.stderr)
    if ctx is not None:
        # Always surface which store the funnel bands/commits against — the
        # thing whose absence let the two-DB split go unnoticed (stray-db).
        print(f"# store:    {ctx.storage.identity}", file=sys.stderr)
    if args.auto:
        print(f"# mode:     auto (model adjudication -> writes)", file=sys.stderr)
        print(f"# funnel:   {raw_total} raw candidates -> {total} rule candidates", file=sys.stderr)
    elif args.rules:
        _mode = "rules + adjudicate (request for the agent)" if args.adjudicate else "rules (curated funnel — no writes)"
        print(f"# mode:     {_mode}", file=sys.stderr)
        print(f"# funnel:   {raw_total} raw candidates -> {total} rule candidates", file=sys.stderr)
        print(f"# showing:  {start + 1}-{end} of {total}", file=sys.stderr)
        if end < total:
            print(f"# next:     --offset {end} --batch {args.batch}", file=sys.stderr)
    elif args.bulk:
        print(f"# total:    {total} candidates", file=sys.stderr)
        print(f"# mode:     --bulk (writes to {resolved_db})", file=sys.stderr)
        if args.dry_run:
            print(f"# dry-run:  yes (no writes)", file=sys.stderr)
    else:
        print(f"# total:    {total} candidates", file=sys.stderr)
        print(f"# mode:     curated (no writes — agent decides per candidate)", file=sys.stderr)
        print(f"# showing:  {start + 1}-{end} of {total}", file=sys.stderr)
        if end < total:
            print(f"# next:     --offset {end} --batch {args.batch}", file=sys.stderr)
    print(file=sys.stderr)

    if args.auto:
        _ingest_auto(items, existing_by_id, config, ctx, auto_adjudicator,
                     project_root=project_root, batch=args.batch)
    elif args.rules and args.adjudicate:
        from .ingest import adjudicate
        print(adjudicate.render_request(window, existing_by_id))
    elif args.rules:
        _ingest_emit_rules(window, start_index=start, total=total)
    elif args.bulk:
        _ingest_bulk(window, config, dry_run=args.dry_run, total=total)
    else:
        _ingest_emit(window, start_index=start, total=total)

    # Post-stream report: each ingester can surface observations (extension
    # counts, AST-upgrade suggestions, etc.) to stderr. Optional method;
    # absent or empty → no report. In union mode every ingester that ran
    # gets to report.
    for ing, _rows in groups:
        report_fn = getattr(ing, "report", None)
        if callable(report_fn):
            text = report_fn()
            if isinstance(text, str) and text.strip():
                print(file=sys.stderr)
                print(text, file=sys.stderr)


def _ingest_emit(window, *, start_index: int, total: int) -> None:
    """Curated mode: emit each candidate as a delimited block on stdout.
    The agent reads, evaluates, and calls add_knowledge / add_rule /
    add_negative selectively. No writes happen from here."""
    for offset, row in enumerate(window):
        idx = start_index + offset + 1
        print(f"=== candidate {idx}/{total} ===")
        print(f"topic: {row.topic}")
        if row.tags:
            print(f"tags: {row.tags}")
        if row.project:
            print(f"suggested_project: {row.project}")
        if row.kind:
            print(f"suggested_kind: {row.kind}")
        print(f"summary: {row.summary}")
        print()
        if row.detail:
            print(row.detail.rstrip())
        print()


def _ingest_emit_rules(window, *, start_index: int, total: int) -> None:
    """Rules mode: emit each surviving rule candidate as a delimited block,
    tagged with its novelty band. REFINE candidates name the existing rule they
    refine. No writes — the agent (or, later, the adjudicator) decides."""
    for offset, cand in enumerate(window):
        idx = start_index + offset + 1
        print(f"=== rule-candidate {idx}/{total} [{cand.band.value}] ===")
        print(f"source: {cand.source_topic}")
        print(f"band: {cand.band.value}")
        if cand.matched_rule_id is not None:
            print(f"refines_rule: {cand.matched_rule_id}")
        print("text:")
        print(cand.text.rstrip())
        print()


def _wire_embedded_db_paths(config, project_root: Path) -> Path:
    """Resolve db_path against project_root and pre-populate the embedded
    adapters' storage_options.db_path so build_context sees an absolute path —
    the same wiring fix MCMServer does in server.py. Returns the resolved path."""
    resolved_db = config.resolve_db_path(project_root)
    backends = config.backends
    for axis_name, axis_opts in (
        ("storage", backends.storage_options),
        ("counters", backends.counters_options),
        ("search", backends.search_options),
    ):
        if getattr(backends, axis_name) == "embedded" and "db_path" not in axis_opts:
            axis_opts["db_path"] = str(resolved_db)
    return resolved_db


def cmd_apply_rules(args):
    """Apply adjudication verdicts (JSON from `ingest --rules --adjudicate`) to
    the KB. Backend-agnostic: writes through the configured storage, whatever it
    is and wherever it lives. This is the commit half of the harness-delegation
    loop and the same path a standalone (Slice 3) adjudicator will feed."""
    from .config import load_config
    from .ingest import adjudicate
    from .wiring import build_verified_context

    project_root = Path(args.project_root) if args.project_root else Path.cwd()
    config = load_config(
        config_path=Path(args.config) if args.config else None,
        project_root=project_root,
    )
    _wire_embedded_db_paths(config, project_root)

    if args.file == "-":
        text = sys.stdin.read()
    else:
        text = Path(args.file).read_text(encoding="utf-8")

    try:
        verdicts = adjudicate.parse_verdicts(text)
    except ValueError as e:
        print(f"apply-rules: {e}", file=sys.stderr)
        sys.exit(2)

    _ensure_embedded_schema(config)
    ctx = build_verified_context(config)
    print(f"# store: {ctx.storage.identity}", file=sys.stderr)
    report = adjudicate.commit_verdicts(
        ctx.storage, ctx.counters, verdicts,
        actor=args.actor or "ingest",
        source_repo=args.source_repo or "",
        source_ref=args.source_ref or "",
        source_commit=args.source_commit or "",
    )
    print(
        f"applied: created={report.created}, superseded={report.superseded}, "
        f"reinforced={report.reinforced}, rejected={report.rejected}, "
        f"errors={report.errors}"
    )
    for d in report.details:
        if d.get("error"):
            print(f"  error [{d.get('action')}] {d.get('source', '')}: {d['error']}",
                  file=sys.stderr)


def _ingest_auto(items, existing_by_id, config, ctx, adjudicator, *,
                 project_root: Path, batch: int) -> None:
    """Fully automatic path: adjudicate the sifted survivors with the configured
    model (in --batch-sized chunks so a big repo isn't one giant call), route
    verdicts by confidence, auto-commit the confident ones and queue the rest."""
    from .ingest import adjudicate

    verdicts = []
    step = max(1, batch)
    for i in range(0, len(items), step):
        verdicts.extend(adjudicator.adjudicate(items[i:i + step], existing_by_id))

    threshold = config.adjudicator.confidence_threshold
    auto, queued = adjudicate.partition_by_confidence(verdicts, threshold)

    report = adjudicate.commit_verdicts(
        ctx.storage, ctx.counters, auto, actor="auto-ingest",
    )

    queue_path = Path(config.adjudicator.review_queue_path)
    if not queue_path.is_absolute():
        queue_path = project_root / queue_path
    n_queued = adjudicate.queue_for_review(str(queue_path), queued)

    print(
        f"auto-ingest: committed created={report.created}, "
        f"superseded={report.superseded}, reinforced={report.reinforced}, "
        f"errors={report.errors}; queued for review={n_queued} -> {queue_path}"
    )
    for d in report.details:
        if d.get("error"):
            print(f"  error [{d.get('action')}] {d.get('source', '')}: {d['error']}",
                  file=sys.stderr)


def _ensure_embedded_schema(config) -> None:
    """Migrate the embedded SQLite schema if needed. build_context wires
    storage adapters against the configured db_path but doesn't migrate — the
    engine usually does that during MCMServer init, so CLI paths that touch
    storage directly must ensure it first."""
    from .db import KnowledgeDB
    from .schema import migrate_core

    if config.backends.storage == "embedded":
        db_path = config.backends.storage_options.get("db_path")
        if db_path:
            migrate_core(KnowledgeDB(db_path))


def _ingest_bulk(window, config, *, dry_run: bool, total: int) -> None:
    """--bulk mode: write every candidate. Same path the v1 ingest used.
    For declared-authoritative corpora only."""
    from dataclasses import replace
    from .backends import EntityType
    from .entries import same_text
    from .wiring import build_verified_context

    _ensure_embedded_schema(config)
    ctx = build_verified_context(config)
    print(f"# store: {ctx.storage.identity}", file=sys.stderr)
    inserted = updated = errors = 0
    for i, row in enumerate(window, 1):
        existing = ctx.storage.find_knowledge_by_topic_kind(row.topic, row.kind)
        if dry_run:
            verb = "update" if existing else "insert"
            print(f"  would {verb}: {row.topic}")
            if existing:
                updated += 1
            else:
                inserted += 1
        else:
            if existing is not None:
                changed = replace(existing, summary=row.summary, detail=row.detail,
                                  tags=row.tags, project=row.project)
                if not same_text(changed, existing):  # a change is a new entry (#231)
                    ctx.storage.revise(EntityType.KNOWLEDGE, existing.id, changed)
                    updated += 1
            else:
                ctx.storage.insert_knowledge(row)
                inserted += 1
        if i % 100 == 0:
            print(f"  {i}/{total}  (inserted={inserted} updated={updated} errors={errors})")
    print()
    print(
        f"bulk done. inserted={inserted}, updated={updated}, errors={errors}"
        f"{' [DRY RUN]' if dry_run else ''}"
    )


def main():
    parser = argparse.ArgumentParser(
        prog="mcm-engine",
        description=(
            f"Memory Context Management engine for AI coding sessions "
            f"(v{__version__})"
        ),
    )
    parser.add_argument(
        "--version", "-v",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    # run
    run_parser = subparsers.add_parser("run", help="Run the MCP server")
    run_parser.add_argument("--config", help="Path to mcm-engine.yaml")
    run_parser.add_argument("--project-root", help="Project root directory")
    run_parser.set_defaults(func=cmd_run)

    # init
    init_parser = subparsers.add_parser("init", help="Initialize mcm-engine config")
    init_parser.add_argument("--project", required=True, help="Project name")
    init_parser.add_argument("--project-root", help="Project root directory")
    init_parser.add_argument("--force", action="store_true", help="Overwrite existing config")
    init_parser.set_defaults(func=cmd_init)

    # serve (HTTP/SSE daemon)
    serve_parser = subparsers.add_parser(
        "serve",
        help="Run the engine as a long-lived HTTP/SSE daemon (MCM2-20)",
    )
    serve_parser.add_argument("--config", help="Path to mcm-engine.yaml")
    serve_parser.add_argument("--project-root", help="Project root directory")
    serve_parser.add_argument(
        "--host", default="127.0.0.1",
        help="Bind address (default 127.0.0.1; pass 0.0.0.0 for all interfaces).",
    )
    serve_parser.add_argument(
        "--port", type=int, default=8080,
        help="Bind port (default 8080).",
    )
    serve_parser.add_argument(
        "--transport", choices=["sse", "streamable-http"], default="sse",
        help="MCP transport variant (default sse).",
    )
    serve_parser.add_argument(
        "--allowed-host", action="append", default=[], metavar="HOST[:PORT]",
        help="Additional Host header value to accept past DNS-rebinding "
             "protection (repeatable). A bare host allows any port. Loopback "
             "is always allowed; when binding to 0.0.0.0 this machine's LAN "
             "IPs are auto-allowed. Name the address clients use (e.g. "
             "192.168.8.88) if auto-detection misses it.",
    )
    serve_parser.add_argument(
        "--no-dns-rebinding-protection", action="store_true",
        help="Disable Host/Origin validation entirely. Only for a trusted "
             "network; leaves the daemon open to DNS-rebinding attacks.",
    )
    serve_parser.add_argument(
        "--tls-port", type=int, default=int(os.environ.get("MCM_TLS_PORT", "8443")),
        help="serve TLS here with the server's own key (default 8443, env MCM_TLS_PORT); 0 serves plain HTTP only",
    )
    serve_parser.add_argument(
        "--identity-dir", default="",
        help="where the server's key lives (default: env MCM_IDENTITY_DIR, else ~/.mcm-engine/identity)",
    )
    serve_parser.add_argument(
        "--plain-host", default=os.environ.get("MCM_PLAIN_HOST", ""),
        help="where plain HTTP binds when that is not --host (env MCM_PLAIN_HOST); 127.0.0.1 keeps it on this "
             "machine while the encrypted port listens on --host",
    )
    serve_parser.set_defaults(func=cmd_serve)

    status_parser = subparsers.add_parser(
        "status", help="where this installation stands: ports, the server's key, paired clients, whether any "
                       "client still uses plain HTTP from another machine, and the next step",
    )
    status_parser.add_argument("--json", action="store_true", help="as JSON")
    status_parser.add_argument("--reset-counts", action="store_true",
                               help="start the per-path request counts again from now, and print nothing else")
    status_parser.add_argument("--port", type=int, default=int(os.environ.get("MCM_PORT", "8080")),
                               help="the plain port to look at (default: env MCM_PORT, else 8080)")
    status_parser.add_argument("--tls-port", type=int, default=int(os.environ.get("MCM_TLS_PORT", "8443")),
                               help="the encrypted port to look at (default: env MCM_TLS_PORT, else 8443)")
    status_parser.add_argument("--admin-port", type=int, default=int(os.environ.get("MCM_ADMIN_PORT", "8090")),
                               help="where to look for the admin UI (default: env MCM_ADMIN_PORT, else 8090)")
    status_parser.add_argument("--dir", default="", help="the identity directory (default: as serve)")
    status_parser.set_defaults(func=cmd_status)

    identity_parser = subparsers.add_parser(
        "identity", help="the server's own key: show its pin, or replace it",
    )
    identity_sub = identity_parser.add_subparsers(dest="identity_command", required=True)
    pin_parser = identity_sub.add_parser("pin", help="print the pin clients trust; it is not a secret")
    replace_parser = identity_sub.add_parser("replace", help="put a new key in place; every client must re-trust")
    replace_parser.add_argument("--yes", action="store_true", help="go ahead")
    for sub in (pin_parser, replace_parser):
        sub.add_argument("--dir", default="", help="the identity directory (default: as serve)")
    identity_parser.set_defaults(func=cmd_identity)

    pair_parser = subparsers.add_parser(
        "pair", help="print a single-use pairing string for one new client",
    )
    pair_parser.add_argument("--name", default="", help="what to call the client in `clients list`")
    pair_parser.add_argument("--ttl", type=int, default=10, metavar="MINUTES", help="how long it works (default 10)")
    pair_parser.add_argument("--url", default="", help="where clients reach the TLS listener, https://host:port")
    pair_parser.add_argument("--dir", default="", help="the identity directory (default: as serve)")
    pair_parser.set_defaults(func=cmd_pair)

    clients_parser = subparsers.add_parser("clients", help="the enrolled clients: list, revoke, rename, admin")
    clients_sub = clients_parser.add_subparsers(dest="clients_command", required=True)
    list_parser = clients_sub.add_parser("list", help="every client, revoked ones included")
    list_parser.add_argument("--json", action="store_true", help="as JSON")
    revoke_parser = clients_sub.add_parser("revoke", help="refuse a client from its next request on")
    rename_parser = clients_sub.add_parser("rename", help="change what a client is called")
    mark_parser = clients_sub.add_parser(
        "admin", help="let a client see the admin pages over the paired link (`mcm-hook admin` there); --off takes it back")
    mark_parser.add_argument("--off", action="store_true", help="clear the mark")
    for sub in (revoke_parser, rename_parser, mark_parser):
        sub.add_argument("client", help="its id or its name")
        sub.add_argument("--id", dest="by_id", action="store_true", help="CLIENT is an id, never a name")
    rename_parser.add_argument("name", help="the new name")
    clients_parser.set_defaults(func=cmd_clients)
    for sub in (pair_parser, list_parser, revoke_parser, rename_parser, mark_parser, status_parser):
        sub.add_argument("--config", help="Path to mcm-engine.yaml (default: as serve)")
        sub.add_argument("--project-root", help="Project root directory (default: as serve)")

    # admin (KB hierarchy tuning UI — issue #64)
    admin_parser = subparsers.add_parser(
        "admin",
        help="Run the KB admin tuning UI (editable rules grid, issue #64)",
    )
    admin_parser.add_argument("--config", help="Path to mcm-engine.yaml")
    admin_parser.add_argument("--project-root", help="Project root directory")
    admin_parser.add_argument(
        "--host", default=os.environ.get("MCM_ADMIN_HOST", "127.0.0.1"),
        help="Bind address (default 127.0.0.1; pass 0.0.0.0 for all interfaces "
             "/ container deploys). Env: MCM_ADMIN_HOST.",
    )
    admin_parser.add_argument(
        "--port", type=int, default=int(os.environ.get("MCM_ADMIN_PORT", "8090")),
        help="Bind port (default 8090). Env: MCM_ADMIN_PORT.",
    )
    admin_parser.set_defaults(func=cmd_admin)

    # migrate
    migrate_parser = subparsers.add_parser(
        "migrate",
        help="Copy storage between adapters (e.g., sqlite -> postgres)",
    )
    migrate_parser.add_argument(
        "--from", dest="source", required=True,
        help="Source DSN (e.g., sqlite:///path/to/db, postgresql://...)",
    )
    migrate_parser.add_argument(
        "--to", dest="dest", required=True,
        help="Destination DSN",
    )
    migrate_parser.add_argument(
        "--force", action="store_true",
        help="Allow writing to a non-empty destination (rows are appended; "
             "existing rows are not touched). Caller is responsible for "
             "truncating the destination if a clean slate is required.",
    )
    migrate_parser.set_defaults(func=cmd_migrate)

    # consolidate (read-only KB-hygiene report, issue #31)
    consolidate_parser = subparsers.add_parser(
        "consolidate",
        help="Read-only KB-hygiene report: merge + conflict + stale candidates "
             "(propose-only; act via supersede_rule / archive / etc.).",
    )
    consolidate_parser.add_argument(
        "--from", dest="source", required=True,
        help="Source storage DSN (sqlite:///path or postgresql://...).",
    )
    consolidate_parser.add_argument(
        "--max-age-days", type=int, default=90,
        help="Age threshold (days) for stale candidates (default 90).",
    )
    consolidate_parser.set_defaults(func=cmd_consolidate)

    # mint-token (bearer token)
    mint_parser = subparsers.add_parser(
        "mint-token",
        help="Mint a bearer token for the HTTP/streamable-HTTP transport "
             "(requires postgres storage). Prints the plaintext token once.",
    )
    mint_parser.add_argument(
        "--principal", required=True,
        help="Logical owner of the token (free-form, e.g., 'paul', 'sieve', 'ci').",
    )
    mint_parser.add_argument("--config", help="Path to mcm-engine.yaml")
    mint_parser.add_argument("--project-root", help="Project root directory")
    mint_parser.set_defaults(func=cmd_mint_token)

    # hook (PreToolUse enforcement)
    hook_parser = subparsers.add_parser(
        "hook",
        help="PreToolUse enforcement hook for Claude Code / compatible agent harnesses. "
             "Reads one event from stdin; exits 0 (allow) or 2 (block).",
    )
    hook_parser.set_defaults(func=cmd_hook)

    # session-start (SessionStart context-injection hook)
    ss_parser = subparsers.add_parser(
        "session-start",
        help="SessionStart hook for Claude Code. Reads one event from stdin "
             "and prints resume context as additionalContext JSON. Always exits 0.",
    )
    ss_parser.set_defaults(func=cmd_session_start)

    # session-end (SessionEnd efficiency-telemetry hook)
    se_parser = subparsers.add_parser(
        "session-end",
        help="SessionEnd hook for Claude Code. Reads one event from stdin, "
             "records per-session efficiency telemetry, and always exits 0.",
    )
    se_parser.set_defaults(func=cmd_session_end)

    # pre-compact (PreCompact checkpoint hook)
    pc_parser = subparsers.add_parser(
        "pre-compact",
        help="PreCompact hook for Claude Code. Reads one event from stdin and "
             "saves a boundary checkpoint before the compaction summary lands. "
             "Always exits 0.",
    )
    pc_parser.set_defaults(func=cmd_pre_compact)

    # user-prompt-submit (task-aware retrieval + inject hook, #157)
    ups_parser = subparsers.add_parser(
        "user-prompt-submit",
        help="UserPromptSubmit hook for Claude Code. Reads one event from "
             "stdin; when the prompt references history, searches the KB and "
             "injects the result as additionalContext. Always exits 0.",
    )
    ups_parser.set_defaults(func=cmd_user_prompt_submit)

    # post-tool-use-failure (failure-triggered recall hook, #158)
    ptuf_parser = subparsers.add_parser(
        "post-tool-use-failure",
        help="PostToolUseFailure hook for Claude Code. Reads one event from "
             "stdin; matches the error against known errors/fixes and injects "
             "the match as additionalContext, deduped per session. Always exits 0.",
    )
    ptuf_parser.set_defaults(func=cmd_post_tool_use_failure)

    # replay-eval (offline trigger-policy evaluation, #160)
    re_parser = subparsers.add_parser(
        "replay-eval",
        help="Replay Claude Code transcript(s) through candidate retrieval-"
             "trigger policies and report weighted FN/FP. Replay scores the "
             "trigger decision only; see the live-paired-eval plan (issue #160).",
    )
    re_parser.add_argument("transcript", nargs="+",
                           help="Path(s) to Claude Code transcript JSONL file(s).")
    re_parser.add_argument("--fn-weight", type=float, default=5.0,
                           help="False-negative weight (default 5.0).")
    re_parser.add_argument("--fp-weight", type=float, default=1.0,
                           help="False-positive weight (default 1.0).")
    re_parser.add_argument("--failure-multiplier", type=float, default=2.0,
                           help="Extra FN weight when the miss preceded a failure "
                                "(default 2.0).")
    re_parser.add_argument("--kb", action="store_true",
                           help="Label each consequential op by asking the configured "
                                "store whether it held an entry for the op's topic "
                                "before the op ran (#168). Read-only.")
    re_parser.add_argument("--config", help="Path to mcm-engine.yaml (with --kb)")
    re_parser.add_argument("--project-root", help="Project root directory (with --kb)")
    re_parser.set_defaults(func=cmd_replay_eval)

    # corpus-snapshot / corpus-census (4.0 program, #177)
    cs_parser = subparsers.add_parser(
        "corpus-snapshot",
        help="Walk every entity type through the MCP scroll_entries tool over "
             "HTTP and write the rows into a local SQLite (core schema, ids "
             "preserved) for census and migration rehearsal.",
    )
    cs_parser.add_argument("--out", required=True, help="SQLite path to create.")
    cs_parser.add_argument("--page", type=int, default=100,
                           help="scroll_entries page size (default 100).")
    cs_parser.add_argument("--timeout", type=float, default=30.0,
                           help="Per-call HTTP timeout seconds (default 30).")
    cs_parser.set_defaults(func=cmd_corpus_snapshot)

    cc_parser = subparsers.add_parser(
        "corpus-census",
        help="Per-table/column null rates, length percentiles, pollution rate "
             "and lossless-fit check over a corpus SQLite (JSON report).",
    )
    cc_parser.add_argument("db", help="SQLite path (from corpus-snapshot or a dev store).")
    cc_parser.set_defaults(func=cmd_corpus_census)

    rq_parser = subparsers.add_parser(
        "replay-queries",
        help="Replay search/report_error/get_entry/read_rule calls from Claude Code "
             "JSONL transcripts against one store; report what each returns and the "
             "response sizes (JSON with --out, for replay-compare).",
    )
    rq_parser.add_argument("transcript", nargs="+", help="Claude Code JSONL transcript(s).")
    rq_parser.add_argument("--store", required=True,
                           help="SQLite path or Postgres DSN (schema is ensured: a pre-4.0 "
                                "snapshot migrates and backfills first).")
    rq_parser.add_argument("--out", default="", help="Write the full JSON report here.")
    rq_parser.add_argument("--prepare", action="store_true",
                           help="Migrate, backfill and reconcile the store before replaying. "
                                "This WRITES to the store: use it on a copy, never on a live one.")
    rq_parser.add_argument("--project", default="",
                           help="Default project for report_error replays (the server's "
                                "project_name at the time); empty = no filter.")
    rq_parser.add_argument("--query-mode", default="strict", choices=["strict", "natural"],
                           help="Postgres search query_mode to replay under (match the "
                                "deployment's MCM_BACKENDS_SEARCH_OPTIONS).")
    rq_parser.add_argument("--server", default="mcm",
                           help="Regex searched in the MCP server name of each tool call; "
                                "only matching servers' calls are replayed (default: mcm).")
    rq_parser.set_defaults(func=cmd_replay_queries)

    rc_parser = subparsers.add_parser(
        "replay-compare",
        help="Compare two replay-queries --out reports of the same transcripts (two builds, "
             "one store): share of queries whose returned ids are identical, gained none, "
             "kept each kind's top 5, kept their error hits, or went empty.",
    )
    rc_parser.add_argument("before", help="replay-queries --out report of the old build.")
    rc_parser.add_argument("after", help="replay-queries --out report of the new build.")
    rc_parser.set_defaults(func=cmd_replay_compare)

    lr_parser = subparsers.add_parser(
        "lessons-report",
        help="Count the PreToolUse lesson lookups in the hook event log by outcome "
             "(injected, none, dedup, timeout, error) with their latency.",
    )
    lr_parser.add_argument("--events", default="",
                           help="Event log path (default: this project's .claude/mcp-enforcement-events.jsonl).")
    lr_parser.add_argument("--since", type=float, default=0.0, help="Only the last N days.")
    lr_parser.add_argument("--json", action="store_true")
    lr_parser.set_defaults(func=cmd_lessons_report)

    cl_parser = subparsers.add_parser(
        "click-labels",
        help="Mine relevance labels from transcripts: a search followed by "
             "get_entry on a hit it listed (#168).",
    )
    cl_parser.add_argument("transcript", nargs="*", help="Transcript JSONL files.")
    cl_parser.add_argument("--root", default="~/.claude/projects",
                           help="Searched for *.jsonl when no file is given.")
    cl_parser.add_argument("--out", required=True, help="Labels file to write (JSONL).")
    cl_parser.set_defaults(func=cmd_click_labels)

    pe_parser = subparsers.add_parser(
        "paired-eval",
        help="Run a task battery under each hook arm with a headless client, each run "
             "on its own copy of a Postgres store, and report success, regret and cost (#168).",
    )
    pe_parser.add_argument("--battery", required=True, help="battery.json of tasks.")
    pe_parser.add_argument("--out", required=True, help="Directory for runs and results.jsonl.")
    pe_parser.add_argument("--arms", default="A,B,C,D",
                           help="A no hooks, B interval only, C gate and inject, D C plus failure recall.")
    pe_parser.add_argument("--tasks", default="", help="Comma-separated task ids (default all).")
    pe_parser.add_argument("--repeats", type=int, default=1)
    pe_parser.add_argument("--seed", type=int, default=0)
    pe_parser.add_argument("--model", default="sonnet")
    pe_parser.add_argument("--claude-bin", default="claude")
    pe_parser.add_argument("--engine-bin", default="",
                           help="mcm-engine used for the hooks and the store server (default: on PATH).")
    pe_parser.add_argument("--kb-dsn", default="", help="Postgres DSN allowed to create databases.")
    pe_parser.add_argument("--kb-template", default="", help="Database each run copies.")
    pe_parser.add_argument("--timeout", type=float, default=1200, help="Seconds per run.")
    pe_parser.add_argument("--max-budget-usd", type=float, default=0.0, help="Cap per run.")
    pe_parser.add_argument("--max-total-usd", type=float, default=0.0,
                           help="Start no new run once stored rows have cost this much.")
    pe_parser.add_argument("--report-only", action="store_true")
    pe_parser.add_argument("--work-root", default="",
                           help="Directory for the runs' work dirs; use one outside any CLAUDE.md.")
    pe_parser.add_argument("--hook-bin", default="", help="the Go hook binary, for arm P")
    pe_parser.add_argument("--keep-sessions", action="store_true",
                           help="Let Claude write the session transcript, which the Go hook's picture reads.")
    pe_parser.add_argument("--clean-control", action="store_true",
                           help="Refuse a run whose work dir is under a CLAUDE.md or AGENTS.md.")
    pe_parser.add_argument("--min-traps", type=int, default=0,
                           help="Exit 1 unless this many tasks are traps (control fails 3 of 5).")
    pe_parser.add_argument("--json", action="store_true")
    pe_parser.set_defaults(func=cmd_paired_eval)

    hk_parser = subparsers.add_parser(
        "hook-contract",
        help="Run a hook executable against the recorded contract cases and compare its "
             "output, state file, event log and server requests (#294).",
    )
    hk_parser.add_argument("--cases", default="tests/hook_contract/cases")
    hk_parser.add_argument("--hook-cmd", default="",
                           help="command that takes the hook subcommand as its last argument")
    hk_parser.add_argument("--only", default="", help="comma-separated case names")
    hk_parser.add_argument("--record", action="store_true",
                           help="write what the hook does as each case's expectation")
    hk_parser.add_argument("--jobs", type=int, default=8)
    hk_parser.add_argument("--step-timeout", type=float, default=30.0)
    hk_parser.add_argument("--json", action="store_true")
    hk_parser.set_defaults(func=cmd_hook_contract)

    sb_parser = subparsers.add_parser(
        "search-bench",
        help="Time one search call split into its parts (index, entry reads, hit-count writes, tracker, "
             "scoring, dispatch), then N searches one after another, at once through the tool limit of one, "
             "at once with no limit, and over HTTP as the hook sends them (#385). Bumps hit counts: "
             "use --kb-dsn with --kb-template to run on a scratch copy.",
    )
    sb_parser.add_argument("query", nargs="*", help="queries to time (default: six one-word queries)")
    sb_parser.add_argument("--n", type=int, default=3, help="searches in the burst")
    sb_parser.add_argument("--repeat", type=int, default=5, help="times each measure is taken")
    sb_parser.add_argument("--limit", type=int, default=8, help="hits per kind; 8 is what the hook asks for")
    sb_parser.add_argument("--no-http", action="store_true", help="leave out the HTTP part")
    sb_parser.add_argument("--kb-dsn", default="", help="Postgres DSN allowed to create databases")
    sb_parser.add_argument("--kb-template", default="", help="database to copy for the run; the copy is dropped")
    sb_parser.add_argument("--config", default="", help="config file (default: the usual lookup)")
    sb_parser.add_argument("--project-root", default="", help="project root (default: cwd)")
    sb_parser.add_argument("--json", action="store_true")
    sb_parser.set_defaults(func=cmd_search_bench)

    hq_parser = subparsers.add_parser(
        "hook-outcomes",
        help="Label what the agent did after each hook message, deny and ask in Claude Code "
             "transcripts, and count hook timeouts (#293). An unprompted observation is `opened` when one "
             "of its entries is fetched within the window or 30 minutes, else `not_opened`, or `unknown` (#301).",
    )
    hq_parser.add_argument("transcript", nargs="+", help="transcript .jsonl files or directories of them")
    hq_parser.add_argument("--out", default="", help="write one JSON row per message to this file")
    hq_parser.add_argument("--window", type=int, default=5,
                           help="tool calls after a message in which a get_entry counts as a fetch")
    hq_parser.add_argument("--min-coverage", type=float, default=None,
                           help="exit 1 when the labelled share is below this (0 to 1)")
    hq_parser.add_argument("--json", action="store_true")
    hq_parser.set_defaults(func=cmd_hook_outcomes)

    qy_parser = subparsers.add_parser(
        "hook-query-yield",
        help="Per query the Go hook's background lookup sent: lookups that sent it, entries it returned, and how "
             "many of those the hook then admitted (#353). With --transcripts also shown, opened and fetched.",
    )
    qy_parser.add_argument("events", nargs="*",
                           help="event logs (default: this project's .claude/mcp-enforcement-events.jsonl)")
    qy_parser.add_argument("--transcripts", nargs="+", default=[],
                           help="transcript .jsonl files or directories of them, for shown, opened and fetched")
    qy_parser.add_argument("--window", type=int, default=5,
                           help="tool calls after a lesson in which a get_entry counts as opened")
    qy_parser.add_argument("--top", type=int, default=20, help="queries to print, most sent first (-1 for all)")
    qy_parser.add_argument("--json", action="store_true")
    qy_parser.set_defaults(func=cmd_hook_query_yield)

    hf_parser = subparsers.add_parser(
        "hook-feedback",
        help="Decide whether the hook's learned usefulness weight beats the fixed one (#303): usefulness is "
             "counted on the earliest sessions and replayed on the latest. Exit 0 only when it passes.",
    )
    hf_parser.add_argument("transcript", nargs="+", help="transcript .jsonl files or directories of them")
    hf_parser.add_argument("--split", type=float, default=0.6, help="share of sessions, earliest first, to learn from")
    hf_parser.add_argument("--window", type=int, default=5,
                           help="tool calls after a lesson in which a get_entry counts as an effect")
    hf_parser.add_argument("--seed", type=int, default=0, help="seed of the bootstrap")
    hf_parser.add_argument("--out", default="", help="directory for usefulness.json (train half) and report.json")
    hf_parser.add_argument("--json", action="store_true")
    hf_parser.set_defaults(func=cmd_hook_feedback)

    hl_parser = subparsers.add_parser(
        "hook-lesson-labels",
        help="Score the candidate rules for 'the agent followed a lesson' against two readers' labels: per rule "
             "and for any of them, precision and recall of followed (#336). Exit 0 only when a rule meets the bar.",
    )
    hl_parser.add_argument("transcript", nargs="+", help="transcript .jsonl files or directories of them")
    hl_parser.add_argument("--labels", default="", help="one JSON row per window: session, tool_use_id, entry, labels")
    hl_parser.add_argument("--window", type=int, default=5, help="tool calls after a lesson that a rule may read")
    hl_parser.add_argument("--json", action="store_true")
    hl_parser.set_defaults(func=cmd_hook_lesson_labels)

    hfit_parser = subparsers.add_parser(
        "hook-fit",
        help="Replay labelled lesson windows through the Go hook's admission: of the windows two readers called "
             "not applicable, the share it stays silent on, and the followed windows it keeps (#339).",
    )
    hfit_parser.add_argument("transcript", nargs="+", help="transcript .jsonl files or directories of them")
    hfit_parser.add_argument("--labels", default="", help="one JSON row per window: session, tool_use_id, entry, labels")
    hfit_parser.add_argument("--hook-cmd", default="", help="the Go hook binary")
    hfit_parser.add_argument("--store", default="",
                             help="the store the candidates come from: an MCP URL, or a Postgres DSN whose database "
                                  "is copied and the copy served; without it every entry is built from its lesson line")
    hfit_parser.add_argument("--engine-bin", default="", help="mcm-engine to serve the copy with")
    hfit_parser.add_argument("--out", default="", help="directory for rows.jsonl (one row per window) and report.json")
    hfit_parser.add_argument("--json", action="store_true")
    hfit_parser.set_defaults(func=cmd_hook_fit)

    hp_parser = subparsers.add_parser(
        "hook-picture",
        help="Check the hook's session picture (phase, open failure) against hand labels: --sample writes "
             "points to label, --labels scores them (#296).",
    )
    hp_parser.add_argument("transcript", nargs="*", help="transcript .jsonl files or directories (with --sample)")
    hp_parser.add_argument("--sample", type=int, default=0, help="points to take per transcript")
    hp_parser.add_argument("--seed", type=int, default=0)
    hp_parser.add_argument("--out", default="", help="where --sample writes its points")
    hp_parser.add_argument("--labels", default="", help="labelled points: phase and failing filled in")
    hp_parser.add_argument("--hook-cmd", default="", help="the Go hook binary")
    hp_parser.add_argument("--min-phase", type=float, default=None, help="exit 1 under this phase agreement")
    hp_parser.add_argument("--min-failing", type=float, default=None, help="exit 1 under this failing agreement")
    hp_parser.add_argument("--json", action="store_true")
    hp_parser.set_defaults(func=cmd_hook_picture)

    hf_parser = subparsers.add_parser(
        "hook-fixes",
        help="List the fixes (failed, edited, passed) the hook's session picture finds in transcripts and how "
             "many were stored; --sample writes rows to label, --labels scores recall and false drafts (#299).",
    )
    hf_parser.add_argument("transcript", nargs="+", help="transcript .jsonl files or directories")
    hf_parser.add_argument("--hook-cmd", required=True, help="the Go hook binary")
    hf_parser.add_argument("--sample", type=int, default=0, help="detected fixes to write for judging")
    hf_parser.add_argument("--windows", type=int, default=0, help="transcript windows to write for a reader to search")
    hf_parser.add_argument("--window-lines", type=int, default=400)
    hf_parser.add_argument("--seed", type=int, default=0)
    hf_parser.add_argument("--out", default="", help="where --sample and --windows write their rows")
    hf_parser.add_argument("--labels", default="", help="labelled rows: real filled in, found filled in")
    hf_parser.add_argument("--tolerance", type=int, default=3, help="lines a found fix may sit from a detected one")
    hf_parser.add_argument("--min-recall", type=float, default=None, help="exit 1 under this recall")
    hf_parser.add_argument("--max-false", type=float, default=None, help="exit 1 over this false-draft rate")
    hf_parser.add_argument("--json", action="store_true")
    hf_parser.set_defaults(func=cmd_hook_fixes)

    hr_parser = subparsers.add_parser(
        "hook-prepared",
        help="Replay real transcripts: at each store search that found something, were those entries already "
             "among the candidates the hook had prepared (#297).",
    )
    hr_parser.add_argument("transcript", nargs="*", help="transcript .jsonl files or directories")
    hr_parser.add_argument("--battery", default="",
                           help="a paired-eval battery: plant its seeds and count the tasks whose prompt alone "
                                "brings the seed into the candidates")
    hr_parser.add_argument("--answers", default="",
                           help="with --battery: JSON of {task: {file: content}}; offer the hook a write of each "
                                "and count the seeds it shows")
    hr_parser.add_argument("--points", default="", help="score saved points instead of reading transcripts")
    hr_parser.add_argument("--save-points", default="", help="write the points that are scored to this file")
    hr_parser.add_argument("--hook-cmd", default="", help="the Go hook binary")
    hr_parser.add_argument("--kb-url", default="", help="MCP URL of the store to replay against")
    hr_parser.add_argument("--kb-dsn", default="", help="Postgres DSN; with --kb-template a scratch copy is served")
    hr_parser.add_argument("--kb-template", default="", help="database to copy for the replay")
    hr_parser.add_argument("--engine-bin", default="", help="mcm-engine to serve the scratch copy with")
    hr_parser.add_argument("--sample", type=int, default=0, help="score at most this many points per transcript, picked by --seed")
    hr_parser.add_argument("--seed", type=int, default=0)
    hr_parser.add_argument("--top", type=int, default=3, help="how many of the search's first entries count")
    hr_parser.add_argument("--rounds", type=int, default=0,
                           help="run this many hook firings before each cut as one lookup each, so a cap on what a "
                                "lookup asks is seen; with --battery, score the first lookup alone")
    hr_parser.add_argument("--ask-max", type=int, default=None,
                           help="with --rounds: replace the hook's cap on one-term queries per lookup after a call (0 lifts it)")
    hr_parser.add_argument("--min-recall", type=float, default=None, help="exit 1 under this share (0 to 1)")
    hr_parser.add_argument("--json", action="store_true")
    hr_parser.set_defaults(func=cmd_hook_prepared)

    hb_parser = subparsers.add_parser(
        "hook-build", help="Cross-compile the Go hook for every release target and write SHA256SUMS (#294).")
    hb_parser.add_argument("--src", default="hook")
    hb_parser.add_argument("--out", default="dist")
    hb_parser.add_argument("--version", default="", help="defaults to this package's version")
    hb_parser.add_argument("--host-only", action="store_true", help="build for this machine only")
    hb_parser.set_defaults(func=cmd_hook_build)

    hp_parser = subparsers.add_parser(
        "hook-plugin", help="Package the Go hook as one Claude Code plugin per target, with zips, "
                            "checksums and a marketplace file (#304).")
    hp_parser.add_argument("--src", default="hook")
    hp_parser.add_argument("--out", default="dist-plugins")
    hp_parser.add_argument("--dist", default="", help="take the binaries from this hook-build directory")
    hp_parser.add_argument("--targets", default="all", help="all, or a comma list such as linux/amd64,darwin/arm64")
    hp_parser.add_argument("--version", default="", help="defaults to this package's version")
    hp_parser.add_argument("--base-url", default="",
                           help="where the zips will be served; the marketplace then names each by URL and checksum")
    hp_parser.add_argument("--wake", action="store_true", help="add the cognition-wake hook (asyncRewake, #301)")
    hp_parser.set_defaults(func=cmd_hook_plugin)

    hm_parser = subparsers.add_parser(
        "hook-marketplace", help="Write the plugin marketplace file this repository serves, "
                                 "pointing at one release's zips (#304).")
    hm_parser.add_argument("--out", default=".claude-plugin/marketplace.json")
    hm_parser.add_argument("--version", default="", help="defaults to this package's version")
    hm_parser.set_defaults(func=cmd_hook_marketplace)

    ru_parser = subparsers.add_parser(
        "ruminate", help="Look over the stored entries between sessions (#404): what is untied, and "
                         "what may be tied to what. Reads only; changes no counter.")
    ru_sub = ru_parser.add_subparsers(dest="ruminate_cmd", required=True)
    ru_survey = ru_sub.add_parser("survey", help="counts: entries with no relation, errors with no answer")
    ru_short = ru_sub.add_parser("shortlist", help="the entries one entry may be tied to, and why")
    ru_short.add_argument("ref", help="an entry, as kind#id (error#12)")
    ru_run = ru_sub.add_parser("run", help="judge each entry's shortlist and print the ties found; writes nothing")
    ru_run.add_argument("--judge", default="local", choices=("none", "local", "hosted"),
                        help="none: no model, shared file names and identifiers only; local: a model on this "
                             "machine or network; hosted: a model elsewhere, which is sent entry text")
    ru_run.add_argument("--limit", type=int, default=None, help="read at most this many entries, open problems first")
    ru_run.add_argument("--write", action="store_true",
                        help="store the ties as relations marked as the ruminator's; see ruminate links and undo")
    ru_links = ru_sub.add_parser("links", help="count how the ruminator's links have fared")
    ru_links.add_argument("--settle", action="store_true", help="end the links whose entries changed or left")
    ru_recall = ru_sub.add_parser("recall", help="count how often searching a problem shows the note that fixes it")
    ru_recall.add_argument("--labels", default="", help="labelled pairs to use in place of the inferred fixes links")
    ru_undo = ru_sub.add_parser("undo", help="remove every link one run made")
    ru_undo.add_argument("--run", required=True, help="the run id that ruminate run --write printed")
    ru_sample = ru_sub.add_parser("sample", help="write pairs to label by hand, for scoring a judge")
    ru_sample.add_argument("--n", type=int, default=60)
    ru_sample.add_argument("--seed", type=int, default=0)
    ru_sample.add_argument("--out", required=True, help="a JSON-lines file: source, target, label")
    ru_sample.add_argument("--of", default="fixes", choices=("fixes", "duplicates"),
                           help="fixes: a problem and a note that may answer it; duplicates: two entries of one "
                                "kind, to label duplicate or distinct for ruminate report --labels")
    ru_eval = ru_sub.add_parser("eval", help="score a judge against hand-labelled pairs; writes nothing")
    ru_eval.add_argument("--labels", required=True, help="the labelled JSON-lines file")
    ru_eval.add_argument("--judge", default="local", choices=("none", "local", "hosted"))
    ru_report = ru_sub.add_parser("report", help="propose duplicates and dead weight for someone to act on; "
                                                 "writes nothing")
    ru_report.add_argument("--judge", default="none", choices=("none", "local", "hosted"),
                           help="none: only what dedup calls a near-duplicate; local or hosted: also ask a model "
                                "whether two entries record the same thing")
    ru_report.add_argument("--limit", type=int, default=None, help="ask the model at most this many times")
    ru_report.add_argument("--days", type=int, default=None,
                           help="dead weight is older and unused for longer than this (MCM_RUMINATE_DEAD_DAYS, 90)")
    ru_report.add_argument("--as-of", default="", help="count ages as of this date (YYYY-MM-DD), for an old copy")
    ru_report.add_argument("--fetched", default="",
                           help="a click-labels file: count the dead weight a session opened, and leave it out")
    ru_report.add_argument("--labels", default="",
                           help="score the duplicate call on pairs labelled duplicate or distinct, and print that")
    for sp, fn in ((ru_survey, cmd_ruminate_survey), (ru_short, cmd_ruminate_shortlist), (ru_run, cmd_ruminate_run),
                   (ru_report, cmd_ruminate_report),
                   (ru_sample, cmd_ruminate_sample), (ru_eval, cmd_ruminate_eval), (ru_links, cmd_ruminate_links),
                   (ru_undo, cmd_ruminate_undo), (ru_recall, cmd_ruminate_recall)):
        sp.add_argument("--store", required=True, help="a SQLite file or a Postgres DSN")
        if sp not in (ru_links, ru_undo, ru_recall):
            sp.add_argument("--project", default="", help="only this project's entries and those with none")
        sp.add_argument("--json", action="store_true")
        sp.set_defaults(func=fn)

    ru_wait = ru_sub.add_parser("wait", help="time each rumination call through a running server, and a search "
                                             "sent beside it (#440); what it writes it takes back")
    ru_wait.add_argument("--url", required=True, help="the server, as http://127.0.0.1:PORT")
    ru_wait.add_argument("--batch", default="5,10,20", help="batch sizes to time, comma separated")
    ru_wait.add_argument("--repeat", type=int, default=3)
    ru_wait.add_argument("--query", default="error", help="the search sent beside each call")
    ru_wait.add_argument("--first", choices=("report", "questions"), default="report",
                         help="the first call, timed with an agent searching beside it; start the server fresh")
    ru_wait.add_argument("--alone", action="store_true",
                         help="send no search beside the first call, so a piece's time is what it held the server")
    ru_wait.add_argument("--agents", type=int, default=0,
                         help="also: this many agents searching back to back, alone and beside a run")
    ru_wait.add_argument("--seconds", type=float, default=10.0, help="how long the agents search each time")
    ru_wait.add_argument("--think", type=float, default=0.0,
                         help="milliseconds the run's client takes over each batch, as a model would")
    ru_wait.add_argument("--json", action="store_true")
    ru_wait.set_defaults(func=cmd_ruminate_wait)

    hs_parser = subparsers.add_parser(
        "hook-switches", help="List each smart-hook stage's switch, its default and whether "
                              "its acceptance is met (#304).")
    hs_parser.add_argument("--src", default="hook", help="the hook's source directory")
    hs_parser.add_argument("--json", action="store_true")
    hs_parser.set_defaults(func=cmd_hook_switches)

    hn_parser = subparsers.add_parser(
        "hook-bench", help="Time every hook command with no server; exit 1 over --budget-ms (#294).")
    hn_parser.add_argument("--hook-cmd", default="",
                           help="command that takes the hook subcommand as its last argument")
    hn_parser.add_argument("--dist", default="", help="directory written by hook-build; times this machine's binary")
    hn_parser.add_argument("--runs", type=int, default=40)
    hn_parser.add_argument("--budget-ms", type=float, default=None, help="p95 limit per command")
    hn_parser.add_argument("--json", action="store_true")
    hn_parser.add_argument("--cognition", action="store_true",
                           help="also time the prepared prompt hook with MCM_COGNITION off and live (Go hook, #301)")
    hn_parser.add_argument("--link", action="store_true",
                           help="time one event that asks a server it starts: over the MCP address and over a pairing (#445)")
    hn_parser.set_defaults(func=cmd_hook_bench)

    ih_parser = subparsers.add_parser(
        "install-hook", help="Download the Go hook binary for this machine, check its checksum, "
                             "install it and print the settings.json hooks block (#294).")
    ih_parser.add_argument("--version", default="", help="release to install; defaults to this package's version")
    ih_parser.add_argument("--dir", default="", help="where to put it; defaults to ~/.local/bin")
    ih_parser.add_argument("--from-dir", default="", help="install from a hook-build directory, not a release")
    ih_parser.add_argument("--prepared", action="store_true",
                           help="the default since #396, kept so old commands still run: the blocking hooks read a "
                                "file a background prepare fills (#297)")
    ih_parser.add_argument("--plain", action="store_true",
                           help="print the settings of the plain hook, which asks the store on the blocking path")
    ih_parser.add_argument("--wake", action="store_true",
                           help="add the cognition-wake hook (asyncRewake), which can give the model "
                                "a turn nobody asked for when a decision's basis changed (#301)")
    ih_parser.set_defaults(func=cmd_install_hook)

    ks_parser = subparsers.add_parser(
        "knob-sweep",
        help="Score each ranking weight and the search gate against click labels, "
             "read-only, on the configured store (#168).",
    )
    ks_parser.add_argument("--labels", required=True, help="File written by click-labels.")
    ks_parser.add_argument("--config", help="Path to mcm-engine.yaml")
    ks_parser.add_argument("--project-root", help="Project root directory")
    ks_parser.add_argument("--limit", type=int, default=10, help="Hits per kind (default 10).")
    ks_parser.add_argument("--as-of", default="",
                           help="Score ages as of this date (YYYY-MM-DD); use the day "
                                "an old corpus copy was taken.")
    ks_parser.add_argument("--seed", type=int, default=0)
    ks_parser.add_argument("--json", action="store_true")
    ks_parser.set_defaults(func=cmd_knob_sweep)

    tr_parser = subparsers.add_parser(
        "terms-report",
        help="Count what the failure and prompt hooks did in the hook event log: "
             "skipped (and why), searched, and the terms they searched on.",
    )
    tr_parser.add_argument("--events", default="",
                           help="Event log path (default: this project's .claude/mcp-enforcement-events.jsonl).")
    tr_parser.add_argument("--since", type=float, default=0.0, help="Only the last N days.")
    tr_parser.add_argument("--json", action="store_true")
    tr_parser.set_defaults(func=cmd_terms_report)

    cv_parser = subparsers.add_parser(
        "corpus-verify-entries",
        help="4.0 cutover check (#183): per-kind legacy vs entries counts and every "
             "row whose entries projection differs; exit 1 on any divergence.",
    )
    cv_parser.add_argument("--store", required=True, help="SQLite path or Postgres DSN.")
    cv_parser.set_defaults(func=cmd_corpus_verify_entries)

    pf_parser = subparsers.add_parser(
        "corpus-preflight",
        help="Dry run of the upgrade (#272): run this version's start on a store, "
             "report what it would repair or refuse, and keep none of it; exit 1 "
             "if the start would not complete.",
    )
    pf_parser.add_argument("--store", required=True, help="SQLite path or Postgres DSN.")
    pf_parser.add_argument("--verbose", action="store_true",
                           help="List every repair, not only the count per kind of repair.")
    pf_parser.set_defaults(func=cmd_corpus_preflight)

    cog_parser = subparsers.add_parser(
        "cognition", help="Unprompted observations (#301): scan the store by hand, report what the hook logged, "
                          "rate a notice, check a project's setup, clean up.")
    cog_sub = cog_parser.add_subparsers(dest="cognition_command", required=True)
    scan_parser = cog_sub.add_parser(
        "scan", help="Run the producers once and print counts and references.")
    scan_parser.add_argument("--store", default="", help="SQLite path or Postgres DSN (default: the configured store).")
    scan_parser.add_argument("--project", default="", help="Project scope (default: the configured project).")
    scan_parser.add_argument("--workspace", default="", help="Workspace label of the handoffs to read.")
    scan_parser.add_argument("--principal", default="", help="Principal whose handoffs to read on a shared store.")
    scan_parser.add_argument("--watched", default="", help="Comma-separated typed refs, e.g. rule#12,knowledge#41.")
    scan_parser.add_argument("--producers", default="",
                             help="Comma-separated: changed_basis, conflicting_evidence, "
                                  "pending_intention, exploration (default: all).")
    scan_parser.add_argument("--cursor", default="", help="Continue from a previous scan's cursor.")
    scan_parser.add_argument("--seed", type=int, default=0, help="Sampling seed.")
    scan_parser.add_argument("--limit", type=int, default=8, help="Most candidates to print (at most 8).")
    scan_parser.add_argument("--all", action="store_true",
                             help="Follow the cursor from the start until it wraps and print totals.")
    scan_parser.add_argument("--max-scans", type=int, default=500, help="With --all: most scans to make (at most 500).")
    scan_parser.add_argument("--json", action="store_true")
    scan_parser.add_argument("--config", help="Path to mcm-engine.yaml")
    scan_parser.add_argument("--project-root", help="Project root directory")
    scan_parser.set_defaults(func=cmd_cognition_scan)

    from . import cognition_ops as _cog

    def _since(text: str) -> float:
        try:
            return _cog.parse_since(text)
        except ValueError as e:
            raise argparse.ArgumentTypeError(str(e)) from e

    crep_parser = cog_sub.add_parser(
        "report", help="Count what the hook logged in this project: reach, notices, scan reliability, cost, feedback.")
    crep_parser.add_argument("--since", type=_since, default="7d", help="How far back to count: 90m, 36h, 7d, 2w (default 7d).")
    crep_parser.add_argument("--cwd", default="", help="A directory inside the project (default: here).")
    crep_parser.add_argument("--producer", default="",
                             help="Only this producer's notices, selections and feedback: changed_basis, "
                                  "conflicting_evidence, pending_intention or exploration.")
    crep_parser.add_argument("--json", action="store_true")
    crep_parser.set_defaults(func=cmd_cognition_report)

    cfb_parser = cog_sub.add_parser(
        "feedback", help="Say what a notice was worth. A later label replaces an earlier one; "
                         "`dismissed` also stops the hook repeating it.")
    cfb_parser.add_argument("notice", metavar="NOTICE_ID", help="The four characters in [MCM observation XXXX].")
    cfb_parser.add_argument("label", metavar="LABEL", choices=_cog.LABELS, help=", ".join(_cog.LABELS))
    cfb_parser.add_argument("--cwd", default="", help="A directory inside the project (default: here).")
    cfb_parser.set_defaults(func=cmd_cognition_feedback)

    cst_parser = cog_sub.add_parser(
        "status", help="Mode, wiring, endpoint host, last scan and notice, budgets left and the latest reason "
                       "for silence. Reads only; prints no secret.")
    cst_parser.add_argument("--cwd", default="", help="A directory inside the project (default: here).")
    cst_parser.add_argument("--json", action="store_true")
    cst_parser.set_defaults(func=cmd_cognition_status)

    ccl_parser = cog_sub.add_parser(
        "clean", help="List this project's cognition files (scan file, ledger, lock) and events; "
                      "--yes removes them. Nothing else, and never the KB.")
    ccl_parser.add_argument("--cwd", default="", help="A directory inside the project (default: here).")
    ccl_parser.add_argument("--yes", action="store_true", help="Remove what the preview lists.")
    ccl_parser.set_defaults(func=cmd_cognition_clean)

    # ingest (polymorphic bulk import)
    ingest_parser = subparsers.add_parser(
        "ingest",
        help="Bulk-ingest data from an external source (markdown dir today; "
             "more ingester types pluggable later) into the knowledge layer.",
        description="Reads a source path, detects its type (or uses --type), "
                    "and upserts one knowledge entry per record. Idempotent "
                    "on (topic, kind). Use --list-types to see what ingesters "
                    "are available.",
    )
    ingest_parser.add_argument(
        "source", nargs="?",
        help="Path or URL to ingest from (omit when using --list-types).",
    )
    ingest_parser.add_argument(
        "--type", dest="type", default=None,
        help="Force a specific ingester (skip auto-detection). "
             "See --list-types.",
    )
    ingest_parser.add_argument(
        "--list-types", action="store_true",
        help="Print registered ingester names and exit.",
    )
    ingest_parser.add_argument(
        "--kind", default="knowledge",
        help="KnowledgeRow.kind for ingested rows (default: knowledge).",
    )
    ingest_parser.add_argument(
        "--project", default=None,
        help="KnowledgeRow.project for ingested rows (default: none).",
    )
    ingest_parser.add_argument(
        "--skip", default=None,
        help="Comma-separated directory names to skip during traversal "
             "(ingester-specific; markdown-dir defaults to .obsidian,.trash,.git).",
    )
    ingest_parser.add_argument(
        "--bulk", action="store_true",
        help="Auto-insert every candidate as a knowledge row (skip the "
             "per-item evaluation step). Use only for declared-authoritative "
             "corpora; default mode is recommended for everything else.",
    )
    ingest_parser.add_argument(
        "--rules", action="store_true",
        help="Curated rule-sift mode: run the mechanical funnel (extract "
             "rule-shaped spans, drop non-rules, band against existing rules) "
             "and emit ONLY net-new candidates, each tagged with its novelty "
             "band. No writes. Incompatible with --bulk.",
    )
    ingest_parser.add_argument(
        "--adjudicate", action="store_true",
        help="With --rules: emit an adjudication request (candidates + existing "
             "rule bodies + a verdict schema) for the calling harness's model to "
             "decide. Feed its JSON verdicts back with `apply-rules`.",
    )
    ingest_parser.add_argument(
        "--auto", action="store_true",
        help="Fully automatic: sift -> adjudicate with the configured "
             "[adjudicator] model -> commit high-confidence verdicts and queue "
             "the rest for review. Requires an adjudicator in mcm-engine.yaml. "
             "Writes to the KB. Incompatible with --bulk / --adjudicate.",
    )
    ingest_parser.add_argument(
        "--remote", action="store_true",
        help="Ingest a LOCAL codebase into a REMOTE KB over MCP (#72). Walks + "
             "extracts + gates locally, then ships only the rule-like spans to "
             "the `sift_candidates` tool, which bands them against the live "
             "corpus and returns net-new survivors for you to adjudicate. Needs "
             "an MCP endpoint (MCM_MCP_URL or a type:http server in .mcp.json; "
             "auth via a headers block there or MCM_MCP_TOKEN). No local DB "
             "access. Incompatible with --bulk / --auto / --adjudicate.",
    )
    ingest_parser.add_argument(
        "--remote-loose", action="store_true",
        help="--remote: loosen the rule-likeness gate (issue #80) to also admit "
             "descriptive-but-substantive spans (architecture facts, 'X does Y' "
             "prose) that carry no normative marker (must/never/...). Use when a "
             "downstream adjudicator, not the gate, is your precision stage — e.g. "
             "surfacing what an internal project IS. Default is the strict gate.",
    )
    ingest_parser.add_argument(
        "--remote-batch", type=int, default=5,
        help="--remote: spans per sift_candidates call (default 5). Small batches "
             "survive transport hiccups; the server caps at MCM_SIFT_MAX_SPANS.",
    )
    ingest_parser.add_argument(
        "--remote-batch-timeout", type=float, default=30.0,
        help="--remote: per-batch timeout in seconds (default 30). On a timeout "
             "the batch is halved and retried; transport errors are retried with "
             "backoff; a permanently-failed batch is skipped (fail-open, resumable).",
    )
    ingest_parser.add_argument(
        "--batch", type=int, default=25,
        help="Curated mode: how many candidates to emit per invocation "
             "(default 25). Ignored under --bulk.",
    )
    ingest_parser.add_argument(
        "--offset", type=int, default=0,
        help="Curated mode: start from this candidate index (default 0). "
             "Use to page through a large source in successive runs.",
    )
    ingest_parser.add_argument(
        "--dry-run", action="store_true",
        help="With --bulk, print what would be inserted/updated without "
             "writing. (Curated mode is already no-write.)",
    )
    ingest_parser.add_argument("--config", help="Path to mcm-engine.yaml")
    ingest_parser.add_argument("--project-root", help="Project root directory")
    ingest_parser.set_defaults(func=cmd_ingest)

    # apply-rules — commit adjudication verdicts (the other half of --adjudicate)
    apply_parser = subparsers.add_parser(
        "apply-rules",
        help="Apply adjudication verdicts (JSON from `ingest --rules "
             "--adjudicate`) to the knowledge base.",
        description="Read a JSON array of rule verdicts and commit them "
                    "(add / refine / reinforce / reject) through the configured "
                    "storage backend.",
    )
    apply_parser.add_argument(
        "file", help="Path to the verdicts JSON file, or '-' to read stdin.",
    )
    apply_parser.add_argument(
        "--actor", default="", help="Actor recorded on created/superseded events "
                                    "(default: ingest).",
    )
    apply_parser.add_argument("--source-repo", default="", help="Provenance: source repo.")
    apply_parser.add_argument("--source-ref", default="", help="Provenance: source ref/branch.")
    apply_parser.add_argument("--source-commit", default="", help="Provenance: source commit.")
    apply_parser.add_argument("--config", help="Path to mcm-engine.yaml")
    apply_parser.add_argument("--project-root", help="Project root directory")
    apply_parser.set_defaults(func=cmd_apply_rules)

    args = parser.parse_args()
    try:
        args.func(args)
    except Exception as e:
        from .authority import WrongStoreError
        if not isinstance(e, WrongStoreError):
            raise
        # Authoritative-store binding tripped — fail closed with a clean message,
        # not a traceback (stray-db).
        print(f"error: {e}", file=sys.stderr)
        sys.exit(2)


if __name__ == "__main__":
    main()
