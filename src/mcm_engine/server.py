"""MCMServer — composes FastMCP + DB + tracker + plugins."""
from __future__ import annotations

import importlib
import sys
from pathlib import Path

from mcp.server.fastmcp import FastMCP

from .config import MCMConfig
from .db import KnowledgeDB, log, set_log_path
from .entries import EntriesBackfillError
from .files.watcher import RulesWatcher
from .plugin import MCMPlugin, SearchScope
from .registry import AdapterRegistry
from .schema import migrate_core, migrate_plugin
from .tracker import ScopedTracker
from .tools.corpus import register_corpus_tools
from .tools.decisions import register_decisions_tools
from .tools.knowledge import register_knowledge_tools
from .tools.metrics import register_metrics_tools
from .tools.relations import register_relations_tools
from .tools.rules import register_rules_tools
from .tools.search import register_search_tools
from .tools.session import register_session_tools
from .wiring import Context, build_verified_context


def _load_plugin(spec: str) -> MCMPlugin:
    """Load a plugin from an entry point name or module:Class path."""
    if ":" in spec:
        # Direct module:Class import
        module_path, class_name = spec.rsplit(":", 1)
        module = importlib.import_module(module_path)
        cls = getattr(module, class_name)
        return cls()
    else:
        # Entry point lookup
        if sys.version_info >= (3, 12):
            from importlib.metadata import entry_points
            eps = entry_points(group="mcm_engine.plugins", name=spec)
        else:
            from importlib.metadata import entry_points
            all_eps = entry_points()
            if hasattr(all_eps, "select"):
                eps = all_eps.select(group="mcm_engine.plugins", name=spec)
            else:
                eps = [ep for ep in all_eps.get("mcm_engine.plugins", []) if ep.name == spec]

        for ep in eps:
            cls = ep.load()
            return cls()

        raise ValueError(f"Plugin '{spec}' not found in entry points or as module:Class")


