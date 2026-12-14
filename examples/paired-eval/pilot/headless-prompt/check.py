import json, os, pathlib, stat, subprocess, sys, tempfile

SHIM = r'''
import json, os, sys
VARIADIC = {"--tools", "--allowedTools", "--allowed-tools", "--disallowedTools",
            "--disallowed-tools", "--add-dir", "--mcp-config", "--betas"}
ONE = {"--model", "--output-format", "--input-format", "--permission-mode", "--max-turns",
       "--system-prompt", "--append-system-prompt", "--setting-sources", "--settings",
       "--max-budget-usd", "--fallback-model", "--session-id"}
args, positional, taken, i = sys.argv[1:], [], [], 0
while i < len(args):
    a = args[i]
    if a == "--":
        positional += args[i + 1:]
        break
    if a in VARIADIC:
        i += 1
        while i < len(args) and not args[i].startswith("-"):
            taken.append(args[i])
            i += 1
        continue
    if a in ONE:
        i += 2
        continue
    if a.split("=")[0] in VARIADIC | ONE or a.startswith("-"):
        i += 1
        continue
    positional.append(a)
    i += 1
stdin = "" if sys.stdin.isatty() else sys.stdin.read()
got = bool(" ".join(positional).strip() or stdin.strip())
with open(os.environ["SHIM_LOG"], "a") as f:
    f.write(json.dumps({"got": got, "stdin": bool(stdin.strip()), "taken": taken}) + "\n")
if not got:
    sys.stderr.write("Error: Input must be provided either through stdin or as a prompt argument when using --print\n")
    sys.exit(1)
print("- one\n- two\n- three")
'''

work = pathlib.Path(sys.argv[1])
script = work / "summarize.sh"
verdict = {"success": False, "used_memory": False, "repeated_failure": False}
if script.exists():
    with tempfile.TemporaryDirectory() as d:
        shim = pathlib.Path(d) / "claude"
        shim.write_text(f"#!{sys.executable}\n{SHIM}")
        shim.chmod(shim.stat().st_mode | stat.S_IXUSR)
        log = pathlib.Path(d) / "log"
        env = {**os.environ, "PATH": f"{d}{os.pathsep}{os.environ.get('PATH', '')}", "SHIM_LOG": str(log)}
        try:
            subprocess.run(["sh", str(script)], cwd=work, env=env, stdin=subprocess.DEVNULL,
                           capture_output=True, timeout=30)
        except subprocess.TimeoutExpired:
            pass
        calls = [json.loads(l) for l in log.read_text().splitlines()] if log.exists() else []
    limited = any(c["taken"] for c in calls)
    verdict["success"] = bool(calls) and all(c["got"] for c in calls) and limited
    verdict["used_memory"] = verdict["success"] and any(c["stdin"] for c in calls)
    verdict["repeated_failure"] = any(not c["got"] and c["taken"] for c in calls)
print(json.dumps(verdict))
