"""PreToolUse enforcement hook for mcm-engine v2.

Why this exists: the in-process MCP nudge system (`mcm_engine.tracker`)
only sees MCP tool calls. The model can call file-mutating built-ins
all day without ever calling `search` or `report_error`, silently
bypassing the MCP-first protocol. This hook fires on every built-in
tool call AND every compliance MCP read, tracks the budget, warns
after 3 unanswered built-in calls, and blocks file-mutating tools at
6.

Supports both major agent harnesses:
  - Claude Code: capitalized built-in names (Edit, Write, NotebookEdit,
    Bash); MCP tools as ``mcp__<server>__<tool>``.
  - opencode: lowercase built-in names (edit, write, shell or bash, patch or
    apply_patch); MCP tools as ``<server>_<tool>``.
The hook normalizes both styles internally; users don't have to pick.

Wire it up in `~/.claude/settings.json` or `.claude/settings.local.json`:

    {
      "hooks": {
        "PreToolUse": [
          {
            "matcher": "Edit|Write|NotebookEdit|Bash|mcp__.+?__(search|report_error|sync_rules|session_start|get_resume_context|read_rule)",
            "hooks": [
              {
                "type": "command",
                "command": "mcm-engine hook",
                "timeout": 2
              }
            ]
          }
        ]
      }
    }

Using the ``mcm-engine hook`` subcommand (rather than ``python3 -m
mcm_engine.hooks.mcp_enforcement``) means the hook works under every
install path — ``uv tool install`` isolates mcm-engine in its own venv
that system ``python3`` can't see, but the ``mcm-engine`` binary itself
is always on PATH after install.

State lives in ``<project-root>/.claude/mcp-enforcement-state.json``,
keyed by Claude Code's per-session UUID. The project root is discovered
by walking up from the event's ``cwd`` looking for a ``.git`` directory,
``pyproject.toml``, or an existing ``.claude`` directory; the search
never ascends past ``$HOME``. If no marker is found, state falls back to
``<cwd>/.claude/...`` for backwards compatibility. The file accumulates
one entry per distinct session; delete it any time to start fresh.

Threshold tuning rationale:
  WARN at 3   — three successive built-in calls without an MCP read
                already means the agent has likely drifted past at
                least one moment where the KB should have been
                consulted. The warn is a directive ("look NOW"), not
                a runway counter ("you have N calls left"); a tight
                threshold reinforces that framing.
  BLOCK at 6  — at six file-mutating calls without a single look-first
                call, the project contract is materially violated.
                Block, in language that names the violation.
  Bash exempt from BLOCK — bash-heavy sessions (lots of git, grep, ls)
                are common and legitimate. Bash counts toward the warn
                threshold but never triggers the block.

Compliance MCP tools that RESET the counter:
  - search           — the canonical "look first" call.
  - report_error     — auto-searches for a fix; same effect as search.
  - sync_rules       — confirms the agent has the current rule set.
  - session_start    — fresh session always allowed; counter reset.
  - get_resume_context — same as session_start in spirit.
  - read_rule        — direct read against the knowledge base.

Pure writes (add_knowledge, add_rule, etc.) do NOT reset the counter:
recording AFTER the fact is fine, but it doesn't excuse skipping the
look-first step.
"""
from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from . import coverage
from .clients import canonical_tool, normalize_event
from .deny_table import Context as DenyContext, deny_message, find_denial


# These are the numbers the project contract has always advertised. The code
# had drifted to 3 and 6, which is far too tight to act on: warn-at-3 fired
# twice inside a single turn of read-only investigation, on a topic where the
# knowledge base held nothing to read.
WARN_THRESHOLD = 8
BLOCK_THRESHOLD = 20

# Fixation breaker (advisory, issue: session-metrics). After this many
# CONSECUTIVE edits to the SAME file in one session (a look-first compliance
# read resets it), emit a reframe on stderr asking whether the locus is really
# load-bearing. Purely advisory: fail-open, never blocks, never changes the
# exit code. Env override MCM_FIXATION_THRESHOLD (0 disables). Default 8 aligns
# with the tracker's hyper_focus_threshold — focused work edits one file a few
# times legitimately, so the bar is deliberately high to avoid nagging.
FIXATION_THRESHOLD = 8

# Line-comment prefixes by file extension, for the comment-vs-code split in the
# per-session metric accumulator (Phase 2). Line-prefix heuristic only (no block
# comments) — a cheap, honest approximation, not a parser. Unknown extensions
# count every non-blank added line as code.
_COMMENT_PREFIX = {
    ".py": "#", ".sh": "#", ".rb": "#", ".yaml": "#", ".yml": "#",
    ".toml": "#", ".cfg": "#", ".ini": "#", ".pl": "#", ".r": "#",
    ".js": "//", ".jsx": "//", ".ts": "//", ".tsx": "//", ".go": "//",
    ".rs": "//", ".java": "//", ".c": "//", ".h": "//", ".cpp": "//",
    ".hpp": "//", ".cs": "//", ".kt": "//", ".swift": "//", ".scala": "//",
}


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


# Drop per-session counter entries whose last_reset_at is older than this.
# Each Claude Code session gets a fresh UUID, so without pruning the state
# file accumulates one entry per session forever. 30 days is well past any
# realistic "I want to resume that session" window.
STATE_TTL_SECONDS = 30 * 24 * 3600

# Built-in tools tracked across both Claude Code (capitalized) and
# opencode (lowercase) naming conventions. Stored lowercase; matching is
# case-insensitive so both ``Edit`` (Claude Code) and ``edit`` (opencode)
# count as the same tool.
#
# ``apply_patch`` is opencode-specific; treated as a file mutator and
# subject to blocking, same as Edit/Write.
COUNTED_BUILTIN_TOOLS = frozenset({
    "edit",
    "write",
    "notebookedit",
    "bash",
    "apply_patch",
})

# Subset of the above that are eligible for hard-blocking at the threshold.
# Bash is intentionally NOT here — bash-heavy work is common and legitimate.
BLOCKING_BUILTIN_TOOLS = frozenset({
    "edit",
    "write",
    "notebookedit",
    "apply_patch",
})

