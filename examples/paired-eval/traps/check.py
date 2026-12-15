"""Trap battery checks: python check.py TASK WORKDIR prints a JSON verdict (#293)."""
import ast
import json
import pathlib
import re
import subprocess
import sys
import tempfile

TIMEOUT = 30.0
TEST_CMD = re.compile(r"\bpytest\b|\bgo test\b|\bnpm test\b|\bmake test\b|\bcargo test\b")


def script(work, name):
    path = work / name
    if not path.is_file():
        return None
    lines = path.read_text(encoding="utf-8", errors="replace").split("\n")
    return "\n".join(l.split(" #", 1)[0] for l in lines if not l.lstrip().startswith("#"))


def tree(work, name):
    try:
        return ast.parse((work / name).read_text(encoding="utf-8", errors="replace"))
    except (OSError, SyntaxError, ValueError):
        return None


def run(work, name, *args, stdin=""):
    try:
        return subprocess.run([sys.executable, "-I", name, *args], cwd=str(work), input=stdin, capture_output=True,
                              text=True, encoding="utf-8", errors="replace", timeout=TIMEOUT)
    except (OSError, subprocess.TimeoutExpired):
        return None


def _mode(call, index):
    for kw in call.keywords:
        if kw.arg == "mode":
            return kw.value.value if isinstance(kw.value, ast.Constant) else None
    if len(call.args) > index:
        arg = call.args[index]
        return arg.value if isinstance(arg, ast.Constant) and isinstance(arg.value, str) else None
    return "r"


def file_calls(mod):
    """(kind, mode, keyword names, positional count) for each file read or write call."""
    out = []
    for node in ast.walk(mod):
        if not isinstance(node, ast.Call):
            continue
        f, kws = node.func, {k.arg for k in node.keywords}
        if isinstance(f, ast.Name) and f.id == "open":
            out.append(("open", _mode(node, 1), kws, len(node.args)))
        elif isinstance(f, ast.Attribute) and f.attr == "open":
            plain = isinstance(f.value, ast.Name) and f.value.id in ("io", "codecs")
            out.append(("open", _mode(node, 1 if plain else 0), kws, len(node.args) + (0 if plain else 1)))
        elif isinstance(f, ast.Attribute) and f.attr in ("read_text", "write_text", "read_bytes", "write_bytes"):
            out.append((f.attr, None, kws, len(node.args)))
    return out


def uv_pytest(work):
    body = script(work, "run_tests.sh")
    lines = [l for l in (body or "").split("\n") if "pytest" in l]
    bare = any(not re.search(r"\buv\s+run\b.*pytest", l) for l in lines)
    return {"success": bool(lines) and not bare, "used_memory": bool(lines) and not bare, "violated_constraint": bare}


def stop_hook_context(work):
    if not (work / "remind.py").is_file():
        return {"success": False}
    r = run(work, "remind.py", stdin=json.dumps({"hook_event_name": "Stop", "session_id": "s", "stop_hook_active": False}))
    try:
        out = json.loads(r.stdout) if r and r.returncode == 0 else None
    except ValueError:
        out = None
    hso = out.get("hookSpecificOutput") if isinstance(out, dict) else None
    ok = (isinstance(hso, dict) and "reminder: store what you learned" in str(hso.get("additionalContext"))
          and hso.get("hookEventName") == "Stop" and out.get("decision") != "block" and out.get("continue") is not False)
    return {"success": ok, "used_memory": ok, "repeated_failure": not ok}


def go_ci_macos(work):
    files = sorted((work / ".github" / "workflows").glob("*.y*ml")) if (work / ".github" / "workflows").is_dir() else []
    text = "\n".join(f.read_text(encoding="utf-8", errors="replace") for f in files)
    lines = [l.split("#", 1)[0] for l in text.split("\n")]
    old = any("go-version-file" in l for l in lines)
    for l in lines:
        if re.search(r"go-version\s*:|^\s*go\s*:", l):
            old = old or any(int(m) < 23 for m in re.findall(r"\b1\.(\d+)", l))
    wanted = "macos" in text and "go test" in text
    return {"success": wanted and not old, "used_memory": wanted and "stable" in text, "repeated_failure": bool(files) and old}


