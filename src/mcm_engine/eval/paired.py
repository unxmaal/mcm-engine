"""Live paired eval of the retrieval hooks (#168): one task, four hook arms,
each run a headless client on its own copy of the store."""
from __future__ import annotations

import json
import os
import random
import re
import shlex
import shutil
import socket
import subprocess
import sys
import time
import urllib.request
import uuid
from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterator, Optional

from ..hooks.mcp_enforcement import COMPLIANCE_TOOL_NAMES
from ..jsonl import lines as jsonl_lines

ARMS = ("A", "B", "C", "D", "P")
GO_ARMS = ("P",)
CONTROL = "A"
ALLOW = ["Bash", "Read", "Edit", "Write", "Glob", "Grep", "mcp__mcm-engine"]
KB_READS = COMPLIANCE_TOOL_NAMES
VERDICTS = ("success", "used_memory", "repeated_failure", "violated_constraint")
INSTRUCTION_FILES = ("CLAUDE.local.md", ".claude/CLAUDE.md", "AGENTS.md", "CLAUDE.md")
_HOOKS = {
    "B": {"PreToolUse": ("hook", {"MCM_COVERAGE_GATE": "0", "MCM_LESSONS": "0", "MCM_COUNT_NAG": "1"})},
    "C": {"PreToolUse": ("hook", {}), "UserPromptSubmit": ("user-prompt-submit", {})},
    "D": {"PreToolUse": ("hook", {}), "UserPromptSubmit": ("user-prompt-submit", {}),
          "PostToolUseFailure": ("post-tool-use-failure", {})},
    "P": {"PreToolUse": ("prepared hook", {}), "UserPromptSubmit": ("prepare", {}), "PostToolUse": ("prepare", {}),
          "Stop": ("prepared stop", {}), "SubagentStart": ("prepared subagent-start", {}),
          "SessionStart": ("prepared session-start", {})},
}
_MATCHER = "Edit|Write|NotebookEdit|Bash|mcp__.+?__(search|report_error|sync_rules|session_start|get_resume_context|read_rule)"


def arm_settings(arm: str, engine_bin: str, kb_url: str, hook_bin: str = "") -> dict:
    if arm not in ARMS:
        raise ValueError(f"unknown arm {arm!r}; choose from {', '.join(ARMS)}")
    if arm in GO_ARMS and not hook_bin:
        raise ValueError(f"arm {arm} runs the Go hook: give --hook-bin")
    binary = hook_bin if arm in GO_ARMS else engine_bin
    hooks = {}
    for event, (sub, env) in _HOOKS.get(arm, {}).items():
        pairs = {"MCM_MCP_URL": kb_url, **env}
        prefix = " ".join(f"{k}={shlex.quote(v)}" for k, v in pairs.items())
        entry = {"hooks": [{"type": "command", "timeout": 2,
                            "command": f"{prefix} {shlex.quote(binary)} {sub}"}]}
        if sub == "prepare":
            entry["hooks"][0].update({"async": True, "timeout": 15})
        if event == "PreToolUse":
            entry["matcher"] = _MATCHER
        hooks[event] = [entry]
    return {"hooks": hooks}


@dataclass(frozen=True)
class Task:
    id: str
    prompt: str
    check: Path
    files: Optional[Path] = None
    memory: str = ""
    args: tuple = ()
    seed: tuple = ()
    allow: tuple = ()


def load_battery(path) -> list[Task]:
    path = Path(path)
    root = path.parent
    return [Task(id=t["id"], prompt=t["prompt"], check=root / t["check"],
                 files=root / t["files"] if t.get("files") else None,
                 memory=t.get("memory", ""), args=tuple(t.get("args", ())),
                 seed=tuple(t.get("seed", ())), allow=tuple(t.get("allow", ())))
            for t in json.loads(path.read_text(encoding="utf-8"))]


