"""UserPromptSubmit hook (issue #157): task-aware retrieval + inject.

When a new prompt references history (prior decisions, prior failures,
established preferences, ongoing work), search the KB and inject the result via
hookSpecificOutput.additionalContext BEFORE the model reasons, and record the
topic as covered (hooks/coverage.py). A prompt that references no history is a
fast no-op — the classifier returns early before any search.

Deterministic classifier only. No LLM: mcm runs model-agnostic behind a LiteLLM
gateway (DECISION #39), so an LLM-evaluated hook would be a gateway round-trip
on the critical path, and this hook blocks prompt processing until it returns.

Fail-open (RULE #61): any error -> inject nothing, exit 0. Never trap the agent.

Claude Code settings wiring (manual; there is no in-repo installer):
  "hooks": {
    "UserPromptSubmit": [
      {"hooks": [{"type": "command", "command": "mcm-engine user-prompt-submit"}]}
    ]
  }
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Callable, Optional

from ..tunables import env_int
from . import coverage
from .mcp_enforcement import (
    _agent_key,
    _mcp_http_endpoint,
    _read_state,
    _state_path,
    _write_state,
    mcp_http_call_tool,
)

SEARCH_TIMEOUT_S = 1.0
SEARCH_LIMIT = 3

# Issue #172: a hard ceiling on the injected additionalContext. Even with the
# per-hit caps (#171), a prompt naming several identifiers can pull enough to
# bloat the turn (observed 11-12 KB injections, larger than CLAUDE.md, which
# Claude Code persisted as "Output too large"). Truncate at a hit boundary and
# point at the live tool. 0 disables.
def inject_max_bytes() -> int:
    return max(0, env_int("MCM_INJECT_MAX_BYTES", 2048))


_SHOWN_KEYWORD_CHARS = 64


def _bounded_context(result: str, query: str) -> str:
    """The whole additionalContext, never over inject_max_bytes(). Cuts at a
    hit boundary (hits are joined by a blank line) and points at the live
    tool."""
    shown = query[:_SHOWN_KEYWORD_CHARS]
    prefix = (
        f"[mcm-engine] This request references prior work; auto-retrieved for "
        f"'{shown}' (verify relevance before relying on it):\n"
    )
    cap = inject_max_bytes()
    whole = prefix + result
    if cap <= 0 or len(whole.encode("utf-8")) <= cap:
        return whole
    pointer = f"\n\n(truncated — run search('{shown}') for the rest)"
    budget = max(0, cap - len(prefix.encode("utf-8")) - len(pointer.encode("utf-8")))
    kept: list[str] = []
    used = 0
    for hit in result.split("\n\n"):
        add = len(hit.encode("utf-8")) + (2 if kept else 0)
        if used + add > budget:
            break
        kept.append(hit)
        used += add
    if not kept:
        # A single hit already blows the budget: hard-cut its bytes.
        kept = [result.encode("utf-8")[:budget].decode("utf-8", "ignore")]
    whole = prefix + "\n\n".join(kept) + pointer
    return whole.encode("utf-8")[:cap].decode("utf-8", "ignore")

# Phrases that signal the prompt leans on something from before this turn:
# prior decisions, prior failures, established preferences, or ongoing work.
# Matched on word boundaries (so "still" does not fire inside "distill").
_HISTORY_SIGNALS = (
    r"again", r"last time", r"earlier", r"previously", r"before",
    r"we (?:decided|agreed|chose|said|discussed|did|had|use|used)",
    r"you (?:said|told|mentioned|suggested|recommended)",
    r"remember", r"recall", r"as (?:before|usual|discussed|decided)",
    r"the usual", r"like (?:before|last time)", r"revert", r"undo",
    r"same (?:error|bug|issue|problem|thing)", r"that (?:error|bug|issue)",
    r"continue", r"resume", r"where we left off", r"still (?:failing|broken)",
    r"the plan", r"our (?:convention|standard|policy)", r"why did we",
    r"how did we", r"keep (?:getting|hitting)", r"known (?:issue|bug)",
)
_HISTORY_RE = re.compile(r"\b(?:" + "|".join(_HISTORY_SIGNALS) + r")\b", re.I)

# Tokens too common to be a useful FTS query on their own.
_STOPWORDS = frozenset({
    "the", "and", "for", "with", "that", "this", "from", "have", "has", "had",
    "was", "were", "are", "you", "your", "our", "its", "it's", "they", "them",
    "then", "than", "when", "what", "why", "how", "did", "does", "doing", "done",
    "can", "could", "should", "would", "will", "shall", "may", "might", "must",
    "about", "into", "onto", "over", "under", "again", "still", "same", "like",
    "last", "time", "before", "after", "earlier", "previously", "remember",
    "recall", "continue", "resume", "revert", "undo", "please", "let", "lets",
    "want", "need", "make", "made", "get", "got", "set", "use", "used", "using",
    "work", "working", "thing", "things", "stuff", "some", "any", "all", "one",
    "two", "now", "here", "there", "which", "where", "while", "been", "being",
})

_WORD_RE = re.compile(r"[A-Za-z][A-Za-z0-9_]*")


def _pick_keyword(prompt: str) -> str:
    """Pick the single most distinctive token for an ANDed FTS5 query.

    One token, not a sentence: search ANDs every token, so a phrase usually
    returns nothing. Prefer an identifier-shaped token (snake_case, has a digit,
    or interior capital — these name project artifacts); otherwise the longest
    non-stopword word of 4+ chars. Returns "" when nothing usable is found, so
    the caller skips the search rather than fire a hopeless one."""
    words = _WORD_RE.findall(prompt)

    def is_identifier(w: str) -> bool:
        return "_" in w or any(c.isdigit() for c in w) or bool(re.search(r"[a-z][A-Z]", w))

    identifiers = [w for w in words if is_identifier(w)]
    if identifiers:
        return max(identifiers, key=len).lower()

    candidates = [w for w in words if len(w) >= 4 and w.lower() not in _STOPWORDS]
    if not candidates:
        return ""
    return max(candidates, key=len).lower()


def classify(prompt: str) -> tuple[bool, str]:
    """Return (is_historical, query). query is "" when the prompt is not
    historical or no usable keyword could be extracted (either way: no search)."""
    if not prompt or not _HISTORY_RE.search(prompt):
        return (False, "")
    return (True, _pick_keyword(prompt))


def _http_search(query: str, cwd: Path) -> str:
    """Search the KB over MCP/HTTP, bounded and fail-open. Returns "" on any
    failure or when no HTTP server is configured (stdio dev has no injection;
    the in-process nudge system covers that path)."""
    try:
        url, headers = _mcp_http_endpoint(cwd)
        if not url:
            return ""
        return mcp_http_call_tool(
            url, "search",
            {"query": query, "scope": "all", "limit": SEARCH_LIMIT, "detail": "summary"},
            headers=headers, timeout=SEARCH_TIMEOUT_S,
        )
    except Exception:
        return ""


def _already_injected(event: dict, query: str, cwd: Path) -> bool:
    """True if this topic's material was injected since the last compaction
    (#172). Read-only. Fail-open: any error allows the injection."""
    try:
        entry = _read_state(_state_path(cwd)).get(_agent_key(event)) or {}
        seen = (entry.get("injected_topics") or {}).get(coverage._key(query))
        return seen is not None and time.time() - seen <= coverage.COVERAGE_TTL_SECONDS
    except Exception:
        return False


def _mark_injected(event: dict, query: str, cwd: Path) -> None:
    """Record that material for this topic reached the model: the injected
    mark and the coverage, in one keyed write. Fail-open."""
    try:
        now = time.time()
        sp = _state_path(cwd)
        state = _read_state(sp)
        key = _agent_key(event)
        # last_reset_at keeps an entry created before the agent's first tool
        # call from being pruned.
        entry = state.setdefault(key, {"last_reset_at": now})
        injected = entry.setdefault("injected_topics", {})
        for k in [k for k, ts in injected.items()
                  if now - ts > coverage.COVERAGE_TTL_SECONDS]:
            del injected[k]
        injected[coverage._key(query)] = now
        coverage.record_topic(entry, query, now=now)
        coverage.prune_topics(entry, now=now)
        _write_state(sp, state, key)
    except Exception:
        pass


def main(
    argv: Optional[list[str]] = None,
    *,
    search: Optional[Callable[[str, Path], str]] = None,
) -> int:
    raw = sys.stdin.read()
    try:
        event = json.loads(raw) if raw else {}
    except json.JSONDecodeError:
        return 0

    prompt = event.get("prompt", "") or ""
    cwd_raw = event.get("cwd") or os.getcwd()
    cwd = Path(cwd_raw)

    is_historical, query = classify(prompt)
    if not is_historical or not query:
        return 0  # fast path: nothing to inject

    # #172: a topic's material reaches the model once per compaction window.
    if _already_injected(event, query, cwd):
        return 0

    retriever = search or _http_search
    try:
        result = coverage.hits(retriever(query, cwd))
    except Exception:
        result = ""
    if not result:
        return 0  # a miss or a failure: nothing shown, nothing marked

    context = _bounded_context(result, query)
    _mark_injected(event, query, cwd)
    try:
        print(json.dumps({
            "hookSpecificOutput": {
                "hookEventName": "UserPromptSubmit",
                "additionalContext": context,
            }
        }))
    except Exception:
        return 0
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