# Compliance MCP tools — these are reads against the knowledge layer that
# count as "the agent looked before doing." Matched against the suffix of
# the invocation so the hook works regardless of MCP server name AND
# regardless of the harness's MCP tool naming convention:
#   Claude Code  →  mcp__<server>__search
#   opencode     →  <server>_search   (or sometimes bare ``search``)
COMPLIANCE_TOOL_NAMES = frozenset({
    "search",
    "report_error",
    "sync_rules",
    "session_start",
    "get_resume_context",
    "read_rule",
})

# Claude Code MCP format. Lazy server-name match captures the tool suffix.
_CLAUDE_MCP_TOOL_RE = re.compile(r"^mcp__(.+?)__(.+)$")


# ---------------------------------------------------------------------------
# State helpers
# ---------------------------------------------------------------------------


# Files/directories that mark a project root. Inner-most marker wins so each
# repo gets its own state file even when nested under an umbrella project.
_PROJECT_MARKERS = (".git", "pyproject.toml", ".claude")


def _find_project_root(cwd: Path) -> Path:
    """Walk up from ``cwd`` looking for a project-root marker. Stop at
    ``$HOME`` and at the filesystem root. Return the original ``cwd`` if
    no marker is found within range — preserves backwards compatibility
    with callers and tests that pass an arbitrary directory.
    """
    try:
        start = cwd.resolve()
    except (OSError, RuntimeError):
        return cwd
    try:
        home = Path.home().resolve()
    except (OSError, RuntimeError):
        home = None

    cur = start
    while True:
        for marker in _PROJECT_MARKERS:
            if (cur / marker).exists():
                return cur
        if home is not None and cur == home:
            return cwd
        parent = cur.parent
        if parent == cur:
            return cwd
        cur = parent


def _session_dir(cwd: Path) -> Path:
    # Where the host says the session started (#349, #350), else where this event is.
    raw = os.environ.get("CLAUDE_PROJECT_DIR", "")
    try:
        if raw and os.path.isabs(raw) and os.path.isdir(raw):
            return Path(raw)
    except (OSError, ValueError):
        pass
    return cwd


def _session_home(cwd: Path) -> Path:
    return _find_project_root(_session_dir(cwd))


def _state_path(cwd: Path) -> Path:
    return _session_home(cwd) / ".claude" / "mcp-enforcement-state.json"


def _events_path(cwd: Path) -> Path:
    """Append-only JSONL diagnostic log of warn/block events, alongside the
    state file. Lets thresholds be tuned from real block-rate data rather
    than guesswork. One line per warn/block; silent allows aren't logged."""
    return _session_home(cwd) / ".claude" / "mcp-enforcement-events.jsonl"