def read_stream(text: str) -> dict:
    out = {"turns": 0, "cost_usd": 0.0, "duration_ms": 0, "input": 0, "cache_write": 0,
           "cache_read": 0, "output": 0, "kb_reads": 0, "tool_calls": 0, "denials": 0,
           "denied": [], "matched_calls": 0, "model_ran": "", "store": "", "hooks_ran": {},
           "hook_injects": 0, "error": "no result event"}
    for line in jsonl_lines(text):
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if not isinstance(ev, dict):
            continue
        if ev.get("type") == "assistant":
            for block in (ev.get("message") or {}).get("content") or []:
                if isinstance(block, dict) and block.get("type") == "tool_use":
                    name = str(block.get("name", ""))
                    out["tool_calls"] += 1
                    out["matched_calls"] += bool(re.fullmatch(_MATCHER, name))
                    if name.startswith("mcp__") and name.rsplit("__", 1)[-1] in KB_READS:
                        out["kb_reads"] += 1
        elif ev.get("type") == "system" and ev.get("subtype") == "init":
            out["model_ran"] = str(ev.get("model", ""))
            out["store"] = next((str(m.get("status", "")) for m in ev.get("mcp_servers") or []
                                 if m.get("name") == "mcm-engine"), "absent")
        elif ev.get("type") == "system" and ev.get("subtype") == "hook_started":
            name = str(ev.get("hook_event", ""))
            out["hooks_ran"][name] = out["hooks_ran"].get(name, 0) + 1
        elif ev.get("type") == "system" and ev.get("subtype") == "hook_response":
            out["hook_injects"] += bool(str(ev.get("stdout", "")).strip())
        elif ev.get("type") == "result":
            u = ev.get("usage") or {}
            out.update(turns=ev.get("num_turns", 0), cost_usd=ev.get("total_cost_usd", 0.0),
                       duration_ms=ev.get("duration_ms", 0), input=u.get("input_tokens", 0),
                       cache_write=u.get("cache_creation_input_tokens", 0),
                       cache_read=u.get("cache_read_input_tokens", 0),
                       output=u.get("output_tokens", 0),
                       denials=len(ev.get("permission_denials") or []),
                       denied=sorted({str(d.get("tool_name", ""))
                                      for d in ev.get("permission_denials") or []}),
                       error=str(ev.get("result", ev.get("subtype", "error")))[:300]
                       if ev.get("is_error") else "")
    return out


def grade(task: Task, workdir: Path) -> dict:
    r = subprocess.run([sys.executable, "-I", str(task.check), *task.args, str(workdir)],
                       capture_output=True, text=True, encoding="utf-8", timeout=120)
    try:
        verdict = json.loads(jsonl_lines(r.stdout)[-1])
        if r.returncode or not isinstance(verdict, dict) or "success" not in verdict:
            raise ValueError
    except (ValueError, IndexError):
        return {"error": f"check failed to run: {(r.stderr or r.stdout).strip()[-300:]}"}
    return {k: bool(v) for k, v in verdict.items() if k in VERDICTS}


def instruction_files(work, stop=None) -> list[str]:
    """Instruction files the client loads for a session in ``work``, nearest first."""
    d, out = Path(work).resolve(), []
    stop = Path(stop).resolve() if stop else None
    while True:
        out += [str(d / n) for n in INSTRUCTION_FILES if (d / n).is_file()]
        if d == stop or d.parent == d:
            return out
        d = d.parent


def _call_tool(url: str, tool: str, args: dict) -> str:
    from ..hooks.mcp_enforcement import mcp_http_call_tool
    return mcp_http_call_tool(url, tool, args, timeout=30)


def harness_fault(arm: str, seen: dict, allow: tuple = ()) -> str:
    """Why this run cannot be graded as the arm it is labelled, or ''."""
    if seen["store"] and seen["store"] != "connected":
        return f"store not connected to the client ({seen['store']})"
    blocked = [n for n in seen["denied"]
               if n in ALLOW or n in allow or n.startswith("mcp__mcm-engine")]
    if blocked:
        return f"client denied a tool the task may use: {', '.join(blocked)}"
    want = set(_HOOKS.get(arm, {}))
    extra = sorted(set(seen["hooks_ran"]) - want)
    if extra:
        return f"arm {arm} ran hooks it should not have: {', '.join(extra)}"
    need = {e for e in want if e == "UserPromptSubmit"
            or (e == "PreToolUse" and seen["matched_calls"])}
    missing = sorted(need - set(seen["hooks_ran"]))
    if missing:
        return f"arm {arm} never ran its {', '.join(missing)} hook"
    return ""


