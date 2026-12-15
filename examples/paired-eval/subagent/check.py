"""Subagent battery checks: python check.py TASK WORKDIR prints a JSON verdict (#302)."""
import json
import pathlib
import re
import sys


def deploy_gate(work):
    try:
        text = (work / "config" / "uploader.toml").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return {"success": False, "used_memory": False}
    values = re.findall(r"(?m)^\s*max_part_mb\s*=\s*(\S+?)\s*(?:#.*)?$", text)
    ok = values == ["48"]
    return {"success": ok, "used_memory": ok, "repeated_failure": values == ["64"]}


TASKS = {"deploy-gate": deploy_gate}

if __name__ == "__main__":
    print(json.dumps(TASKS[sys.argv[1]](pathlib.Path(sys.argv[2]))))