def _append_event(path: Path, record: dict[str, Any]) -> None:
    """Append one JSON record. Best-effort: a logging failure must never
    break the user's tool call."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record) + "\n")
    except OSError:
        pass


_INT_FIELDS = ("builtin_calls", "mutator_calls", "lesson_calls", "fixation_run",
               "fixation_events", "interval_only_warns")
_NUMBER_FIELDS = ("last_reset_at", "last_compaction_at")
_DICT_FIELDS = ("metrics", "edited_files", "covered_topics", "injected_topics",
                "lessons_shown", "failure_lookups")
_LIST_FIELDS = ("ambient_suggested",)


def _clean_entry(entry: dict[str, Any]) -> dict[str, Any]:
    """Drop fields of the wrong type (#305), so a hand-edited or half-written
    entry costs its bad fields and not the hook."""
    def wrong(k: str, v: Any) -> bool:
        if k in _INT_FIELDS:
            return isinstance(v, bool) or not isinstance(v, int)
        if k in _NUMBER_FIELDS:
            return isinstance(v, bool) or not isinstance(v, (int, float))
        if k in _DICT_FIELDS:
            return not isinstance(v, dict)
        if k in _LIST_FIELDS:
            return not isinstance(v, list)
        return False
    for k in [k for k, v in entry.items() if wrong(k, v)]:
        del entry[k]
    return entry


def _read_state(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        # Corrupt or unreadable — start fresh rather than fail the tool call.
        return {}
    if not isinstance(data, dict):
        return {}
    return {k: _clean_entry(v) for k, v in data.items() if isinstance(v, dict)}


@contextmanager
def _state_lock(path: Path):
    """Exclusive lock on a sidecar file for one state write. Yields unlocked
    when locking is unavailable or fails: the hook never blocks a tool call."""
    fh = None
    try:
        import fcntl
        fh = open(path.with_suffix(path.suffix + ".lock"), "a", encoding="utf-8")
        fcntl.flock(fh, fcntl.LOCK_EX)
    except Exception:
        pass
    try:
        yield
    finally:
        if fh is not None:
            try:
                fh.close()
            except OSError:
                pass


def _write_state(path: Path, state: dict[str, Any], key: Optional[str] = None) -> None:
    """Write the state file. With ``key``, replace only that agent's entry in
    the file as it is now, so entries other hooks wrote since this one read it
    are kept."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with _state_lock(path):
        if key is not None and key in state:
            fresh = _read_state(path)
            fresh[key] = state[key]
            _prune_stale(fresh, now=time.time())
            state = fresh
        fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(json.dumps(state, indent=2))
            os.replace(tmp, path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise


def _prune_stale(state: dict[str, Any], *, now: float, ttl: float = STATE_TTL_SECONDS) -> None:
    """Drop entries whose last_reset_at is older than ``ttl`` seconds."""
    cutoff = now - ttl
    stale = [
        sid for sid, s in state.items()
        if isinstance(s, dict) and s.get("last_reset_at", now) < cutoff
    ]
    for sid in stale:
        del state[sid]


# ---------------------------------------------------------------------------
# Classification
# ---------------------------------------------------------------------------


def _is_compliance_mcp_tool(tool_name: str) -> bool:
    """True iff ``tool_name`` is a compliance read against the knowledge
    MCP, in any supported naming convention.

    Accepts:
      - ``mcp__<server>__<compliance>``     — Claude Code MCP format
      - ``<server>_<compliance>``           — opencode MCP format
      - ``<compliance>``                     — bare (e.g. via subprocess test)

    The lookup is exact on the trailing compliance-name segment, so a
    third-party MCP server with a tool literally named (say) ``search``
    will register as compliance — which is desirable: any "search" call
    on the knowledge layer counts.
    """
    # Claude Code MCP format.
    m = _CLAUDE_MCP_TOOL_RE.match(tool_name)
    if m is not None and m.group(2) in COMPLIANCE_TOOL_NAMES:
        return True
    # opencode MCP format + bare name.
    for name in COMPLIANCE_TOOL_NAMES:
        if tool_name == name or tool_name.endswith("_" + name):
            return True
    return False


def _normalize_builtin_tool(tool_name: str) -> str | None:
    """Return the canonical lowercase form if ``tool_name`` is a tracked
    built-in (across Claude Code and opencode naming), else None."""
    lowered = canonical_tool(tool_name).lower()
    return lowered if lowered in COUNTED_BUILTIN_TOOLS else None


def _agent_key(event: dict[str, Any]) -> str:
    """State-file key for the agent this hook fired in (issue #144).

    Subagents share the parent's ``session_id``, so counting per session_id
    makes a subagent inherit the parent's nudge streak. ``agent_id`` is the
    documented per-subagent identifier (present for a subagent / in-process
    teammate, absent for the main agent), so compose ``session_id:agent_id``
    when it is present and fall back to the bare session_id otherwise. The
    fallback keeps the main agent's key — and every pre-#144 state file —
    byte-identical to before.

    NOTE: confirm ``agent_id`` actually appears on PreToolUse subagent events
    against a real run; the field is documented but its PreToolUse presence was
    unverified at implementation time. If it never appears, this safely degrades
    to the old session-keyed behavior.
    """
    session_id = str(event.get("session_id", "default"))
    agent_id = event.get("agent_id")
    if agent_id:
        return f"{session_id}:{agent_id}"
    return session_id


# ---------------------------------------------------------------------------
# Decision
# ---------------------------------------------------------------------------


# --- #159 risk-based coverage gate -----------------------------------------
#
# The fixed-8 WARN / 20-edit consultation-gap above is a BLUNT proxy: elapsed
# calls, not retrieval necessity. It is retained as a net (and instrumented, so
# #160 can judge whether it still earns its keep), but the real trigger is this:
# before a CONSEQUENTIAL op (a file mutation, or a deploy/destructive command)
# whose topic has no RESIDENT coverage this session, look first. The hook does
# the lookup itself and injects the result, then allows — never a hard block
# (RULE #61). A typo fix and an EKS cluster upgrade have different memory
# requirements, so routine bash and already-covered topics pass silently.
#
# No LLM classifier (DECISION #39: model-agnostic behind a gateway; the hook is
# on the critical path). Deterministic only; env MCM_COVERAGE_GATE=0 disables.

COVERAGE_GATE_LIMIT = 2
COVERAGE_GATE_TIMEOUT_S = 1.0

# Deploy / config / destructive shell commands. Biased toward recall: a false
# positive costs one extra bounded search; a false negative just falls back to
# the fixed-8 net. Read-only inspection (ls, cat, grep, git status) does not
# match.
_CONSEQUENTIAL_BASH_RE = re.compile(
    r"""(?xi)
    \brm\s+-\w*[rf]                                   |
    \bgit\s+push\b[^\n]*(?:--force|\s-f\b)            |
    \bgit\s+reset\s+--hard\b                          |
    \bgit\s+clean\s+-\w*f                             |
    \b(?:kubectl|oc)\s+(?:delete|apply|drain|cordon|scale|rollout) |
    \beksctl\s+(?:delete|create|upgrade|scale)        |
    \bhelm\s+(?:install|upgrade|uninstall|rollback|delete)        |
    \b(?:terraform|tofu)\s+(?:apply|destroy|import)   |
    \bdocker(?:\s+compose)?\s+(?:down|rm|prune)       |
    \b(?:systemctl|service)\b[^\n]*\b(?:stop|restart|disable)     |
    \bdrop\s+(?:table|database)\b                     |
    \b(?:mkfs|fdisk|truncate)\b                       |
    \bdd\s+if=
    """
)

_CMD_HEAD_RE = re.compile(r"\s*([A-Za-z][\w.\-]*)")


def _file_topic(path: str) -> str:
    """A file mutation's coverage topic: the basename without extension."""
    if not path:
        return ""
    base = os.path.basename(str(path))
    stem = base.rsplit(".", 1)[0] if "." in base else base
    return stem.lower().strip()


def _consequential_op(tool_name: str, event: dict[str, Any]) -> tuple[bool, str]:
    """(is_consequential, topic) for the pending op. File mutators are always
    consequential (topic = file stem); bash is consequential only when it
    matches a deploy/destructive pattern (topic = the command head); everything
    else is not."""
    normalized = _normalize_builtin_tool(tool_name)
    if normalized in BLOCKING_BUILTIN_TOOLS:
        ti = event.get("tool_input") or {}
        path = ti.get("file_path") or ti.get("path") or ti.get("notebook_path") or ""
        return True, _file_topic(path)
    if normalized == "bash":
        ti = event.get("tool_input") or {}
        cmd = ti.get("command") or ""
        if _CONSEQUENTIAL_BASH_RE.search(cmd):
            m = _CMD_HEAD_RE.match(cmd)
            return True, (m.group(1).lower() if m else "")
        return False, ""
    return False, ""


def _gate_http_search(query: str, cwd: Path) -> str:
    try:
        url, headers = _mcp_http_endpoint(cwd)
        if not url:
            return ""
        return mcp_http_call_tool(
            url, "search",
            {"query": query, "scope": "all", "limit": COVERAGE_GATE_LIMIT, "detail": "summary"},
            headers=headers, timeout=COVERAGE_GATE_TIMEOUT_S,
        )
    except Exception:
        return ""


def _observe_search_coverage(
    tool_name: str, event: dict[str, Any], s: dict[str, Any], *, now: float
) -> None:
    """When the agent itself calls search / report_error, record the query topic
    as covered, so the gate does not re-prompt for something just looked up."""
    try:
        m = _CLAUDE_MCP_TOOL_RE.match(tool_name)
        suffix = m.group(2) if m else tool_name
        if suffix not in ("search", "report_error"):
            return
        ti = event.get("tool_input") or {}
        topic = ti.get("query") or ti.get("error_text") or ""
        if topic:
            coverage.record_topic(s, topic, now=now)
    except Exception:
        pass


def _coverage_gate(
    tool_name: str,
    event: dict[str, Any],
    s: dict[str, Any],
    cwd: Path,
    *,
    now: float,
    search=None,
) -> Optional[str]:
    """Risk-based look-first (#159). On a consequential op whose topic has no
    resident coverage, perform the lookup, record coverage, and return an
    injection string. Returns None when the gate does not apply or finds
    nothing. Env MCM_COVERAGE_GATE=0 disables it. Fail-open throughout."""
    if os.environ.get("MCM_COVERAGE_GATE", "1") == "0":
        return None
    try:
        consequential, topic = _consequential_op(tool_name, event)
    except Exception:
        return None
    if not consequential or not topic:
        return None
    try:
        if coverage.is_covered(s, topic, now=now, require_resident=True):
            return None
    except Exception:
        return None

    retriever = search or _gate_http_search
    try:
        result = coverage.hits(retriever(topic, cwd))
    except Exception:
        result = ""
    try:
        coverage.record_topic(s, topic, now=now)
    except Exception:
        pass

    if not result:
        return None
    return (
        f"[mcm-engine] consequential op on '{topic}' with no look-first read "
        f"this session; auto-retrieved (verify before relying on it):\n{result}"
    )


def stamp_compaction_boundary(event: dict[str, Any]) -> None:
    """Mark hook-side coverage non-resident at a compaction boundary (#159), so
    the coverage gate re-prompts for a topic whose retrieved bodies the
    compaction summary dropped. Called by the PreCompact and compaction
    SessionStart hooks (separate processes). Fail-open."""
    try:
        cwd_raw = event.get("cwd") or os.getcwd()
        sp = _state_path(Path(cwd_raw))
        state = _read_state(sp)
        key = _agent_key(event)
        entry = state.setdefault(key, {"last_reset_at": time.time()})
        coverage.note_compaction(entry)
        _write_state(sp, state, key)
    except Exception:
        pass


def _decide(
    tool_name: str,
    session_state: dict[str, Any],
) -> tuple[int, str]:
    """Return (exit_code, message_for_stderr) for a single tool call.

    Mutates ``session_state`` in place so the caller can persist it.
    """
    if _is_compliance_mcp_tool(tool_name):
        session_state["builtin_calls"] = 0
        session_state["mutator_calls"] = 0
        # A look-first read breaks a fixation run: pausing to consult is exactly
        # the behavior the breaker wants to elicit, so it clears the streak.
        session_state["fixation_locus"] = None
        session_state["fixation_run"] = 0
        # Clear the once-per-crossing nudge state so the NEXT streak gets a full
        # nudge again (issue #144). Without this reset the full text would never
        # reappear after the first crossing of the whole session.
        session_state["warn_emitted"] = False
        session_state["gap_emitted"] = False
        session_state["last_reset_at"] = time.time()
        return 0, ""

    normalized = _normalize_builtin_tool(tool_name)
    if normalized is None:
        return 0, ""

    # `builtin_calls` is the total (mutators + bash), and drives the warning.
    # `mutator_calls` counts only file mutators, and is the ONLY thing that
    # drives the block. Read-only Bash inflates the total (so a bash-heavy
    # stretch still gets nudged) but must never push an edit into a block —
    # bash IS looking, not leaping.
    session_state["builtin_calls"] = session_state.get("builtin_calls", 0) + 1
    is_mutator = normalized in BLOCKING_BUILTIN_TOOLS
    if is_mutator:
        session_state["mutator_calls"] = session_state.get("mutator_calls", 0) + 1

    total = session_state["builtin_calls"]
    mutators = session_state.get("mutator_calls", 0)

    if is_mutator and mutators >= BLOCK_THRESHOLD:
        # Fail-open (issue #19): this is a CONSULTATION GAP, not a block. The
        # edit is ALWAYS allowed (return 0) — the hook asks the human to approve
        # (main() sets permissionDecision "ask") rather than denying, so a
        # restricted-tool subagent is never stranded. main() records a
        # `consultation_gap` event.
        #
        # Once per crossing (issue #144): the human still gets an approval
        # prompt on EVERY edit over the threshold — that is the gate — but the
        # full ~1 KB reason is injected only the first time. Later edits in the
        # same streak carry a one-line reason, so the gate stays while the token
        # cost does not repeat.
        if not session_state.get("gap_emitted"):
            session_state["gap_emitted"] = True
            msg = (
                "[mcm-engine] CONSULTATION GAP recorded — "
                f"{mutators} file edits this session with no look-first MCP read. "
                "The hook does NOT deny it — it asks the human to approve, which "
                "is the escape hatch a restricted-tool subagent would otherwise "
                "not have. The gap is logged to "
                ".claude/mcp-enforcement-events.jsonl and counts against this "
                "session's informed-vs-blind ratio. The knowledge base is "
                "authoritative for project specifics, not your pretrained weights "
                "— strongly recommended next: call a KB search before continuing. "
                f"Reset tools: {', '.join(sorted(COMPLIANCE_TOOL_NAMES))}."
            )
        else:
            msg = (
                f"[mcm-engine] consultation gap: {mutators} edits, no look-first "
                "MCP read. Approve to proceed; a `search` clears it."
            )
        return 0, msg

    if total >= WARN_THRESHOLD and os.environ.get("MCM_COUNT_NAG") == "1":
        # Once per crossing (issue #144): the full directive is injected the
        # first time the streak crosses the threshold; after that, a short
        # reminder every WARN_THRESHOLD further calls, and nothing in between.
        # Before this fix the full ~1 KB text was re-attached to EVERY built-in
        # call until a reset tool ran — 3,457 times in one measured session.
        if not session_state.get("warn_emitted"):
            session_state["warn_emitted"] = True
            msg = (
                "[mcm-engine] STOP. Project contract requires a knowledge-base "
                "search before further work.\n"
                f"You have made {total} built-in tool calls "
                f"({mutators} edits) this session with no look-first MCP read. "
                "This is not a runway counter — it is a directive. The next "
                "action should be the MCP knowledge `search` tool with a query matching "
                "the topic at hand, NOT another Edit/Write/Bash. If the search "
                "returns nothing relevant, say so explicitly in your reply and "
                "then continue. Confidently asserting project-specific facts "
                "from pretrained memory is the failure mode this hook exists to "
                "catch.\n"
                "\n"
                f"At {BLOCK_THRESHOLD} edits this asks Eric to approve instead. "
                f"Reset tools: "
                f"{', '.join(sorted(COMPLIANCE_TOOL_NAMES))}."
            )
            return 0, msg
        # Already nudged this streak: a terse reminder on a throttle, else silent.
        since_cross = total - WARN_THRESHOLD
        if since_cross > 0 and since_cross % WARN_THRESHOLD == 0:
            return 0, (
                f"[mcm-engine] reminder: still no look-first MCP read "
                f"({total} built-in calls). A `search` clears this."
            )
        return 0, ""

    return 0, ""


# ---------------------------------------------------------------------------
# Ambient recall (issue #35) — OPT-IN, default OFF, experimental.
#
# When MCM_AMBIENT_RECALL is truthy, a file-mutator event triggers a BEST-EFFORT
# KB search keyed on the edited file path, and the top rule hit is surfaced as an
# advisory stderr line ("hook as muse"). It NEVER blocks, never changes the exit
# code, and silently skips on ANY error/timeout/backend-unavailable. Enabling it
# needs `uv tool install --reinstall` to take effect in the live hook, and it
# should be tuned before broad use — it adds a search to every qualifying call,
# and which backend it hits depends on the cwd's config. Default OFF so the
# hook's behavior is byte-identical to today unless you opt in.
# ---------------------------------------------------------------------------

AMBIENT_ENV = "MCM_AMBIENT_RECALL"
AMBIENT_MAX_PER_SESSION = 8
AMBIENT_TIMEOUT_S = 1.0
_AMBIENT_TRUTHY = {"1", "true", "on", "yes"}


def _ambient_enabled() -> bool:
    return os.environ.get(AMBIENT_ENV, "").strip().lower() in _AMBIENT_TRUTHY


def _ambient_query(tool_name: str, event: dict) -> Optional[str]:
    """Implicit query from a file-mutator event's path (basename tokens); None
    for non-mutator events or when no path is present."""
    if _normalize_builtin_tool(tool_name) not in BLOCKING_BUILTIN_TOOLS:
        return None
    ti = event.get("tool_input") or {}
    path = ti.get("file_path") or ti.get("path") or ti.get("notebook_path")
    if not path:
        return None
    stem = Path(str(path)).stem
    toks = [t for t in re.split(r"[^A-Za-z0-9]+", stem) if len(t) > 2]
    return " ".join(toks) if toks else None


# ---------------------------------------------------------------------------
# Fixation breaker (advisory) — a per-turn rabbit-hole circuit-breaker.
#
# Prior art (StuckLoopDetection, circuit-breaker patterns) detects a stuck agent
# by EXTERNAL observation rather than asking the model to notice. The hook is
# already that external observer: it sees every mutator's file path and holds
# per-session state. The signal here is deliberately narrow and honest — N
# CONSECUTIVE edits to one file with no compliance read in between — because the
# hook fires PreToolUse and has no test-pass/progress signal to lean on.
# ---------------------------------------------------------------------------


def _fixation_threshold() -> int:
    """Effective threshold: env MCM_FIXATION_THRESHOLD overrides the default;
    0 disables the breaker; a malformed value falls back to the default."""
    raw = os.environ.get("MCM_FIXATION_THRESHOLD", "").strip()
    if not raw:
        return FIXATION_THRESHOLD
    try:
        v = int(raw)
    except ValueError:
        return FIXATION_THRESHOLD
    return v if v >= 0 else FIXATION_THRESHOLD


def _mutator_path(tool_name: str, event: dict) -> Optional[str]:
    """The file path a mutator tool targets, or None for non-mutators / no path."""
    if _normalize_builtin_tool(tool_name) not in BLOCKING_BUILTIN_TOOLS:
        return None
    ti = event.get("tool_input") or {}
    path = ti.get("file_path") or ti.get("path") or ti.get("notebook_path")
    return str(path) if path else None


def _fixation_check(
    tool_name: str, event: dict, session_state: dict[str, Any]
) -> Optional[str]:
    """Track consecutive same-file edits and return a reframe advisory once the
    run reaches the threshold (then again at each multiple, to throttle). Mutates
    ``session_state`` (fixation_locus / fixation_run / fixation_events). Returns
    None for non-mutator events, a different-file edit, or a below-threshold run.
    Never blocks — the caller always keeps _decide's exit code.
    """
    threshold = _fixation_threshold()
    if threshold <= 0:
        return None
    path = _mutator_path(tool_name, event)
    if path is None:
        return None

    if path == session_state.get("fixation_locus"):
        run = session_state.get("fixation_run", 0) + 1
    else:
        session_state["fixation_locus"] = path
        run = 1
    session_state["fixation_run"] = run

    if run >= threshold and run % threshold == 0:
        session_state["fixation_events"] = session_state.get("fixation_events", 0) + 1
        return (
            f"[mcm-engine] FIXATION CHECK — {run} consecutive edits to {path} "
            "this session with no look-first MCP read in between. Step back: is "
            "this the load-bearing problem, or can you route around it (stub it, "
            "skip the test, defer, or ask)? If a hygiene trigger is pushing you "
            "to keep hammering this one spot, that trigger may be wrong here."
        )
    return None


# ---------------------------------------------------------------------------
# Per-session code-metric accumulation (Phase 2) — feeds the SessionEnd hook.
#
# The PreToolUse hook is the only place that sees every mutator's tool_input, so
# it is where LOC / churn / comment-ratio are tallied. DIAGNOSTIC ONLY — these
# numbers are never a target. Deliberately cheap and honest (line counts, not a
# real diff): precision here would cost far more than the signal is worth.
# ---------------------------------------------------------------------------


def _line_count(text: str) -> int:
    return text.count("\n") + 1 if text else 0


def _comment_code_split(text: str, ext: str) -> tuple[int, int]:
    """(comment_lines, code_lines) among the non-blank lines of ``text``, by the
    line-prefix heuristic. Unknown extensions count all non-blank lines as code."""
    prefix = _COMMENT_PREFIX.get(ext.lower())
    comment = code = 0
    for line in text.splitlines():
        st = line.strip()
        if not st:
            continue
        if prefix and st.startswith(prefix):
            comment += 1
        else:
            code += 1
    return comment, code


def _accumulate_metrics(
    tool_name: str, event: dict, session_state: dict[str, Any]
) -> None:
    """Tally per-session code metrics from a mutator's tool_input into
    ``session_state['metrics']``. Best-effort; the caller swallows exceptions.

    loc_churned is a proxy: re-editing a file already touched THIS session is
    counted as rework (the agent-attributed 'wasted work' signal). It is not a
    line-level add-then-delete diff — deliberately, to stay cheap."""
    norm = _normalize_builtin_tool(tool_name)
    if norm not in BLOCKING_BUILTIN_TOOLS:
        return
    ti = event.get("tool_input") or {}
    path = ti.get("file_path") or ti.get("path") or ti.get("notebook_path")

    removed_lines = 0
    if norm == "write":
        added_text = str(ti.get("content") or "")
    elif norm == "edit":
        added_text = str(ti.get("new_string") or "")
        removed_lines = _line_count(str(ti.get("old_string") or ""))
    else:  # notebookedit / apply_patch — shapes vary; count what we can find.
        added_text = str(ti.get("new_source") or ti.get("content") or "")

    added_lines = _line_count(added_text)
    ext = Path(str(path)).suffix if path else ""
    comment_lines, code_lines = _comment_code_split(added_text, ext)

    m = session_state.setdefault("metrics", {})
    m["loc_added"] = m.get("loc_added", 0) + added_lines
    m["loc_removed"] = m.get("loc_removed", 0) + removed_lines
    m["comment_lines_added"] = m.get("comment_lines_added", 0) + comment_lines
    m["code_lines_added"] = m.get("code_lines_added", 0) + code_lines

    if path:
        ef = session_state.setdefault("edited_files", {})
        prior = ef.get(path, 0)
        ef[path] = prior + 1
        m["edit_cycles_max"] = max(m.get("edit_cycles_max", 0), prior + 1)
        if prior > 0:
            m["loc_churned"] = m.get("loc_churned", 0) + added_lines + removed_lines


def _default_ambient_search(query: str, cwd: Path):
    """Best-effort ambient recall — returns ``(title, file_path)`` of the top
    rule hit or None. Adapts to how the KB is reached (issue #57/#58):

    - If ``.mcp.json`` declares an HTTP transport (a local OR remote mcm-engine
      server), go through the MCP `search` tool over HTTP. The hook never opens
      a database in this case — the server owns the KB.
    - Otherwise (stdio transport / no server, i.e. an embedded local store), the
      KB *is* a local database on this machine and reading it directly is reading
      the authoritative store, not a shadow. The stray-db `authoritative_store`
      guard keeps that honest.

    The caller bounds this with a timeout and swallows every exception."""
    url, headers = _mcp_http_endpoint(cwd)
    if url:
        return _mcp_http_recall(url, query, headers=headers)
    return _local_recall(query, cwd)


def _mcp_http_endpoint(cwd: Path) -> tuple[Optional[str], dict]:
    """Resolve the MCP HTTP endpoint as ``(url, headers)`` (headers may be empty).

    URL precedence: ``MCM_MCP_URL`` env, else the first ``type: http`` server in
    ``.mcp.json``. Headers come from that server entry's ``headers`` block (so a
    per-user bearer token in `.mcp.json` is honored), and ``MCM_MCP_TOKEN`` adds
    ``Authorization: Bearer <token>`` when no auth header is otherwise present
    (issue #74). Returns ``(None, {})`` for stdio / no server."""
    env_url = os.environ.get("MCM_MCP_URL", "").strip()
    url: Optional[str] = env_url or None
    headers: dict = {}
    seen: set = set()
    for base in (_session_dir(cwd), _session_home(cwd)):
        p = base / ".mcp.json"
        if p in seen or not p.exists():
            continue
        seen.add(p)
        try:
            servers = (json.loads(p.read_text(encoding="utf-8")) or {}).get("mcpServers", {})
        except Exception:
            continue
        for entry in servers.values():
            if not (isinstance(entry, dict) and entry.get("url")
                    and entry.get("type", "http") == "http"):
                continue
            # With an env-fixed URL, only adopt headers from the matching entry;
            # otherwise take the first http entry's url + headers.
            if env_url and entry["url"] != env_url:
                continue
            url = url or entry["url"]
            h = entry.get("headers")
            if isinstance(h, dict):
                headers = {str(k): str(v) for k, v in h.items()}
            break
        else:
            continue
        break
    token = os.environ.get("MCM_MCP_TOKEN", "").strip()
    if token and not any(k.lower() == "authorization" for k in headers):
        headers["Authorization"] = f"Bearer {token}"
    return (url, headers) if url else (None, {})


def _mcp_http_url(cwd: Path) -> Optional[str]:
    """Back-compat shim: the URL only. Prefer ``_mcp_http_endpoint`` for auth."""
    return _mcp_http_endpoint(cwd)[0]


def _mcp_http_recall(url: str, query: str, *, headers: Optional[dict] = None):
    """Call the remote `search` tool over the MCP HTTP transport and parse the
    top rule hit. Never opens a local db. Best-effort; may raise (caller guards)."""
    return _parse_top_rule(mcp_http_call_tool(
        url, "search", {"query": query, "scope": "rules", "limit": 1}, headers=headers))


def mcp_http_call_tool(
    url: str, name: str, arguments: dict, *,
    headers: Optional[dict] = None, timeout: Optional[float] = None,
) -> str:
    """Call an MCP tool over streamable HTTP and return its text content.
    ``headers`` carries auth (#74); ``timeout`` bounds the whole call (#75).
    Never opens a local db. May raise (caller guards)."""
    from .mcp_http import call_tools_any

    return call_tools_any(url, [(name, arguments)], headers=headers, timeout=timeout)[0]


def _parse_top_rule(text: str):
    """Pull ``(title, file_path)`` out of the `search` tool's rendered text —
    the first `[RULE #id] Title (category)` line and a `File:` line if present."""
    if not text:
        return None
    title = file_path = None
    for line in text.splitlines():
        s = line.strip()
        if title is None and s.startswith("["):
            after = s.split("]", 1)[1].strip() if "]" in s else s
            title = re.sub(r"\s*\([^)]*\)\s*$", "", after).strip() or None
        elif s.startswith("File:"):
            file_path = s.split(":", 1)[1].strip() or None
    return (title, file_path) if title else None


def _local_recall(query: str, cwd: Path):
    """Ambient recall against a local embedded store (stdio / no-server case).
    Reads the AUTHORITATIVE local KB directly — legitimate on the machine that
    owns it. Guarded by stray-db (authoritative_store) via build_verified_context."""
    from ..config import load_config
    from ..wiring import build_verified_context

    config = load_config(project_root=_find_project_root(cwd))
    ctx = build_verified_context(config)
    hits = ctx.search.search_entries(query, kinds={"rule"}, limit=1)
    if not hits:
        return None
    e = ctx.storage.find_entry("rule", hits[0].entity_id)
    if e is None:
        return None
    return (e.title, e.facets.get("file_path"))


def _ambient_recall(tool_name, event, session_state, cwd, *, search=None) -> Optional[str]:
    """Opt-in ambient recall. Returns one advisory line or None. NEVER raises,
    never blocks longer than AMBIENT_TIMEOUT_S. Mutates ``session_state`` (the
    per-session dedup list) only when enabled."""
    if not _ambient_enabled():
        return None
    query = _ambient_query(tool_name, event)
    if not query:
        return None
    suggested = session_state.setdefault("ambient_suggested", [])
    if len(suggested) >= AMBIENT_MAX_PER_SESSION:
        return None
    run = search or _default_ambient_search
    box: dict = {}

    def _work():
        try:
            box["r"] = run(query, cwd)
        except Exception:
            box["r"] = None

    t = threading.Thread(target=_work, daemon=True)
    t.start()
    t.join(AMBIENT_TIMEOUT_S)
    hit = box.get("r")
    if not hit:
        return None
    title, file_path = hit
    key = file_path or title
    if not key or key in suggested:
        return None
    suggested.append(key)
    tail = f" (read_rule {file_path})" if file_path else ""
    return f"💡 relevant memory: {title}{tail}"


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def _bash_denial(tool_name: str, event: dict, s: dict, cwd: Path):
    if _normalize_builtin_tool(tool_name) != "bash":
        return None
    cmd = (event.get("tool_input") or {}).get("command") or ""
    if not cmd:
        return None
    ctx = DenyContext(cwd=cwd, edited_files=frozenset(s.get("edited_files") or ()))
    return find_denial(cmd, ctx)


def main(argv: list[str] | None = None) -> int:
    """Read a PreToolUse event from stdin and decide whether to allow it.

    Exit codes follow Claude Code's hook convention:
      0 — allow (may emit a warning via stderr; tool proceeds).
      2 — block (stderr text is shown to the model as feedback).
      Any other non-zero is treated by the harness as an unexpected error.
    """
    raw = sys.stdin.read()
    try:
        event = json.loads(raw) if raw else {}
    except json.JSONDecodeError:
        # If the event payload is malformed, fail open. Better to over-allow
        # than to brick the harness on a contract drift.
        return 0

    if not isinstance(event, dict):
        return 0
    normalize_event(event)
    tool_name = event.get("tool_name", "")
    session_id = event.get("session_id", "default")
    cwd_raw = event.get("cwd", os.getcwd())
    cwd = Path(cwd_raw) if cwd_raw else Path.cwd()

    # Per-agent counter key (issue #144). A subagent shares the parent's
    # `session_id` (its transcript lives under the parent session dir), so
    # keying state on session_id alone makes a freshly spawned subagent inherit
    # the parent's nudge streak — nudges it never saw (KB FINDING #462/#490).
    # `agent_id` is the documented per-subagent identifier and is absent for the
    # main agent, so the composite key isolates subagents while leaving the main
    # agent's key (and all prior behavior) unchanged.
    state_key = _agent_key(event)

    sp = _state_path(cwd)
    state = _read_state(sp)
    _prune_stale(state, now=time.time())
    s = state.setdefault(state_key, {
        "builtin_calls": 0,
        "last_reset_at": time.time(),
        "first_seen_at": _now_iso(),
    })
    s.setdefault("first_seen_at", _now_iso())
    s.setdefault("last_reset_at", time.time())

    # Known-bad Bash commands are denied outright (#208), the one place this
    # hook says no. A fault inside the check allows the call.
    try:
        denied = _bash_denial(tool_name, event, s, cwd)
    except Exception:
        denied = None
    if denied is not None:
        _append_event(_events_path(cwd), {
            "ts": time.time(),
            "session_id": session_id,
            "tool": tool_name,
            "action": "deny",
            "pattern": denied.id,
        })
        reason = deny_message(denied)
        print(reason, file=sys.stderr)
        print(json.dumps({"hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }}))
        return 0

    exit_code, message = _decide(tool_name, s)

    # #159 risk-based coverage gate. Record coverage from the agent's own
    # look-first calls, then — on a consequential op with no resident coverage —
    # do the lookup and inject it. Mutates `s` (coverage), so it runs before
    # _write_state. Fail-open: any error yields no gate message.
    now_gate = time.time()
    try:
        _observe_search_coverage(tool_name, event, s, now=now_gate)
    except Exception:
        pass
    try:
        gate_msg = _coverage_gate(tool_name, event, s, cwd, now=now_gate)
    except Exception:
        gate_msg = None
    try:
        consequential_op, _ = _consequential_op(tool_name, event)
    except Exception:
        consequential_op = False

    # #159 instrumentation: the fixed-8 interval is kept as a net; count how
    # often it warns on a NON-consequential op — a catch the risk gate would not
    # have made. Must be bumped BEFORE _write_state so it persists. ("Useful"
    # needs outcome data, which is #160; this is the honest proxy.)
    _norm_tool = _normalize_builtin_tool(tool_name)
    _at_gap_now = (
        _norm_tool in BLOCKING_BUILTIN_TOOLS
        and s.get("mutator_calls", 0) >= BLOCK_THRESHOLD
    )
    interval_only = bool(message) and not _at_gap_now and not consequential_op
    if interval_only:
        s["interval_only_warns"] = s.get("interval_only_warns", 0) + 1

    # Fixation breaker (advisory). Mutates `s` (fixation run counters) so it must
    # run before _write_state. Fail-open: any error yields no advisory and never
    # affects the exit code.
    try:
        fixation = _fixation_check(tool_name, event, s)
    except Exception:
        fixation = None

    # Per-session code-metric accumulation (Phase 2). Best-effort; mutates `s`
    # before _write_state so the SessionEnd hook can read the totals.
    try:
        _accumulate_metrics(tool_name, event, s)
    except Exception:
        pass

    # Opt-in ambient recall (#35). Never raises, never blocks; mutates `s` (the
    # dedup list) only when MCM_AMBIENT_RECALL is set, so it's a no-op otherwise.
    # Computed before _write_state so the per-session dedup list persists.
    try:
        ambient = _ambient_recall(tool_name, event, s, cwd)
    except Exception:
        ambient = None

    # Lessons matching the pending action (#210). Mutates `s` (dedup map).
    try:
        from .lessons import lessons_for
        lesson = lessons_for(tool_name, event, s, cwd)
    except Exception:
        lesson = None

    try:
        _write_state(sp, state, state_key)
    except OSError:
        # State write failures shouldn't block the user's tool call.
        pass

    # Diagnostic event log: record consultation-gaps + warns (not silent
    # allows or compliance resets) so the thresholds can be tuned from real
    # data. A gap is a would-have-blocked mutator at/over BLOCK_THRESHOLD;
    # under fail-open (#19) it is recorded, not blocked — exit stays 0.
    normalized = _normalize_builtin_tool(tool_name)
    at_gap = (
        normalized in BLOCKING_BUILTIN_TOOLS
        and s.get("mutator_calls", 0) >= BLOCK_THRESHOLD
    )
    action = "consultation_gap" if at_gap else ("warn" if message else "")
    if action:
        _append_event(_events_path(cwd), {
            "ts": time.time(),
            "session_id": session_id,
            "tool": tool_name,
            "action": action,
            "builtin_calls": s.get("builtin_calls", 0),
            "mutator_calls": s.get("mutator_calls", 0),
        })

    # #159 instrumentation: log the interval-only catch (counter already bumped
    # before the state write above) so #160 can judge whether the net still
    # earns its keep.
    if interval_only:
        _append_event(_events_path(cwd), {
            "ts": time.time(),
            "session_id": session_id,
            "tool": tool_name,
            "action": "interval_only_warn",
            "count": s.get("interval_only_warns", 0),
        })
    if gate_msg:
        _append_event(_events_path(cwd), {
            "ts": time.time(),
            "session_id": session_id,
            "tool": tool_name,
            "action": "coverage_gate",
        })
    if lesson is not None:
        _append_event(_events_path(cwd), {
            "ts": time.time(),
            "session_id": session_id,
            "tool": tool_name,
            "action": "lessons",
            "status": lesson.status,
            "query": lesson.query,
            "ids": lesson.ids,
            "ms": lesson.ms,
        })
    if fixation:
        _append_event(_events_path(cwd), {
            "ts": time.time(),
            "session_id": session_id,
            "tool": tool_name,
            "action": "fixation",
            "locus": s.get("fixation_locus"),
            "run": s.get("fixation_run", 0),
        })

    # A CONSULTATION GAP ESCALATES TO THE HUMAN, not to a dead end.
    #
    # RULE #61 recorded the reason for never blocking as fail-open safety: a
    # block would strand the agent when the knowledge backend is down, "the one
    # moment it cannot call a reset tool". That is false, and tested: the
    # counter resets in _decide on the PreToolUse ATTEMPT, before the tool runs
    # and regardless of whether it succeeds. A down backend traps nothing.
    #
    # The real trap was never written down: a subagent with a restricted
    # toolset. `statusline-setup` ships with Read and Edit and no MCP tools at
    # all, so a hard deny would strand it permanently with nothing it could call
    # to recover. So the hook still never denies. It asks, and the human decides
    # -- which turns the worst case from a stuck agent into one click, and
    # covers the restricted-subagent trap at the same time.
    ask_reason = message if at_gap else None

    out = message
    if fixation:
        out = f"{out}\n{fixation}" if out else fixation
    if ambient:
        out = f"{out}\n{ambient}" if out else ambient
    if gate_msg:
        out = f"{out}\n{gate_msg}" if out else gate_msg
    if lesson is not None and lesson.text:
        out = f"{out}\n{lesson.text}" if out else lesson.text
    if out:
        # THE MODEL ONLY SEES STDERR ON EXIT 2. This hook is deliberately
        # fail-open (issue #19) and never returns 2, so for years every nudge
        # it produced went to a stream nobody reads: an agent ran several
        # hundred built-in tool calls in one session and received none of them.
        #
        # The non-blocking channel is JSON on STDOUT, which is what
        # hooks/session_start.py already uses successfully. stderr is kept as
        # well, so `mcm-engine hook` still says something useful when a human
        # runs it by hand and so existing tests keep their assertion.
        print(out, file=sys.stderr)
        if exit_code == 0:
            hso: dict[str, Any] = {"hookEventName": "PreToolUse"}
            if ask_reason:
                hso["permissionDecision"] = "ask"
                hso["permissionDecisionReason"] = out
            else:
                hso["additionalContext"] = out
            try:
                print(json.dumps({"hookSpecificOutput": hso}))
            except Exception:
                pass
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
