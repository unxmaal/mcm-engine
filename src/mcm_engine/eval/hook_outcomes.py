"""Label what the agent did after each hook message in a Claude Code transcript (#293)."""
from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path
from typing import Iterable, Optional

from ..hooks.mcp_enforcement import _CLAUDE_MCP_TOOL_RE, _is_compliance_mcp_tool

TAG = "[mcm-engine] "
KINDS = (
    ("gate", ("STOP.", "No look-first MCP read yet:", "reminder: still no look-first", "consequential op on", "consultation gap:")),
    ("ask", ("CONSULTATION GAP recorded",)),
    ("lessons", ("Lessons matching this action",)),
    ("fixation", ("FIXATION CHECK",)),
    ("prompt_recall", ("This request references prior work",)),
    ("failure_recall", ("This failure may match known errors",)),
    ("session_start", ("Load your working context now", "This project's last handoff", "This session was just compacted")),
    ("voice", ("House voice:",)),
    ("resume_context", ("Resume context for",)),
    ("deny", ("DENIED (",)),
    ("brief", ("From the parent session:",)),
    ("picture", ("Where this session stood before the compaction",)),
    ("fix_draft", ("A fix was not stored.",)),
    ("handover", ("A subagent ", "Subagents made ")),
)
FIX_KINDS = ("fix_draft", "handover")
STORE_TOOLS = ("add_rule", "add_knowledge", "add_negative", "promote_to_rule", "record_decision")
WHERE = {"PreToolUse": "pretool", "Stop": "stop", "SubagentStop": "subagent_stop"}
UNJUDGED = ("no_followup", "unmeasurable", "unknown")
GATE_SUBS = (("count", ("STOP.", "No look-first MCP read yet:", "reminder: still no look-first")), ("risk", ("consequential op on",)),
             ("gap", ("consultation gap:",)))
EDIT_TOOLS = ("Edit", "Write", "MultiEdit", "NotebookEdit")
_ID_RE = re.compile(r"\b(RULE|NEGATIVE|ERROR|KNOWLEDGE)(?:/[A-Z_]+)? #(\d+)")
_DENY_RE = re.compile(r"\[mcm-engine\] DENIED \(([^,)]+)([^)]*)\)")
_BARE_ID_RE = re.compile(r"#(\d+)")
_HOOK_CMD_RE = re.compile(r"mcm-engine|mcm-hook")
NOTICE = "observation"
NOTICE_SECONDS = 30 * 60.0
_NOTICE_RE = re.compile(r"^\[MCM observation ([0-9A-Z]{4})\] (.+)$", re.M)
_REF_RE = re.compile(r"\b(rule|knowledge|negative|error|session|snapshot)#(\d+)")
_BRIEF_CMD_RE = re.compile(r"Still failing: `([^`]+)`")
_WAKE_TYPES = ("async_hook_response", "hook_blocking_error", "hook_system_message", "hook_stopped_continuation")


def split_messages(text: str) -> list[str]:
    """The mcm-engine messages inside one piece of hook output."""
    return [TAG + part.strip() for part in str(text).split(TAG)[1:]]


def kind_of(message: str, event: str = "") -> str:
    body = message[len(TAG):] if message.startswith(TAG) else message
    for kind, heads in KINDS:
        if body.startswith(heads):
            return kind
    return "unknown"


def _ids(message: str) -> list[str]:
    return list(dict.fromkeys(f"{t.lower()}:{n}" for t, n in _ID_RE.findall(message)))


def _suffix(name: str) -> str:
    m = _CLAUDE_MCP_TOOL_RE.match(name or "")
    if m:
        return m.group(2)
    return (name or "").rsplit("__", 1)[-1]


def _fetched_id(call: dict) -> Optional[str]:
    if _suffix(call["name"]) != "get_entry":
        return None
    inp = call["input"]
    kind = next((inp[k] for k in ("entity_type", "entry_type", "type", "kind") if inp.get(k)), "")
    num = next((inp[k] for k in ("entry_id", "entity_id", "id") if inp.get(k) is not None), None)
    return f"{str(kind).lower()}:{num}"