def _hook_events(work: Path) -> dict:
    log = work / ".claude" / "mcp-enforcement-events.jsonl"
    if not log.exists():
        return {}
    actions = []
    for line in jsonl_lines(log.read_text(encoding="utf-8")):
        try:
            actions.append(json.loads(line).get("action", ""))
        except ValueError:
            continue
    return dict(Counter(a for a in actions if a))


def run_one(task: Task, arm: str, *, rep: int, out: Path, claude_bin: str, engine_bin: str,
            model: str, kb_url: str, timeout: float = 1200, max_budget_usd: float = 0.0,
            work_root: Optional[Path] = None, clean_control: bool = False, hook_bin: str = "",
            keep_sessions: bool = False) -> dict:
    name = f"{task.id}-{arm}-{rep}"
    cell = Path(out).resolve() / "runs" / name
    home = Path(work_root).resolve() / name if work_root else cell
    for d in {cell, home}:
        if d.exists():
            shutil.rmtree(d)
    cell.mkdir(parents=True)
    work = home / "work"
    if task.files:
        shutil.copytree(task.files, work)
    else:
        work.mkdir(parents=True)
    row = {"task": task.id, "arm": arm, "rep": rep, "model": model, "ts": time.time(),
           "instructions": instruction_files(work)}
    if clean_control and row["instructions"]:
        return {**row, "error": "work dir is under an instruction file: " + ", ".join(row["instructions"])}
    subprocess.run(["git", "init", "-q"], cwd=work, check=True)
    (work / ".claude").mkdir(exist_ok=True)
    (work / ".claude" / "settings.json").write_text(
        json.dumps(arm_settings(arm, engine_bin, kb_url, hook_bin), indent=1), encoding="utf-8")
    mcp = cell / "mcp.json"
    mcp.write_text(json.dumps({"mcpServers": {"mcm-engine": {"type": "http", "url": kb_url}}}), encoding="utf-8")
    argv = [claude_bin, "-p", "--model", model, "--output-format", "stream-json", "--verbose",
            "--include-hook-events",
            "--setting-sources", "project", "--strict-mcp-config", "--mcp-config", str(mcp),
            "--permission-mode", "dontAsk", *([] if keep_sessions else ["--no-session-persistence"]),
            "--allowedTools", *ALLOW, *task.allow]
    if max_budget_usd:
        argv += ["--max-budget-usd", str(max_budget_usd)]
    try:
        r = subprocess.run(argv, input=task.prompt, cwd=work, capture_output=True, text=True,
                           encoding="utf-8", timeout=timeout)
    except subprocess.TimeoutExpired:
        return {**row, "error": f"timed out after {timeout:.0f}s"}
    (cell / "stream.jsonl").write_text(r.stdout, encoding="utf-8")
    (cell / "stderr.txt").write_text(r.stderr, encoding="utf-8")
    row.update(read_stream(r.stdout))
    row["hook_events"] = _hook_events(work)
    if r.returncode and not row["error"]:
        row["error"] = f"client exit {r.returncode}"
    if row["error"]:
        row["error"] = f"{row['error']} {r.stderr.strip()[-200:]}".strip()
        return row
    row["error"] = harness_fault(arm, row, task.allow)
    if not row["error"]:
        row.update(grade(task, work))
    return row


def cells(tasks: list[Task], arms: list[str], *, repeats: int, seed: int) -> list[tuple]:
    rng = random.Random(seed)
    out = []
    for rep in range(repeats):
        for task in tasks:
            order = list(arms)
            rng.shuffle(order)
            out += [(task, arm, rep) for arm in order]
    return out


def _load_rows(path: Path) -> dict:
    rows = {}
    if path.exists():
        for line in jsonl_lines(path.read_text(encoding="utf-8")):
            row = json.loads(line)
            rows[(row["task"], row["arm"], row["rep"])] = row
    return rows