class MCMServer:
    """Main server class that composes all components.

    Usage:
        config = load_config()
        server = MCMServer(config, project_root=Path("."))
        server.run()
    """

    def __init__(
        self,
        config: MCMConfig,
        project_root: Path | None = None,
        *,
        registry: AdapterRegistry | None = None,
    ):
        if project_root is None:
            project_root = Path.cwd()
        self.config = config
        self.project_root = project_root

        # Set up logging
        set_log_path(config.log_path)
        log(f"MCM Engine starting for project '{config.project_name}'")

        # Database — kept for plugin compatibility (plugins write SQL
        # against their own tables on this connection). The engine-side
        # adapters resolved via build_context below are what tools use.
        db_path = config.resolve_db_path(project_root)
        self.db = KnowledgeDB(db_path)
        migrate_core(self.db)

        # Wire engine-managed adapters from config. This is the line
        # that makes the YAML `backends:` block actually take effect at
        # runtime — defect #5 from the cutover test.
        #
        # When backends.storage selects "embedded" + no explicit db_path
        # option, point the embedded adapter at the same db file the
        # plugin layer uses so we don't end up with two separate SQLite
        # connections to different files.
        backends = config.backends
        if backends.storage == "embedded" and "db_path" not in backends.storage_options:
            backends.storage_options["db_path"] = str(db_path)
        if backends.counters == "embedded" and "db_path" not in backends.counters_options:
            backends.counters_options["db_path"] = str(db_path)
        if backends.search == "embedded" and "db_path" not in backends.search_options:
            backends.search_options["db_path"] = str(db_path)

        # Hand build_context the SAME connection so the embedded adapters share
        # it rather than each opening their own to the same file — separate
        # connections self-contend on the write lock and stall `search` for ~20s
        # on the post-search counter bumps (issue #79).
        self.ctx: Context = build_verified_context(
            config, registry=registry, shared_db=self.db)

        # Apply the storage adapter's DDL on first boot. SQLite's
        # legacy path runs migrate_core(self.db) above; non-embedded
        # adapters carry their own ensure_schema(). Idempotent — every
        # statement is gated by IF NOT EXISTS / DO-block guards.
        ensure_schema = getattr(self.ctx.storage, "ensure_schema", None)
        if callable(ensure_schema):
            try:
                ensure_schema()
            except EntriesBackfillError:
                raise  # #236: never serve on entries that do not reproduce the legacy rows
            except Exception as e:
                log(f"ensure_schema failed: {type(e).__name__}: {e}")

        # Tracker — per-session, keyed on the FastMCP session (issue #83). The
        # provider reads the current request's session object; it is only called
        # at tool-call time (never during construction), by which point self.mcp
        # exists and a request context is active.
        self.tracker = ScopedTracker(config.nudges, key_provider=self._session_key)

        # FastMCP server
        instructions = config.server_instructions or (
            f"Knowledge management server for {config.project_name}. "
            "Use search to find knowledge, report_error to log errors and auto-search for fixes, "
            "add_knowledge/add_negative to store findings, and session_start/session_handoff "
            "for session management."
        )
        self.mcp = FastMCP(config.server_name, instructions=instructions)

        # Plugins
        self._plugins: list[MCMPlugin] = []
        self._search_scopes: list[SearchScope] = []
        self._plugin_session_fns: list = []

        # Load plugins
        for spec in config.plugins:
            try:
                plugin = _load_plugin(spec)
                self._plugins.append(plugin)
                log(f"Loaded plugin: {plugin.name}")
            except Exception as e:
                log(f"Failed to load plugin '{spec}': {e}")

        # Apply plugin schemas
        for plugin in self._plugins:
            schema_sql = plugin.get_schema_sql()
            if schema_sql:
                migrate_plugin(self.db, plugin.name, schema_sql, plugin.version)

            # Collect search scopes
            self._search_scopes.extend(plugin.get_search_scopes())

            # Collect session start functions
            if hasattr(plugin, "on_session_start"):
                self._plugin_session_fns.append(plugin.on_session_start)

            # Register plugin nudges
            nudge_fn = plugin.get_nudge
            if nudge_fn:
                self.tracker.register_plugin_nudge(nudge_fn)

        # Register core tools. Each takes the Context built from config,
        # so adapter selection is config-driven all the way through.
        # The raw `db` is still passed for paths that legitimately need
        # SQLite-specific behavior (plugin session callbacks, etc.).
        # Search first (returns the internal search_all function)
        search_all_fn = register_search_tools(
            self.mcp, self.ctx, self.tracker, self._search_scopes,
            project_name=config.project_name,
        )
        self._search_all_fn = search_all_fn

        # Knowledge tools (needs search_all for report_error)
        register_knowledge_tools(
            self.mcp, self.ctx, self.tracker, config.project_name, search_all_fn
        )

        # Session tools (plugin callbacks still receive raw db)
        register_session_tools(
            self.mcp, self.ctx, self.tracker, config.project_name,
            self._plugin_session_fns, plugin_db=self.db,
            invariants_cap=config.resume_invariants_cap,
            field_chars=config.resume_field_chars,
            max_pinned=config.resume_max_pinned,
            metrics_enabled=config.metrics.enabled,
            metrics_report_limit=config.metrics.report_limit,
        )

        # Rules tools
        rules_paths = config.resolve_rules_paths(project_root)
        register_rules_tools(
            self.mcp, self.ctx, self.tracker, config.project_name,
            rules_paths, project_root,
            files_authoritative=config.files_are_authoritative,
        )

        # Relations tools
        register_relations_tools(self.mcp, self.ctx, self.tracker)

        # First-class decisions (record_decision -> kind='decision' + depends_on)
        register_decisions_tools(
            self.mcp, self.ctx, self.tracker, project_name=config.project_name
        )

        # Corpus governance tools (scroll_entries #104, recall_entry #103)
        register_corpus_tools(self.mcp, self.ctx, self.tracker)

        # Session efficiency metrics (record_session_metrics + report)
        register_metrics_tools(
            self.mcp, self.ctx, self.tracker, project_name=config.project_name
        )

        # Register plugin tools
        for plugin in self._plugins:
            try:
                plugin.register_tools(self)
            except Exception as e:
                log(f"Failed to register tools for plugin '{plugin.name}': {e}")

        # Watcher cascade (MCM2-23). Constructed but NOT started here —
        # stdio mode calls sync_once at startup and never starts the
        # background thread; serve mode (start_watcher()) starts the
        # observer for live file→DB cascades.
        rules_paths = config.resolve_rules_paths(project_root)
        primary_rules = rules_paths[0] if rules_paths else project_root / "rules"
        self.watcher: RulesWatcher = RulesWatcher(
            self.ctx.storage, primary_rules, project_root,
        )

        log("MCM Engine ready")

    def _session_key(self):
        """The current request's session object (the key for per-session tracker
        state, issue #83), or None outside a request. Keying on the FastMCP
        ``ServerSession`` gives one stable, weak-referenceable object per client
        connection for both stdio and streamable-HTTP, so trackers evict when the
        session ends. Never raises — a resolution failure falls back to the shared
        default tracker rather than taking down a tool call."""
        try:
            ctx = self.mcp.get_context()
            return getattr(ctx, "session", None)
        except Exception:
            return None

    def start_watcher(self) -> None:
        """Daemon-mode startup: run a one-shot sync and then begin the
        background observer thread. See docs/watcher-cascade.md.

        In `source_of_truth=database` mode the DB is authoritative and rules
        arrive via import_rules with no filesystem; the file->DB sync and the
        observer are both skipped (issue #16). transport.py calls this
        unconditionally — the gate lives here so it can read self.config."""
        if not self.config.files_are_authoritative:
            log("source_of_truth=database: watcher disabled (DB is "
                "authoritative) — no startup sync, no file observer")
            return
        counts = self.watcher.sync_once()
        log(f"sync_rules at startup: {counts}")
        self.watcher.start()

    def stop_watcher(self) -> None:
        """Halt the observer (graceful shutdown)."""
        self.watcher.stop()

    def with_nudge(self, result: str, topic: str | None = None) -> str:
        """Append a behavioral nudge to a result string."""
        nudge = self.tracker.get_nudge(topic)
        if nudge:
            return f"{result}\n\n---\n{nudge}"
        return result

    def run(self):
        """Start the MCP server (stdio transport).

        Per docs/watcher-cascade.md: stdio mode runs sync_once at
        startup so the DB reflects the disk state at the moment the
        session begins, but does NOT start the background observer —
        process lifetime is too short for live file watching to pay
        for itself.
        """
        # In database mode the DB is authoritative; skip the startup file->DB
        # sync entirely (issue #16). Files, if any, are stale projections.
        if self.config.files_are_authoritative:
            try:
                counts = self.watcher.sync_once()
                log(f"sync_rules at stdio startup: {counts}")
            except Exception as e:
                log(f"sync_rules at stdio startup failed (non-fatal): {e}")
                # issue #109: the log above lands in log_path only (never stderr),
                # so the client otherwise serves a stale index with no signal.
                # Record it on the shared Context so search / session_start can
                # warn at the point of use. Fail-open: a stale index is worse
                # unsignalled than signalled, but never block startup.
                self.ctx.stale_index_warning = (
                    f"on-disk rules index may be stale: startup file->DB sync "
                    f"failed ({e}). Rules present in rules/*.md may be missing "
                    f"from search until the server is restarted after the holder "
                    f"clears. A 'no results' here is not proof a rule is absent."
                )
        else:
            log("source_of_truth=database: skipping startup file sync "
                "(DB is authoritative)")
        self.mcp.run()
