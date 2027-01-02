"""The one search term a hook sends (#204, #205): a word from the error or the
request, never echoed output, echoed input, a tool name or an opaque id."""
from __future__ import annotations

import json
import re
from pathlib import Path
from ..jsonl import lines as jsonl_lines

_SERVER_TOOLS = """
add_knowledge add_negative add_rule cognition_candidates consolidation_report export_rules
find_conflicting_entries find_conflicting_rules find_duplicate_entries
find_duplicate_rules get_entry get_related get_resume_context import_rules
kb_recall link_knowledge list_quarantine list_rules list_triggers mark_quarantine_filed
pin_item promote_to_rule read_rule recall_entry recall_events record_decision
record_session_metrics reinforce_knowledge reinforce_rule report_error
report_outcome response_sizes_report restore_entry restore_rule sanitize_corpus sanitize_knowledge
ruminate_answers ruminate_links ruminate_marks ruminate_questions ruminate_recall
ruminate_report ruminate_survey ruminate_undo
save_snapshot scroll_entries search session_handoff session_metrics_report
session_start session_summary set_rule_metadata sift_candidates
supersede_knowledge supersede_rule sync_rules trace_chain unlink_knowledge
unpin_item unsupersede_knowledge unsupersede_rule
"""
_HARNESS_TOOLS = """
bash read edit write multiedit notebookedit glob grep agent task toolsearch
webfetch websearch croncreate crondelete cronlist pushnotification sendmessage
schedulewakeup askuserquestion skill enterplanmode exitplanmode taskstop
monitor todowrite taskcreate taskupdate tasklist taskget
"""
TOOL_NAMES = frozenset((_SERVER_TOOLS + _HARNESS_TOOLS).split())

_WORD = re.compile(r"[A-Za-z][A-Za-z0-9_]*")
_CAMEL = re.compile(r"[a-z][A-Z]")
_QUOTED = re.compile(r"['\"`]([A-Za-z][\w.\-]{2,})['\"`]")
_URL = re.compile(r"\b[a-z][a-z0-9+.\-]*://\S+", re.I)
_ABS_PATH = re.compile(r"(?<![\w.])~?/[^\s:'\"`>,]+")
_TAG = re.compile(r"</?[A-Za-z][^<>\n]{0,200}>")
_HEX_ID = re.compile(r"[0-9a-f]{8,}")
_MIXED_ID = re.compile(r"[0-9A-Za-z]{16,}")

_STOP = frozenset("""
error errors failed failure exception traceback the and for with that this from
not was were are you your our its they them then than when what why how did
does doing done can could should would will shall may might must cannot none
null true false line file call last most recent during object value about into
onto over under again still same like time before after earlier previously
remember recall continue resume revert undo please let lets want need make made
get got set use used using work working thing things stuff some any all one two
now here there which where while been being have has had
found matches match such directory command eval
""".split())


def opaque(token: str) -> bool:
    """A generated id: a tool-use id, a session id, a hash."""
    for part in token.split("_"):
        if _HEX_ID.fullmatch(part.lower()) and any(c.isdigit() for c in part):
            return True
        if (_MIXED_ID.fullmatch(part) and any(c.isdigit() for c in part)
                and any(c.isalpha() for c in part)):
            return True
    return False


def _usable(word: str) -> bool:
    return word.lower() not in TOOL_NAMES and not opaque(word)


def _strip(text: str) -> str:
    return _ABS_PATH.sub(" ", _URL.sub(" ", text))


def _identifier(word: str) -> bool:
    return "_" in word or any(c.isdigit() for c in word)


def _longest(words) -> str:
    return max(words, key=len).lower() if words else ""


def _plain(words) -> str:
    return _longest([w for w in words if len(w) >= 4 and w.lower() not in _STOP])


# ---- failures (#204) --------------------------------------------------------------

_EXIT = re.compile(r"\AExit code \d+[ \t]*\n?")
_TOOL_PREFIX = re.compile(r"\AError executing tool [\w\-]+:\s*")
_SCHEMA_TAIL = re.compile(r"\n\s*This tool's input schema was not in your prompt.*\Z", re.S)
_VALIDATION = re.compile(r"\bvalidation errors? for \w+|\[type=\w+, input_value=")
_HARNESS = ("The user doesn't want to proceed", "The server-side auto mode classifier",
            "Permission to use", "Permission for this", "<tool_use_error>")
_REL_PATH = re.compile(r"(?<![\w/])[\w.\-]+(?:/[\w.\-*]+)+")
_GATE = re.compile(r"\b(?:ESCALATED BLOCK:|MANDATORY STOP:|BLOCKED: \d+ tool calls)")
_EXC_LINE = re.compile(
    r"^\s*(?:E\s+)?[A-Za-z_][\w.]*(?:Error|Exception|Warning|Failure|Interrupt|Exit)\b(?::|\s*$)")
_ERROR_WORD = re.compile(r"\b(?:error|fatal|panic)\b\s*[:!\]]|\bERR!", re.I)
_ERROR_PHRASE = re.compile(
    r"^[\w()./\-]+(?::\d+)*(?:\[\d+\])?:\s.*\b(?:command not found|no such file or directory|permission denied|"
    r"no matches found|not a git repository|connection refused|timed out|"
    r"is not recognized|not found|cannot \w+|could not \w+|unable to \w+|"
    r"failed to \w+)\b", re.I)