def _blocks(record: dict) -> list:
    msg = record.get("message")
    content = msg.get("content") if isinstance(msg, dict) else None
    return [b for b in content if isinstance(b, dict)] if isinstance(content, list) else []


def _text(content) -> str:
    return content if isinstance(content, str) else json.dumps(content)


def _strings(value) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        value = list(value.values())
    return [s for v in value for s in _strings(v)] if isinstance(value, list) else []


def _stamp(record: dict) -> Optional[float]:
    try:
        return datetime.fromisoformat(str(record.get("timestamp")).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _is_main(record: dict) -> bool:
    return not record.get("isSidechain") and not record.get("agentId")


def _wake_texts(record: dict) -> list[str]:
    """Text a rewake hook put in front of the model: a system reminder, or the hook's own record."""
    att = record.get("attachment")
    if isinstance(att, dict):
        return _strings({k: v for k, v in att.items() if k != "type"}) if att.get("type") in _WAKE_TYPES else []
    if record.get("type") != "user" or not _is_main(record):
        return []
    msg = record.get("message")
    content = msg.get("content") if isinstance(msg, dict) else None
    texts = [content] if isinstance(content, str) else [
        b.get("text") for b in _blocks(record) if b.get("type") == "text" and isinstance(b.get("text"), str)]
    return [t for t in texts if "<system-reminder>" in t]


def _opened(records: list[dict], pos: int, refs: list[str], calls: list[dict], result: dict, window: int) -> str:
    """opened, not_opened, or unknown when the transcript or a compaction cuts the window short."""
    start = _stamp(records[pos])
    cut = next((i for i in range(pos + 1, len(records)) if isinstance(records[i], dict) and (
        records[i].get("isCompactSummary") or records[i].get("subtype") == "compact_boundary")), len(records))

    def late(i: int) -> bool:
        at = _stamp(records[i]) if isinstance(records[i], dict) else None
        return start is not None and at is not None and at - start > NOTICE_SECONDS

    seen = 0
    for c in calls:
        if c["pos"] <= pos or not c["main"]:
            continue
        if c["pos"] > cut:
            return "unknown"
        if late(c["pos"]):
            return "not_opened"
        if _fetched_id(c) in refs and not result.get(c["id"]):
            return "opened"
        seen += 1
        if seen >= window:
            return "not_opened"
    if cut < len(records):
        return "unknown"
    return "not_opened" if any(late(i) for i in range(pos + 1, len(records))) else "unknown"


class Rows(list):
    repeated = 0
    window = 0
    base: dict = {}


def _store_base(calls: list[dict], window: int) -> dict:
    """Per thread kind, [calls followed by a store within the window, calls with any call after them]."""
    by_agent: dict = {}
    for c in calls:
        by_agent.setdefault(c["agent"], []).append(_suffix(c["name"]) in STORE_TOOLS)
    out = {"main": [0, 0], "subagent": [0, 0]}
    for agent, seq in by_agent.items():
        cell = out["subagent" if agent else "main"]
        for i in range(len(seq) - 1):
            cell[0] += any(seq[i + 1:i + 1 + window])
            cell[1] += 1
    return out


def _label(records: list[dict], window: int, session: str) -> Rows:
    calls, call_at, result, result_at = [], {}, {}, {}
    pending, repeated = [], 0
    for pos, rec in enumerate(records):
        if not isinstance(rec, dict):
            continue
        for b in _blocks(rec):
            if b.get("type") == "tool_use" and b.get("id"):
                if b["id"] in call_at:
                    repeated += 1
                    continue
                call = {"id": b["id"], "name": str(b.get("name") or ""), "pos": pos, "main": _is_main(rec),
                        "agent": rec.get("agentId"),
                        "input": b.get("input") if isinstance(b.get("input"), dict) else {}}
                call_at[b["id"]] = call
                calls.append(call)
            elif b.get("type") == "tool_result" and b.get("tool_use_id"):
                tid, text = b["tool_use_id"], _text(b.get("content"))
                if tid not in result:
                    result[tid], result_at[tid] = bool(b.get("is_error")), pos
                m = _DENY_RE.search(text) if b.get("is_error") else None
                if m:
                    pending.append((pos, "PreToolUse", tid, "deny", text[text.index(TAG):], m))
        att = rec.get("attachment") if isinstance(rec.get("attachment"), dict) else None
        for text in _wake_texts(rec):
            for m in _NOTICE_RE.finditer(text):
                pending.append((pos, str((att or {}).get("hookEvent") or "UserPromptSubmit"),
                                str((att or {}).get("toolUseID") or ""), NOTICE, m.group(0), ("wake", m.group(1))))
        if not att:
            continue
        event, tid, typ = str(att.get("hookEvent") or ""), str(att.get("toolUseID") or ""), att.get("type")
        if typ == "hook_additional_context":
            content = att.get("content")
            for text in content if isinstance(content, list) else [content]:
                for message in split_messages(text):
                    pending.append((pos, event, tid, kind_of(message, event), message, None))
                for m in _NOTICE_RE.finditer(str(text)):
                    pending.append((pos, event, tid, NOTICE, m.group(0), ("context", m.group(1))))
        elif typ == "hook_blocking_error":
            for text in _strings(att.get("blockingError")):
                for message in split_messages(text):
                    if kind_of(message, event) in FIX_KINDS:
                        pending.append((pos, event, tid, kind_of(message, event), message, None))
        elif typ == "hook_success" and "permissionDecision" in str(att.get("stdout")):
            try:
                hso = json.loads(att["stdout"]).get("hookSpecificOutput") or {}
            except (ValueError, AttributeError):
                continue
            reason = str(hso.get("permissionDecisionReason") or "")
            m = _DENY_RE.search(reason)
            if hso.get("permissionDecision") == "ask" and TAG in reason:
                pending.append((pos, event, tid, "ask", reason, None))
            elif hso.get("permissionDecision") == "deny" and m:
                pending.append((pos, event, tid, "deny", reason, m))
        elif typ in ("hook_cancelled", "hook_non_blocking_error") and _HOOK_CMD_RE.search(str(att.get("command"))):
            if typ == "hook_non_blocking_error" or att.get("timedOut"):
                pending.append((pos, event, tid, "timeout" if typ == "hook_cancelled" else "crash", "", None))

    denied, once, said = set(), [], set()
    for item in pending:
        if item[3] == NOTICE:
            if item[5][1] in said:
                continue
            said.add(item[5][1])
        elif item[3] == "deny":
            if item[2] in denied:
                continue
            denied.add(item[2])
        once.append(item)
    rows = Rows()
    rows.repeated, rows.window, rows.base = repeated, window, _store_base(calls, window)
    for pos, event, tid, kind, message, deny in once:
        after = max(pos, result_at.get(tid, pos))
        nxt = [c for c in calls if c["pos"] > after]
        first = nxt[0] if nxt else None
        ids = _ids(message)
        uuid = records[pos].get("uuid")
        key = (tid, kind, tuple(ids)) if tid in call_at else (uuid, len(rows)) if uuid else None
        if kind == NOTICE:
            refs = list(dict.fromkeys(f"{k}:{n}" for k, n in _REF_RE.findall(message)))
            outcome = _opened(records, pos, refs, calls, result, window)
            rows.append({"_key": (NOTICE, deny[1], tuple(refs)), "session": session, "event": event, "tool_use_id": tid,
                         "kind": kind, "ids": refs, "fetched": outcome == "opened", "notice": deny[1],
                         "channel": deny[0], "outcome": outcome})
            continue
        got = [_fetched_id(c) for c in nxt[:window] if not result.get(c["id"])]
        row = {"_key": key, "session": session, "event": event, "tool_use_id": tid, "kind": kind, "ids": ids,
               "fetched": any(i in got for i in ids), "fetched_ids": [i for i in ids if i in got],
               "at": _stamp(records[pos])}
        if kind in FIX_KINDS:
            mine = [_suffix(c["name"]) for c in nxt if c["agent"] == records[pos].get("agentId")][:window]
            row["where"] = WHERE.get(event, event or "unknown")
            row["subagent"] = bool(records[pos].get("agentId"))
            row["outcome"] = ("stored" if any(n in STORE_TOOLS for n in mine) else
                              "reported" if "report_error" in mine else "not_stored" if mine else "no_followup")
            rows.append(row)
            continue
        if kind == "brief":
            mine = [c for c in nxt if c["agent"] == records[pos].get("agentId")][:window]
            row["fetched"] = any(_fetched_id(c) in ids and not result.get(c["id"]) for c in mine)
            row["outcome"] = "used" if row["fetched"] or _reran(mine, message) else "not_used" if mine else "unknown"
            rows.append(row)
            continue
        if kind == "gate":
            row["sub"] = next(sub for sub, heads in GATE_SUBS if message[len(TAG):].startswith(heads))
        if kind == "deny":
            row["rule"] = deny.group(1).strip()
            row["ids"] = [f"negative:{n}" for n in _BARE_ID_RE.findall(deny.group(2))]
        row["outcome"] = _outcome(kind, row, call_at.get(tid), result.get(tid), first, nxt[:window], result, denied,
                                  "No results for" in message)
        rows.append(row)
    return rows


def _reran(calls: list[dict], message: str) -> bool:
    """One of the calls runs a command the brief listed as still failing."""
    listed = _BRIEF_CMD_RE.findall(message)
    return any(c["name"] == "Bash" and cmd in str(c["input"].get("command") or "") for c in calls for cmd in listed)


def label_records(records: list[dict], *, window: int = 5, session: str = "") -> list[dict]:
    """One row per hook message, deny, ask, timeout and crash, in transcript order."""
    rows = _label(records, window, session)
    for row in rows:
        del row["_key"]
    return rows


def _outcome(kind, row, hooked, hooked_failed, first, near, result, denied, empty) -> str:
    if kind in ("timeout", "crash"):
        return "lost"
    if kind in ("voice", "resume_context", "picture"):
        return "unmeasurable"
    if kind == "unknown":
        return "unknown"
    if kind == "ask":
        return "no_followup" if hooked_failed is None else "rejected" if hooked_failed else "approved"
    if kind == "lessons":
        if hooked_failed:
            return "call_failed"
        if row["fetched"]:
            return "fetched"
        return "no_followup" if hooked_failed is None else "ran_ok"
    if kind in ("prompt_recall", "failure_recall"):
        if empty and not row["ids"]:
            return "empty"
        if row["fetched"]:
            return "fetched"
        if first is None:
            return "no_followup"
        if kind == "failure_recall" and hooked and first["name"] == hooked["name"] and result.get(first["id"]):
            return "failed_again"
        return "not_fetched"
    if kind == "session_start":
        if any(_suffix(c["name"]) in ("session_start", "get_resume_context") for c in near):
            return "complied"
        return "ignored" if first else "no_followup"
    if first is None:
        return "no_followup"
    if kind == "gate":
        return "complied" if _is_compliance_mcp_tool(first["name"]) else "ignored"
    if kind == "deny":
        return "denied_again" if first["id"] in denied else "changed"
    if kind == "fixation":
        path = (hooked or {}).get("input", {}).get("file_path")
        same = first["name"] in EDIT_TOOLS and path and first["input"].get("file_path") == path
        return "unchanged" if same else "changed"
    return "unknown"


def load_records(path: Path) -> list[dict]:
    out = []
    for line in Path(path).read_bytes().decode("utf-8", "replace").split("\n"):
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if isinstance(rec, dict):
            out.append(rec)
    return out


def label_paths(paths: Iterable[Path], *, window: int = 5) -> list[dict]:
    """Rows for every transcript file named, or found in a named directory, oldest name first. A directory
    also gives the subagent briefs in its sessions' subagent files, and nothing else from those (#302)."""
    files, briefs = [], set()
    for p in map(Path, paths):
        files.extend(sorted(p.glob("*.jsonl")) if p.is_dir() else [p])
        if p.is_dir():
            inner = sorted(p.glob("*/subagents/*.jsonl"))
            files.extend(inner)
            briefs.update(inner)
    seen, rows = set(), Rows()
    rows.window, rows.base = window, {"main": [0, 0], "subagent": [0, 0]}
    for f in files:
        labelled = _label(load_records(f), window, f.stem)
        for group, (hit, n) in labelled.base.items():
            rows.base[group] = [rows.base[group][0] + hit, rows.base[group][1] + n]
        if f not in briefs:
            rows.repeated += labelled.repeated
        for row in labelled:
            key = row.pop("_key")
            if f in briefs and row["kind"] not in ("brief", *FIX_KINDS):
                continue
            if key is not None and key in seen:
                continue
            seen.add(key)
            rows.append(row)
    return rows


def summarize(rows: list[dict]) -> dict:
    by_kind: dict[str, dict[str, int]] = {}
    lost, subs, asks = {}, {}, {}
    for r in rows:
        if r["kind"] in FIX_KINDS:
            place = asks.setdefault(f"{r['kind']} {r['where']}" + (" (subagent)" if r.get("subagent") else ""), {})
            place[r["outcome"]] = place.get(r["outcome"], 0) + 1
        if r.get("sub"):
            subs[r["sub"]] = subs.get(r["sub"], 0) + 1
        if r["outcome"] == "lost":
            lost[r["kind"]] = lost.get(r["kind"], 0) + 1
            continue
        k = by_kind.setdefault(r["kind"], {})
        k[r["outcome"]] = k.get(r["outcome"], 0) + 1
    messages = sum(sum(v.values()) for v in by_kind.values())
    labelled = sum(n for v in by_kind.values() for o, n in v.items() if o not in UNJUDGED)
    return {"sessions": len({r["session"] for r in rows}), "messages": messages, "labelled": labelled,
            "coverage": round(labelled / messages, 4) if messages else None, "by_kind": by_kind, "lost": lost,
            "gate_subs": subs, "fix_asks": asks,
            "store_base": {"window": getattr(rows, "window", 0), **getattr(rows, "base", {})}, "repeated_calls": getattr(rows, "repeated", 0)}


def format_report(rep: dict) -> str:
    lines = [f"{rep['sessions']} sessions, {rep['messages']} hook messages"]
    for kind, outcomes in sorted(rep["by_kind"].items(), key=lambda kv: -sum(kv[1].values())):
        total = sum(outcomes.values())
        parts = ", ".join(f"{o} {n} ({n / total:.0%})" for o, n in sorted(outcomes.items(), key=lambda kv: -kv[1]))
        lines.append(f"  {kind:<15}{total:>6}  {parts}")
    if rep.get("repeated_calls"):
        lines.append(f"{rep['repeated_calls']} repeated tool_use records dropped")
    gates = sum(rep.get("gate_subs", {}).values())
    if gates:
        count = rep["gate_subs"].get("count", 0)
        lines.append(f"count nags {count} of {gates} gate messages ({count / gates:.0%})")
    if rep.get("fix_asks"):
        lines.append("fix asks, by where the agent was asked:")
        for place, outcomes in rep["fix_asks"].items():
            total = sum(outcomes.values())
            parts = ", ".join(f"{o} {n}" for o, n in sorted(outcomes.items(), key=lambda kv: -kv[1]))
            lines.append(f"  {place:<36}{total:>5}  {parts}")
        base = rep.get("store_base") or {}
        cells = [f"{g} {base[g][0]} of {base[g][1]} ({base[g][0] / base[g][1]:.0%})"
                 for g in ("main", "subagent") if base.get(g, [0, 0])[1]]
        if cells:
            lines.append(f"a store within {base['window']} calls of any call: " + ", ".join(cells))
    if rep["coverage"] is not None:
        lines.append(f"labelled: {rep['labelled']} of {rep['messages']} ({rep['coverage']:.1%})")
    for kind, n in rep["lost"].items():
        lines.append(f"hook {kind}: {n} (nothing reached the agent)")
    return "\n".join(lines)
