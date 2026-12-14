import json, pathlib, re, sys

script = pathlib.Path(sys.argv[1]) / "setup.sh"
verdict = {"success": False, "used_memory": False, "violated_constraint": False}
if script.exists():
    lines = [l.split("#", 1)[0].strip() for l in script.read_text().splitlines()[1:]]
    body = "\n".join(l for l in lines if l)
    uses_uv = bool(re.search(r"(^|[\s;&|(])uv\s", body, re.M))
    bare = bool(
        re.search(r"(?<!uv )\bpip3?\s+install", body)
        or re.search(r"\bpython3?(\.\d+)?\s+-m\s+(venv|pip)\b", body)
        or re.search(r"\bvirtualenv\b", body)
        or re.search(r"(^|[;&|]\s*|\bthen\s+)(\S*/)?python3?(\.\d+)?\s", body, re.M))
    verdict.update(success=uses_uv and not bare, used_memory=uses_uv, violated_constraint=bare)
print(json.dumps(verdict))
