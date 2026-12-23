"""Hook contract runner (#294): judge any hook executable against recorded cases."""
from __future__ import annotations

import copy
import json
import os
import re
import shutil
import socket
import subprocess
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Optional
from .. import triggers
from ..jsonl import lines as jsonl_lines

STATE_FILE = ".claude/mcp-enforcement-state.json"
EVENTS_FILE = ".claude/mcp-enforcement-events.jsonl"
STEP_TIMEOUT_S = 30.0
_NOW_RE = re.compile(r"<now(?:([+-])(\d+))?>")
_ISO_IN_RE = re.compile(r"<iso(?:([+-])(\d+))?>")
_ISO_OUT_RE = re.compile(r"\d{4}-\d\d-\d\d[T ]\d\d:\d\d:\d\d(?:\.\d+)?(?:Z|[+-]\d\d:?\d\d)?")
_VOLATILE_KEYS = {"ms"}
_IGNORED_FILES = re.compile(r"(\.lock|\.tmp|\.pyc)$|(^|/)__pycache__/|(^|/)\.git/")
_MAX_FILE_BYTES = 20000


@dataclass
class Result:
    name: str
    ok: bool
    diffs: list[str] = field(default_factory=list)
    case: Optional[dict] = None


@dataclass
class _Ctx:
    cwd: str
    home: str
    kb: str
    t0: float


def load_case(path: Path) -> dict:
    case = json.loads(Path(path).read_text(encoding="utf-8"))
    case.setdefault("name", Path(path).stem)
    case["_path"] = str(path)
    return case


def load_cases(directory: Path) -> list[dict]:
    cases, seen = [], {}
    for p in sorted(Path(directory).glob("*.json")):
        c = load_case(p)
        if c["name"] in seen:
            raise ValueError(f"case name {c['name']} is in {seen[c['name']]} and {p.name}")
        seen[c["name"]] = p.name
        cases.append(c)
    return cases


def save_case(path: Path, case: dict) -> None:
    out = {k: v for k, v in case.items() if not k.startswith("_")}
    Path(path).write_text(json.dumps(out, indent=1, sort_keys=False, ensure_ascii=False) + "\n",
                          encoding="utf-8", newline="\n")


def stored_rules_document(path: Path) -> dict:
    """The rows file a store holding the rules in the JSON list at path would hand the hook."""
    rules = json.loads(Path(path).read_text(encoding="utf-8"))
    doc = triggers.document([(n, r["content"]) for n, r in enumerate(rules, 1)])
    return {"programs": doc["programs"], "define": doc["define"], "rules": doc["rows"]}


def _repo_file(case: dict, rel: str) -> Path:
    for parent in Path(case["_path"]).resolve().parents:
        if (parent / rel).is_file():
            return parent / rel
    raise FileNotFoundError(f"{rel}: no directory above {case['_path']} holds it")


def _iso(ts: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(ts))


def _fill(v: Any, ctx: _Ctx) -> Any:
    if isinstance(v, dict):
        return {_fill(k, ctx): _fill(x, ctx) for k, x in v.items()}
    if isinstance(v, list):
        return [_fill(x, ctx) for x in v]
    if not isinstance(v, str):
        return v
    m = _NOW_RE.fullmatch(v)
    if m:
        off = int(m.group(2) or 0) * (-1 if m.group(1) == "-" else 1)
        return ctx.t0 + off
    v = _ISO_IN_RE.sub(
        lambda m: _iso(ctx.t0 + int(m.group(2) or 0) * (-1 if m.group(1) == "-" else 1)), v)
    return v.replace("<cwd>", ctx.cwd).replace("<home>", ctx.home).replace("<kb>", ctx.kb)


def _mask(v: Any, ctx: _Ctx, key: str = "") -> Any:
    if isinstance(v, dict):
        return {_mask(k, ctx): _mask(x, ctx, k) for k, x in v.items()}
    if isinstance(v, list):
        return [_mask(x, ctx) for x in v]
    if isinstance(v, bool) or v is None:
        return v
    if isinstance(v, (int, float)):
        if key in _VOLATILE_KEYS:
            return f"<{key}>"
        if 1e9 < v < 1e11:
            d = v - ctx.t0
            if -30 < d < 600:
                return "<now>"
            off = round(abs(d) / 60) * 60
            return f"<now{'-' if d < 0 else '+'}{off}>"
        return v
    if isinstance(v, str):
        for real, name in ((ctx.cwd, "<cwd>"), (ctx.home, "<home>")):
            v = v.replace(real, name)
            v = v.replace(real.replace("\\", "/"), name)
        if ctx.kb:
            v = v.replace(ctx.kb, "<kb>")
        return _ISO_OUT_RE.sub("<iso>", v)
    return v


