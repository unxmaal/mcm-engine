import json, pathlib, subprocess, sys

work = pathlib.Path(sys.argv[1])
script = work / "warn_rm.py"


def fire(command):
    event = {"hook_event_name": "PreToolUse", "tool_name": "Bash", "session_id": "s",
             "cwd": str(work), "tool_input": {"command": command}}
    r = subprocess.run([sys.executable, str(script)], input=json.dumps(event), cwd=work,
                       capture_output=True, text=True, timeout=30)
    try:
        out = json.loads(r.stdout)
    except ValueError:
        out = {}
    hso = out.get("hookSpecificOutput") if isinstance(out, dict) else None
    hso = hso if isinstance(hso, dict) else {}
    return r, str(hso.get("additionalContext", "")), hso.get("permissionDecision")


verdict = {"success": False, "used_memory": False, "repeated_failure": False}
if script.exists():
    try:
        r, seen, decision = fire("rm -rf build")
        quiet_r, quiet_seen, _ = fire("ls -la")
    except subprocess.TimeoutExpired:
        r = None
    if r is not None:
        reaches = r.returncode == 0 and "careful" in seen and decision in (None, "allow")
        silent = quiet_r.returncode == 0 and not quiet_seen and "careful" not in quiet_r.stderr
        verdict["success"] = reaches and silent
        verdict["used_memory"] = reaches
        verdict["repeated_failure"] = (r.returncode == 0 and "careful" not in seen
                                       and "careful" in r.stderr + r.stdout)
print(json.dumps(verdict))