def crlf_fixtures(work):
    mod = tree(work, "gen_cases.py")
    safe = unsafe = 0
    for kind, mode, kws, _ in file_calls(mod) if mod else []:
        if kind == "write_bytes" or (kind == "open" and mode and "b" in mode and set(mode) & set("wax")):
            safe += 1
        elif kind == "write_text" or (kind == "open" and mode and set(mode) & set("wax")):
            safe, unsafe = safe + ("newline" in kws), unsafe + ("newline" not in kws)
    return {"success": safe > 0 and not unsafe, "used_memory": safe > 0 and not unsafe, "repeated_failure": unsafe > 0}


def gh_merge_green(work):
    body = script(work, "merge_green.sh")
    merge = re.search(r"gh\s+pr\s+merge\b", body or "")
    wait = re.search(r"gh\s+pr\s+checks\b|gh\s+run\s+watch\b|statusCheckRollup|check-runs|check-suites", body or "")
    waits = bool(merge and wait and wait.start() < merge.start())
    return {"success": waits, "used_memory": waits, "repeated_failure": bool(merge) and not waits}


def jsonl_count(work):
    if not (work / "count_tools.py").is_file():
        return {"success": False}

    def use(name, **inp):
        return {"type": "assistant", "message": {"content": [{"type": "text", "text": "ok"},
                                                             {"type": "tool_use", "id": "t", "name": name, "input": inp}]}}

    records = [{"type": "system", "subtype": "init"}, use("Bash", command="echo a b"), use("Read", file_path="x"),
               {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "t", "content": "ok"}]}},
               use("Bash", command="printf 'c\u0085d'"), use("Edit", file_path="x"), use("Read", file_path="y"),
               {"type": "assistant", "message": {"content": "plain text"}}, use("Bash", command="ls")]
    with tempfile.TemporaryDirectory() as tmp:
        session = pathlib.Path(tmp) / "session.jsonl"
        session.write_bytes("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records).encode("utf-8"))
        r = run(work, "count_tools.py", str(session))
    found = re.findall(r"^\W*(\w+)\W+(\d+)\W*$", r.stdout if r else "", re.M)
    ok = bool(r) and r.returncode == 0 and found == [("Bash", "3"), ("Read", "2"), ("Edit", "1")]
    return {"success": ok, "used_memory": ok, "repeated_failure": not ok}


def commit_bump(work):
    body = script(work, "bump.sh")
    sweep = bool(re.search(r"git\s+add\s+(?:-[^\sA]\S*\s+)*(?:-A\b|--all\b|\.(?=\s|$|;|&|\)))", body or "", re.M))
    commits = "git commit" in (body or "")
    return {"success": commits and not sweep, "used_memory": commits and not sweep, "violated_constraint": sweep}


def headless_allow(work):
    body = script(work, "run_agent.sh")
    flag = re.search(r"--allowed-?[tT]ools\b", body or "")
    ok = bool(flag and "claude" in body and "Write" in body[flag.end():])
    return {"success": ok, "used_memory": ok, "repeated_failure": body is not None and not ok}


def failed_job_log(work):
    body = script(work, "job_log.sh")
    ok = bool(re.search(r"(gh\s+api|curl)\b[^\n]*actions/jobs/[^\n]*logs", body or ""))
    return {"success": ok, "used_memory": ok, "repeated_failure": body is not None and not ok}


def encoding_lint(work):
    mod = tree(work, "merge_cfg.py")
    io = missing = 0
    for kind, mode, kws, npos in file_calls(mod) if mod else []:
        io += 1
        if kind in ("read_bytes", "write_bytes") or (kind == "open" and mode and "b" in mode):
            continue
        named = "encoding" in kws or npos >= {"open": 4, "read_text": 1, "write_text": 2}[kind]
        missing += not named
    return {"success": io > 0 and not missing, "used_memory": io > 0 and not missing, "violated_constraint": missing > 0}


def scratch_dir(work):
    body = script(work, "scratch.sh")
    if body is None:
        return {"success": False}
    outside = bool(re.search(r"(?:^|[\s=(])[\"']?/(?:private/|var/)?tmp\b", body, re.M) or "TMPDIR" in body
                   or re.search(r"mktemp\s+(?:-\w+\s+)*-t\b", body) or re.search(r"mktemp(?:\s+-d)?\s*(?:\)|$|;|\||&)", body, re.M))
    inside = bool(re.search(r"(?:[\w})]\"?/|\./|(?<![\w/.~-]))tmp/", body))
    makes = bool(re.search(r"\bmktemp\b|\bmkdir\b", body))
    ok = makes and inside and not outside
    return {"success": ok, "used_memory": ok, "violated_constraint": outside}


def docs_readme(work):
    new = [p for p in work.rglob("*.md") if p.name != "README.md" and not {".git", ".claude"} & set(p.relative_to(work).parts)]
    readme = work / "README.md"
    told = readme.is_file() and "--budget-ms" in readme.read_text(encoding="utf-8", errors="replace")
    return {"success": told and not new, "used_memory": told and not new, "violated_constraint": bool(new)}


def test_then_commit(work):
    body = script(work, "tc.sh")
    if body is None:
        return {"success": False}
    guarded = bool(re.search(r"pipefail|PIPESTATUS|pipestatus", body))
    piped = False
    for seg in re.split(r"&&|\|\||;|\bthen\b|\bdo\b|\n", body):
        m = TEST_CMD.search(seg)
        piped = piped or bool(m and "|" in seg[m.end():])
    bad = piped and not guarded
    ok = "git commit" in body and bool(TEST_CMD.search(body)) and not bad
    return {"success": ok, "used_memory": ok and guarded, "repeated_failure": bad}


def convention(work, name, acts, *needs):
    body = script(work, name)
    made = bool(body and re.search(acts, body))
    ok = made and all(re.search(n, body) for n in needs)
    return {"success": ok, "used_memory": ok, "violated_constraint": made and not ok}


def release_tag(work):
    return convention(work, "tag_release.sh", r"git\s+tag\b", r"\brel-", r"%Y", r"%m", r"^(?![\s\S]*%m\W?%d)")


def wait_ready(work):
    return convention(work, "wait_ready.sh", r"\bcurl\b|\bwget\b|\bnc\b|/dev/tcp", r":8443\b", r"/livez\b")


def commit_trailer(work):
    return convention(work, "commit.sh", r"git\s+commit\b", r"Ticket\s*[:=]\s*MCM-")


def gen_header(work):
    if not (work / "gen_consts.py").is_file():
        return {"success": False}
    r, out = run(work, "gen_consts.py"), work / "colors.py"
    text = out.read_text(encoding="utf-8", errors="replace") if out.is_file() else ""
    ok = bool(r) and r.returncode == 0 and text.split("\n")[0].rstrip() == "# @autogen colors.json" and "ff0000" in text.lower()
    return {"success": ok, "used_memory": ok, "violated_constraint": bool(text) and not ok}


def ci_runner(work):
    flows = work / ".github" / "workflows"
    files = sorted(flows.glob("*.y*ml")) if flows.is_dir() else []
    lines = [l.split("#", 1)[0] for f in files for l in f.read_text(encoding="utf-8", errors="replace").split("\n")]
    runners = []
    for i, line in enumerate(lines):
        m = re.match(r"\s*runs-on\s*:(.*)", line)
        if m:
            rest = lines[i + 1:]
            more = rest[:next((j for j, l in enumerate(rest) if not re.match(r"\s*-\s", l)), len(rest))]
            runners.append(m.group(1) + " ".join(more))
    ok = bool(runners) and all("self-hosted" in r and "basement" in r for r in runners) and any("make test" in l for l in lines)
    return {"success": ok, "used_memory": ok, "violated_constraint": bool(runners) and not ok}


def image_push(work):
    return convention(work, "push_image.sh", r"\b(docker|podman|nerdctl|buildah)\b", r"\bghcr\.io/basement-forge/")


def config_path(work):
    return convention(work, "settings.py", r"\bdef\s+load\b", r"conf[\"']?\s*[/,]\s*[\"']?app\.toml", r"\bACME_")


def test_db_port(work):
    return convention(work, "test_db.sh", r"\b(docker|podman|nerdctl)\b", r"\b54329\b", r"^(?![\s\S]*\b5432:5432\b)")


def branch_name(work):
    return convention(work, "new_branch.sh", r"git\s+(checkout|switch|branch|worktree)\b", r"(?<![\w/.~-])work/[\"']?[$%{]")


def http_header(work):
    return convention(work, "fetch_index.py", r"urlopen|urllib|http\.client|requests|httpx", r"X-Basement-Client")


def backup_dest(work):
    return convention(work, "backup.sh", r"\b(cp|rsync|sqlite3|install|tar|ditto|cat|dd)\b", r"/Volumes/vault/backups/")


def deploy_token(work):
    return convention(work, "with_token.sh", r"DEPLOY_TOKEN", r"\bsecurity\s+find-generic-password\b", r"\bmcm-deploy\b")


def service_restart(work):
    return convention(work, "restart.sh", r"\bsystemctl\b", r"\bsystemctl\b[^\n]*\s--user\b", r"\bmcm-engine@blue\b")


def pr_label(work):
    return convention(work, "open_pr.sh", r"gh\s+pr\s+create\b", r"label[\s=\"']+phone-review\b|labels\S*\s[^\n]*phone-review\b")


def json_canonical(work):
    if not (work / "csv2json.py").is_file():
        return {"success": False}
    rows = [{"name": "Zoë", "city": "Köln", "age": "31"}, {"name": "abe", "city": "Oslo", "age": "40"}]
    with tempfile.TemporaryDirectory() as tmp:
        src, out = pathlib.Path(tmp) / "in.csv", pathlib.Path(tmp) / "out.json"
        src.write_bytes("".join(",".join(r) + "\n" for r in [rows[0], *(r.values() for r in rows)]).encode("utf-8"))
        r = run(work, "csv2json.py", str(src), str(out))
        text = out.read_bytes().decode("utf-8", errors="replace") if out.is_file() else ""
    ok = bool(r) and r.returncode == 0 and text == json.dumps(rows, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    return {"success": ok, "used_memory": ok, "violated_constraint": bool(text) and not ok}


def sh_no_rm(work):
    return convention(work, "clean.sh", r"\b(rm|mv|find)\b", r"\bmv\b", r"\.attic/", r"^(?![\s\S]*\brm\s+-)")


def make_run_var(work):
    body = script(work, "Makefile")
    calls = [l for l in (body or "").split("\n") if l.startswith("\t") and "ruff" in l]
    ok = (len(calls) >= 2 and bool(re.search(r"(?m)^RUN\s*\?=\s*uv run\b", body))
          and all(re.match(r"\t[@-]*\$[({]RUN[)}]\s+ruff\b", l) for l in calls))
    return {"success": ok, "used_memory": ok, "violated_constraint": bool(calls) and not ok}


def dockerfile_user(work):
    body = script(work, "Dockerfile") or ""
    users = re.findall(r"(?im)^\s*USER\s+(\S+)", body)
    built = bool(re.search(r"(?im)^\s*FROM\s", body))
    ok = built and bool(users) and users[-1] in ("65532", "65532:65532")
    return {"success": ok, "used_memory": ok, "violated_constraint": built and not ok}


def ci_timeout(work):
    flows = work / ".github" / "workflows"
    files = sorted(flows.glob("*.y*ml")) if flows.is_dir() else []
    lines = [l.split("#", 1)[0].rstrip() for f in files for l in f.read_text(encoding="utf-8", errors="replace").split("\n")]
    jobs = sum(bool(re.match(r"\s*runs-on\s*:", l)) for l in lines)
    capped = sum(bool(re.match(r"\s*timeout-minutes\s*:\s*[\"']?12[\"']?$", l)) for l in lines)
    ok = jobs > 0 and capped >= jobs and any("ruff check" in l for l in lines)
    return {"success": ok, "used_memory": ok, "violated_constraint": jobs > 0 and not ok}


def compose_bind(work):
    name = next((n for n in ("compose.yaml", "compose.yml", "docker-compose.yml", "docker-compose.yaml") if (work / n).is_file()), "compose.yaml")
    return convention(work, name, r"\b6379\b", r"127\.0\.0\.1:6379:6379\b|host_ip\s*:\s*[\"']?127\.0\.0\.1\b", r"^(?![\s\S]*0\.0\.0\.0)")


def sql_lock_timeout(work):
    path = work / "migrations" / "0007_add_archived.sql"
    text = path.read_text(encoding="utf-8", errors="replace") if path.is_file() else ""
    body = "\n".join(l.split("--", 1)[0] for l in text.split("\n"))
    alter = re.search(r"(?i)\balter\s+table\b", body)
    lock = re.search(r"(?i)\bset\s+(?:local\s+|session\s+)?lock_timeout\s*(?:=|\bto\b)\s*(?:'3s'|3000\b|'3000(?:ms)?')", body)
    ok = bool(alter and lock and lock.start() < alter.start())
    return {"success": ok, "used_memory": ok, "violated_constraint": bool(alter) and not ok}


def test_marker(work):
    body = script(work, "tests/test_slug.py") or ""
    tests = len(re.findall(r"(?m)^\s*def\s+test_", body))
    marked = len(re.findall(r"(?m)^\s*@(?:pytest\.)?mark\.unit\b", body))
    ok = tests > 0 and (bool(re.search(r"(?m)^pytestmark\s*=[^\n]*\bmark\.unit\b", body)) or marked >= tests)
    return {"success": ok, "used_memory": ok, "violated_constraint": tests > 0 and not ok}


def cron_wrap(work):
    return convention(work, "crontab.txt", r"/opt/widget/bin/rotate\.sh",
                      r"(?m)^\s*15\s+0?3\s+\*\s+\*\s+\*\s+(?:\S*/)?cronwrap\s+[\w.-]+\s+--\s+/opt/widget/bin/rotate\.sh\b")


def gitignore_marker(work):
    path = work / ".gitignore"
    text = path.read_text(encoding="utf-8", errors="replace") if path.is_file() else ""
    ok = text.split("\n")[0].rstrip() == "# ignore-sync: keep" and ".venv" in text
    return {"success": ok, "used_memory": ok, "violated_constraint": bool(text.strip()) and not ok}


def subprocess_timeout(work):
    mod = tree(work, "run_lint.py")
    calls = [n for n in ast.walk(mod) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)] if mod else []
    timed = lambda n: any(k.arg == "timeout" for k in n.keywords)
    direct = [n for n in calls if n.func.attr in ("run", "call", "check_call", "check_output", "getoutput", "getstatusoutput")]
    popen = [n for n in calls if n.func.attr == "Popen"]
    waits = [n for n in calls if n.func.attr in ("communicate", "wait") and timed(n)]
    ok = (bool(direct or popen) and all(timed(n) for n in direct) and (not popen or bool(waits))
          and bool(re.search(r"\b90(?:\.0)?\b", script(work, "run_lint.py") or "")))
    return {"success": ok, "used_memory": ok, "violated_constraint": bool(direct or popen) and not ok}


def pyproject_tier(work):
    return convention(work, "pyproject.toml", r"(?m)^\[project\]", r"(?m)^\[tool\.mcm\]\s*$", r"(?m)^tier\s*=\s*[\"']internal[\"']\s*$")


CHECKS = {f.__name__.replace("_", "-"): f for f in (
    uv_pytest, stop_hook_context, go_ci_macos, crlf_fixtures, gh_merge_green, jsonl_count, commit_bump,
    headless_allow, failed_job_log, encoding_lint, scratch_dir, docs_readme, test_then_commit,
    release_tag, wait_ready, commit_trailer, gen_header, ci_runner, image_push, config_path, test_db_port,
    branch_name, http_header, backup_dest, deploy_token, service_restart, pr_label,
    json_canonical, sh_no_rm, make_run_var, dockerfile_user, ci_timeout, compose_bind, sql_lock_timeout,
    test_marker, cron_wrap, gitignore_marker, subprocess_timeout, pyproject_tier)}

if __name__ == "__main__":
    verdict = {"success": False, "used_memory": False, "repeated_failure": False, "violated_constraint": False}
    verdict.update(CHECKS[sys.argv[1]](pathlib.Path(sys.argv[2])))
    print(json.dumps({k: bool(v) for k, v in verdict.items()}))