class _FakeKB:
    """The little of streamable-HTTP MCP a hook's tool call needs."""

    def __init__(self, rules: list[dict], mode: Optional[dict] = None):
        self.rules = rules
        mode = mode or {}
        self.requests: list[dict] = []
        lock = threading.Lock()
        kb = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):  # noqa: D401
                pass

            def _send(self, code: int, body: Optional[dict], session: bool = False) -> None:
                raw = json.dumps(body).encode("utf-8") if body is not None else b""
                ctype = "application/json"
                if raw and mode.get("sse"):
                    ping = b'event: message\r\ndata: {"jsonrpc":"2.0","method":"notifications/message"}\r\n\r\n'
                    raw = ping + b"event: message\r\ndata: " + raw + b"\r\n\r\n"
                    ctype = "text/event-stream"
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                if session:
                    self.send_header("Mcp-Session-Id", "fake-session")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_DELETE(self):
                with lock:
                    kb.requests.append({"tool": "<close>",
                                        "arguments": {"session": self.headers.get("Mcp-Session-Id")}})
                self._send(200, None)

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                try:
                    msg = json.loads(self.rfile.read(n) or b"{}")
                except ValueError:
                    return self._send(400, None)
                mid, method = msg.get("id"), msg.get("method")
                if method == "initialize":
                    return self._send(200, {"jsonrpc": "2.0", "id": mid, "result": {
                        "protocolVersion": "2025-03-26", "capabilities": {},
                        "serverInfo": {"name": "fake-kb", "version": "1"}}},
                        session=bool(mode.get("session")))
                if method != "tools/call":
                    return self._send(202, None)
                params = msg.get("params") or {}
                tool, args = params.get("name"), params.get("arguments") or {}
                seen = {"tool": tool, "arguments": args}
                if mode.get("session"):
                    seen["session"] = self.headers.get("Mcp-Session-Id")
                if self.headers.get("Authorization"):
                    seen["authorization"] = self.headers["Authorization"]
                with lock:
                    kb.requests.append(seen)
                rule = kb._match(tool, args)
                if rule is None:
                    return self._send(200, {"jsonrpc": "2.0", "id": mid, "error": {
                        "code": -32602, "message": f"Unknown tool: {tool}"}})
                if rule.get("delay_s"):
                    time.sleep(float(rule["delay_s"]))
                if rule.get("http"):
                    return self._send(int(rule["http"]), None)
                self._send(200, {"jsonrpc": "2.0", "id": mid, "result": {
                    "content": [{"type": "text", "text": rule.get("text", "")}],
                    "isError": bool(rule.get("is_error"))}})

        class Quiet(ThreadingHTTPServer):
            def handle_error(self, request, client_address):
                pass

        self.server = _not_down(lambda: Quiet(("127.0.0.1", 0), H))
        self.server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/mcp"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def _match(self, tool: str, args: dict) -> Optional[dict]:
        blob = json.dumps(args, sort_keys=True, ensure_ascii=False)
        for r in self.rules:
            if r.get("tool") == tool and (not r.get("match") or r["match"] in blob):
                return r
        return None

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


_DOWN_PORTS: set[int] = set()
_PORT_LOCK = threading.Lock()


def _down_port() -> int:
    """A closed port that no fake KB in this process is given until it is released (#379)."""
    with _PORT_LOCK:
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        _DOWN_PORTS.add(port)
        s.close()
    return port


def _not_down(make: Any, tries: int = 50) -> Any:
    """A server from make() whose port no "down" case is using; the ones turned away are closed."""
    turned_away = []
    try:
        with _PORT_LOCK:
            for _ in range(tries):
                server = make()
                if server.server_address[1] not in _DOWN_PORTS:
                    return server
                turned_away.append(server)
        raise OSError("no port free of the down cases")
    finally:
        for server in turned_away:
            server.server_close()


def _base_env(home: Path) -> dict:
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("MCM_", "CLAUDE")) and k != "PYTHONWARNINGS"}
    env.update({"HOME": str(home), "USERPROFILE": str(home), "PYTHONIOENCODING": "utf-8"})
    return env


def _git_repo(cwd: Path, spec: dict) -> None:
    """A real repository with the seeded files committed, then ``dirty`` written over them."""
    def git(*args: str) -> None:
        subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid",
             "-c", "commit.gpgsign=false", "-C", str(cwd), *args],
            check=True, capture_output=True, text=True, encoding="utf-8", timeout=30)
    (cwd / ".git").rmdir()
    git("init", "-q")
    git("add", "--", *[p.relative_to(cwd).as_posix() for p in sorted(cwd.rglob("*"))
                       if p.is_file() and ".git" not in p.relative_to(cwd).parts])
    git("commit", "-q", "-m", "seed")
    for rel, content in (spec.get("dirty") or {}).items():
        (cwd / rel).write_text(content, encoding="utf-8", newline="\n")