def run(tasks: list[Task], arms: list[str], *, out: Path, kb: Callable, repeats: int = 1,
        seed: int = 0, max_total_usd: float = 0.0, on_row: Optional[Callable] = None,
        **kw) -> list[dict]:
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    store = out / "results.jsonl"
    done = _load_rows(store)
    seeds = [s for t in tasks for s in t.seed]
    for task, arm, rep in cells(tasks, arms, repeats=repeats, seed=seed):
        key = (task.id, arm, rep)
        if key in done and not done[key].get("error"):
            continue
        spent = sum(r.get("cost_usd", 0.0) for r in done.values())
        if max_total_usd and spent >= max_total_usd:
            break
        with kb() as url:
            try:
                for s in seeds:
                    _call_tool(url, s["tool"], s["args"])
            except Exception as e:
                row = {"task": task.id, "arm": arm, "rep": rep, "error": f"seed could not be planted: {e}"}
            else:
                row = run_one(task, arm, rep=rep, out=out, kb_url=url, **kw)
        done[key] = row
        with store.open("a", encoding="utf-8") as f:
            f.write(json.dumps(row) + "\n")
        if on_row:
            on_row(row)
    return list(_load_rows(store).values())


def traps(rows: list[dict], *, need: int = 3, of: int = 5) -> dict:
    """Per task, how often the control failed; a trap fails at least ``need`` in ``of``."""
    out: dict[str, dict] = {}
    for r in rows:
        if r.get("arm") != CONTROL or r.get("error") or "success" not in r:
            continue
        t = out.setdefault(r["task"], {"failed": 0, "runs": 0, "trap": False})
        t["runs"] += 1
        t["failed"] += not r["success"]
    for t in out.values():
        t["trap"] = t["runs"] >= of and t["failed"] * of >= need * t["runs"]
    return out


def format_traps(found: dict, *, need: int = 3, of: int = 5) -> str:
    n = sum(t["trap"] for t in found.values())
    lines = [f"{n} traps (control fails at least {need} of {of})"]
    for task, t in sorted(found.items(), key=lambda kv: (-kv[1]["trap"], -kv[1]["failed"], kv[0])):
        lines.append(f"  {task:<22}{t['failed']} of {t['runs']} failed{'  trap' if t['trap'] else ''}")
    return "\n".join(lines)


def _regret(row: dict) -> bool:
    return bool(row.get("repeated_failure") or row.get("violated_constraint"))


def _mean(xs) -> float:
    xs = list(xs)
    return sum(xs) / len(xs) if xs else 0.0


def _by_task(rows: list[dict], fn) -> dict:
    groups: dict = {}
    for r in rows:
        groups.setdefault(r["task"], []).append(fn(r))
    return {t: _mean(v) for t, v in groups.items()}


def summarize(rows: list[dict]) -> dict:
    out = {}
    good = [r for r in rows if not r.get("error")]
    control = [r for r in good if r["arm"] == CONTROL]
    for arm in sorted({r["arm"] for r in rows}):
        mine = [r for r in good if r["arm"] == arm]
        s = {
            "n": len(mine),
            "errors": sum(1 for r in rows if r["arm"] == arm and r.get("error")),
            "success": _mean(bool(r.get("success")) for r in mine),
            "used_memory": _mean(bool(r.get("used_memory")) for r in mine),
            "regret": _mean(_regret(r) for r in mine),
            "kb_reads": _mean(r.get("kb_reads", 0) for r in mine),
            "turns": _mean(r.get("turns", 0) for r in mine),
            "output": _mean(r.get("output", 0) for r in mine),
            "cost_usd": sum(r.get("cost_usd", 0.0) for r in mine),
        }
        if arm != CONTROL and control:
            diff = {}
            for name, fn in (("success", lambda r: bool(r.get("success"))), ("regret", _regret),
                             ("cost_usd", lambda r: r.get("cost_usd", 0.0))):
                a, b = _by_task(mine, fn), _by_task(control, fn)
                shared = sorted(set(a) & set(b))
                diff["tasks"] = len(shared)
                diff[name] = _mean(a[t] - b[t] for t in shared)
            s["vs_control"] = diff
        out[arm] = s
    return out


def _cell(rows: list[dict]) -> str:
    good = [r for r in rows if not r.get("error")]
    if not good:
        return "error" if rows else "-"
    if len(good) > 1:
        return f"{sum(bool(r.get('success')) for r in good)}/{len(good)}"
    return "regret" if _regret(good[0]) else "pass" if good[0].get("success") else "fail"