_OTHER_ERROR = re.compile(r"^(?:FAILED\b|make: \*\*\*)")
# `path:12: text` is a search hit unless a compiler says error on it.
_HIT = re.compile(r"^[\w./\-]+:\d+:")
_HIT_ERROR = re.compile(r"^[\w./\-]+:\d+:(?:\d+:)?\s*(?:fatal )?error\b", re.I)


def _error_lines(text: str) -> list[str]:
    out = []
    for line in text.splitlines():
        if _HIT.match(line) and not _HIT_ERROR.match(line):
            continue
        if (_EXC_LINE.match(line) or _ERROR_WORD.search(line)
                or _ERROR_PHRASE.search(line) or _OTHER_ERROR.match(line)):
            out.append(line)
    return out


def _term(text: str) -> str:
    text = _strip(text)
    quoted = [q for q in _QUOTED.findall(text) if _usable(q)]
    if quoted:
        return _longest(quoted)
    words = [w for w in _WORD.findall(text) if _usable(w)]
    return (_longest([w for w in words if _CAMEL.search(w)])
            or _longest([w for w in words if _identifier(w)])
            or _plain(words))


def failure_term(error_text: str, tool_name: str = "") -> tuple[str, str]:
    """(term, "") to search, or ("", why) to skip."""
    if error_text.lstrip().startswith(_HARNESS):
        return "", "harness"
    if _GATE.search(error_text):
        return "", "gate"
    if _VALIDATION.search(error_text):
        return "", "validation"
    shell = tool_name == "Bash" or bool(_EXIT.match(error_text))
    text = _SCHEMA_TAIL.sub("", _TOOL_PREFIX.sub("", _EXIT.sub("", error_text)))
    if shell:
        lines = _error_lines(text)
        if not lines:
            return "", "no_error"
        exc = [ln for ln in lines if _EXC_LINE.match(ln)]
        text = exc[-1] if "Traceback (most recent call last)" in text and exc else lines[0]
    term = _term(_REL_PATH.sub(" ", _strip(text)))
    return (term, "") if term else ("", "no_term")


# ---- prompts (#205) ---------------------------------------------------------------

_MACHINE = ("<task-notification", "<agent-message", "Another Claude session sent a message",
            "<system-reminder", "[Cross-session", "<bash-", "<local-command")
_FILE = re.compile(
    r"(?<![\w/])(?:[\w\-]+/)*([A-Za-z_][\w\-]*)\."
    r"(?:py|sh|md|ts|tsx|js|jsx|ya?ml|toml|json|rs|go|sql|tf|c|h|cpp|java|rb)\b")
_ISSUE = re.compile(r"(?<![\w&])#(\d{2,})\b")


def prompt_term(prompt: str) -> tuple[str, str]:
    """(term, "") to search, or ("", why) to skip."""
    if prompt.lstrip().startswith(_MACHINE):
        return "", "machine"
    text = _TAG.sub(" ", _URL.sub(" ", prompt))
    files = [s for s in _FILE.findall(_ABS_PATH.sub(" ", text))
             if len(s) >= 3 and _usable(s) and s.lower() not in _STOP]
    if files:
        return _longest(files), ""
    text = _ABS_PATH.sub(" ", text)
    issues = _ISSUE.findall(text)
    if issues:
        return issues[0], ""
    words = [w for w in _WORD.findall(text) if _usable(w)]
    term = (_longest([w for w in words if _identifier(w) or _CAMEL.search(w)])
            or _plain(words))
    return (term, "") if term else ("", "no_term")


# ---- the event log ----------------------------------------------------------------

ACTIONS = ("failure_lookup", "prompt_lookup")
_SEARCHED = ("injected", "none")


def summarize_events(path: Path, since_ts: float = 0.0) -> dict:
    """What each hook chose, from the hook event log."""
    rep = {a: {"n": 0, "searched": 0, "by_status": {}, "terms": {}} for a in ACTIONS}
    try:
        lines = jsonl_lines(Path(path).read_text(encoding="utf-8", errors="replace"))
    except OSError:
        lines = []
    for line in lines:
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if not isinstance(e, dict) or e.get("action") not in rep or e.get("ts", 0) < since_ts:
            continue
        r, status, query = rep[e["action"]], str(e.get("status") or "?"), e.get("query") or ""
        r["n"] += 1
        r["by_status"][status] = r["by_status"].get(status, 0) + 1
        if status in _SEARCHED:
            r["searched"] += 1
            r["terms"][query] = r["terms"].get(query, 0) + 1
    for r in rep.values():
        r["by_status"] = dict(sorted(r["by_status"].items()))
        r["terms"] = [[t, n] for t, n in sorted(r["terms"].items(), key=lambda kv: (-kv[1], kv[0]))]
    return rep


def format_summary(rep: dict, top: int = 15) -> str:
    out = []
    for action in ACTIONS:
        r = rep[action]
        out.append(f"{action}: {r['n']} ({r['searched']} searched)")
        for status, n in r["by_status"].items():
            share = 100.0 * n / r["n"] if r["n"] else 0.0
            out.append(f"  {status:<11} n={n:>5}  {share:5.1f}%")
        if r["terms"]:
            out.append("  terms: " + ", ".join(f"{t} x{n}" for t, n in r["terms"][:top]))
    return "\n".join(out)