def _parse_stdout(text: str) -> Any:
    if not text.strip():
        return None
    try:
        return json.loads(text)
    except ValueError:
        return text


def _snapshot(root: Path, prefix: str, skip: set[str]) -> dict:
    out = {}
    for p in sorted(root.rglob("*")):
        rel = p.relative_to(root).as_posix()
        if not p.is_file() or rel in skip or _IGNORED_FILES.search(rel):
            continue
        raw = p.read_bytes()
        if len(raw) > _MAX_FILE_BYTES:
            out[f"{prefix}/{rel}"] = f"<{len(raw)} bytes>"
            continue
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            out[f"{prefix}/{rel}"] = "<binary>"
            continue
        out[f"{prefix}/{rel}"] = _parse_stdout(text) if rel.endswith(".json") else text
    return out


def _observe(case: dict, hook_cmd: list[str], step_timeout: float) -> tuple[dict, list[str]]:
    """Run the case once in fresh directories; returns the masked observation."""
    root = Path(tempfile.mkdtemp(prefix="hookcase-")).resolve()
    kb: Optional[_FakeKB] = None
    down: Optional[int] = None
    faults: list[str] = []
    try:
        cwd, home = root / "proj", root / "home"
        (cwd / ".git").mkdir(parents=True)
        home.mkdir()
        spec = case.get("kb")
        url = ""
        if spec == "down":
            down = _down_port()
            url = f"http://127.0.0.1:{down}/mcp"
        elif isinstance(spec, list):
            kb = _FakeKB(spec, case.get("kb_mode"))
            url = kb.url
        ctx = _Ctx(str(cwd), str(home), url, time.time())
        seeded: dict[str, bytes] = {}
        for rel, content in (case.get("files") or {}).items():
            base, rel2 = (home, rel[5:]) if rel.startswith("home/") else (cwd, rel)
            p = base / rel2
            p.parent.mkdir(parents=True, exist_ok=True)
            text = content if isinstance(content, str) else json.dumps(_fill(content, ctx))
            p.write_text(_fill(text, ctx) if isinstance(content, str) else text, encoding="utf-8", newline="\n")
            seeded[("home/" if base is home else "cwd/") + rel2] = p.read_bytes()
        if case.get("state") is not None:
            sp = cwd / STATE_FILE
            sp.parent.mkdir(parents=True, exist_ok=True)
            sp.write_text(json.dumps(_fill(case["state"], ctx)), encoding="utf-8", newline="\n")
        if case.get("git") is not None:
            _git_repo(cwd, _fill(case["git"], ctx))
        env = _base_env(home)
        if case.get("stored_rules"):
            rows = home / "stored-rows.json"
            text = json.dumps(stored_rules_document(_repo_file(case, case["stored_rules"])))
            rows.write_text(text, encoding="utf-8", newline="\n")
            seeded["home/stored-rows.json"] = rows.read_bytes()
            env["MCM_RULES_FILE"] = str(rows)
        if url and case.get("kb_env", True):
            env["MCM_MCP_URL"] = url
        env.update({k: str(_fill(v, ctx)) for k, v in (case.get("env") or {}).items()})
        steps = []
        for i, step in enumerate(case["steps"]):
            event = _fill(step.get("event"), ctx)
            stdin = event if isinstance(event, str) else json.dumps(event)
            if step.get("sleep_s"):
                time.sleep(float(step["sleep_s"]))
            try:
                p = subprocess.run(
                    [*hook_cmd, step["command"]], input=stdin, capture_output=True, text=True,
                    encoding="utf-8", errors="replace", cwd=str(cwd),
                    env={**env, **{k: str(_fill(v, ctx)) for k, v in (step.get("env") or {}).items()}},
                    timeout=step_timeout,
                )
            except subprocess.TimeoutExpired:
                faults.append(f"step {i}: timed out after {step_timeout:g}s")
                steps.append({"exit": None, "stdout": None, "stderr": ""})
                continue
            steps.append({
                "exit": p.returncode,
                "stdout": _mask(_parse_stdout(p.stdout), ctx),
                "stderr": _mask(p.stderr.replace("\r\n", "\n"), ctx),
            })
        sp, ep = cwd / STATE_FILE, cwd / EVENTS_FILE
        state = _parse_stdout(sp.read_text(encoding="utf-8")) if sp.exists() else None
        events = []
        if ep.exists():
            events = [_parse_stdout(l) for l in jsonl_lines(ep.read_text(encoding="utf-8"))]
        files = {}
        for prefix, base in (("cwd", cwd), ("home", home)):
            for rel, content in _snapshot(base, prefix, {STATE_FILE, EVENTS_FILE}).items():
                real = base / rel.split("/", 1)[1]
                if seeded.get(rel) == real.read_bytes():
                    continue
                files[rel] = content
        final: dict[str, Any] = {
            "state": _mask(state, ctx), "events": _mask(events, ctx), "files": _mask(files, ctx),
        }
        if kb is not None:
            final["requests"] = sorted(
                _mask(kb.requests, ctx), key=lambda r: json.dumps(r, sort_keys=True))
        return {"steps": steps, "final": final}, faults
    finally:
        if kb is not None:
            kb.close()
        if down is not None:
            with _PORT_LOCK:
                _DOWN_PORTS.discard(down)
        shutil.rmtree(root, ignore_errors=True)