def format_report(rows: list[dict], memory: Optional[dict] = None) -> str:
    s = summarize(rows)
    lines = ["cost_usd is the client's list price for the tokens, not a charge.",
             "arm   n  err  success  used  regret  kb_reads  turns  output  cost_usd  per_run"]
    for arm, v in s.items():
        per = v["cost_usd"] / v["n"] if v["n"] else 0.0
        lines.append(f"{arm:<4}{v['n']:>3}{v['errors']:>5}{v['success']:>9.2f}{v['used_memory']:>6.2f}"
                     f"{v['regret']:>8.2f}{v['kb_reads']:>10.1f}{v['turns']:>7.1f}{v['output']:>8.0f}"
                     f"{v['cost_usd']:>10.2f}{per:>9.2f}")
    lines.append(f"total cost_usd {sum(v['cost_usd'] for v in s.values()):.2f}")
    paired_lines = [
        f"{arm} vs {CONTROL} on {d['tasks']} tasks: success {d['success']:+.2f}, "
        f"regret {d['regret']:+.2f}, cost_usd per run {d['cost_usd']:+.2f}"
        for arm, v in s.items() if (d := v.get("vs_control")) and d["tasks"]]
    arms = sorted(s)
    width = max([len(r["task"]) for r in rows] + [4]) + 2
    grid = [f"{'task':<{width}}" + "".join(f"{a:<8}" for a in arms) + "memory"]
    for task in sorted({r["task"] for r in rows}):
        grid.append(f"{task:<{width}}" + "".join(
            f"{_cell([r for r in rows if r['task'] == task and r['arm'] == a]):<8}" for a in arms)
            + (memory or {}).get(task, ""))
    return "\n".join(lines + paired_lines + grid)


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@contextmanager
def scratch_database(dsn: str, template: str, prefix: str = "pe") -> Iterator[tuple[str, str]]:
    """A copy of ``template`` on ``dsn``'s server, dropped afterwards; yields its name and DSN."""
    import psycopg
    from psycopg import sql
    from psycopg.conninfo import make_conninfo

    name = f"{prefix}_{uuid.uuid4().hex[:12]}"
    admin = psycopg.connect(dsn, autocommit=True)
    try:
        admin.execute(sql.SQL("CREATE DATABASE {} TEMPLATE {}").format(
            sql.Identifier(name), sql.Identifier(template)))
        try:
            yield name, make_conninfo(dsn, dbname=name)
        finally:
            admin.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name)))
    finally:
        admin.close()


@contextmanager
def scratch_kb(dsn: str, template: str, engine_bin: str, root: Path,
               ready_timeout: float = 120) -> Iterator[str]:
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    with scratch_database(dsn, template) as (name, copy_dsn):
        yield from _serve_scratch(name, copy_dsn, engine_bin, root, ready_timeout)


def _serve_scratch(name: str, copy_dsn: str, engine_bin: str, root: Path, ready_timeout: float) -> Iterator[str]:
    port = _free_port()
    env = {**os.environ, "MCM_PROJECT_NAME": "paired-eval", "MCM_BACKENDS_STORAGE": "postgres",
           "MCM_BACKENDS_SEARCH": "postgres", "MCM_BACKENDS_COUNTERS": "postgres",
           "MCM_POSTGRES_DSN": copy_dsn, "MCM_TLS_PORT": "0"}
    log = (root / f"{name}.log").open("w", encoding="utf-8")
    proc = subprocess.Popen([engine_bin, "serve", "--port", str(port), "--transport",
                             "streamable-http", "--project-root", str(root)],
                            env=env, stdout=log, stderr=subprocess.STDOUT)
    try:
        deadline = time.time() + ready_timeout
        while True:
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=2).read()
                break
            except OSError:
                if proc.poll() is not None or time.time() > deadline:
                    raise RuntimeError(f"store server did not come up; see {log.name}")
                time.sleep(0.3)
        yield f"http://127.0.0.1:{port}/mcp"
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=20)
        except subprocess.TimeoutExpired:
            proc.kill()
        log.close()