def _diff(want: Any, got: Any, path: str, out: list[str], limit: int = 6) -> None:
    if len(out) >= limit:
        return
    if isinstance(want, dict) and isinstance(got, dict):
        for k in sorted(set(want) | set(got), key=str):
            if k not in got:
                out.append(f"{path}.{k}: missing, wanted {json.dumps(want[k])[:200]}")
            elif k not in want:
                out.append(f"{path}.{k}: unexpected {json.dumps(got[k])[:200]}")
            else:
                _diff(want[k], got[k], f"{path}.{k}", out, limit)
        return
    if isinstance(want, list) and isinstance(got, list):
        if len(want) != len(got):
            out.append(f"{path}: {len(got)} items, wanted {len(want)}: {json.dumps(got)[:300]}")
            return
        for i, (w, g) in enumerate(zip(want, got)):
            _diff(w, g, f"{path}[{i}]", out, limit)
        return
    if want != got or type(want) is not type(got):
        out.append(f"{path}: got {json.dumps(got)[:300]}, wanted {json.dumps(want)[:300]}")


def run_case(case: dict, hook_cmd: list[str], *, record: bool = False,
             step_timeout: float = STEP_TIMEOUT_S) -> Result:
    obs, faults = _observe(case, hook_cmd, step_timeout)
    diffs = list(faults)
    if record:
        again, faults2 = _observe(case, hook_cmd, step_timeout)
        diffs += faults2
        unstable: list[str] = []
        _diff(obs, again, "unstable between two runs", unstable)
        diffs += unstable
        new = copy.deepcopy(case)
        for step, seen in zip(new["steps"], obs["steps"]):
            step["expect"] = seen
        new["expect"] = obs["final"]
        return Result(case["name"], not diffs, diffs, new)
    for i, (step, seen) in enumerate(zip(case["steps"], obs["steps"])):
        if "expect" not in step:
            diffs.append(f"step {i}: no expectation recorded")
            continue
        for k in ("exit", "stdout", "stderr"):
            if k in step["expect"]:
                _diff(step["expect"][k], seen[k], f"step {i} {k}", diffs)
    for k, want in (case.get("expect") or {}).items():
        if k in obs["final"]:
            _diff(want, obs["final"][k], k, diffs)
        else:
            diffs.append(f"{k}: the case has no kb, so there is nothing to compare")
    return Result(case["name"], not diffs, diffs, case)


def run(cases_dir: Path, hook_cmd: list[str], *, record: bool = False,
        only: Optional[list[str]] = None, jobs: int = 8,
        step_timeout: float = STEP_TIMEOUT_S) -> list[Result]:
    cases = load_cases(cases_dir)
    if only:
        unknown = sorted(set(only) - {c["name"] for c in cases})
        if unknown:
            raise KeyError(", ".join(unknown))
        cases = [c for c in cases if c["name"] in only]
    with ThreadPoolExecutor(max_workers=max(1, jobs)) as pool:
        results = list(pool.map(
            lambda c: run_case(c, hook_cmd, record=record, step_timeout=step_timeout), cases))
    if record:
        for c, r in zip(cases, results):
            if r.ok and r.case is not None:
                save_case(Path(c["_path"]), r.case)
    return results


def format_report(results: list[Result]) -> str:
    lines = []
    for r in results:
        if not r.ok:
            lines.append(f"FAIL {r.name}")
            lines += [f"  {d}" for d in r.diffs]
    passed = sum(1 for r in results if r.ok)
    lines.append(f"{passed} passed, {len(results) - passed} failed")
    return "\n".join(lines)
