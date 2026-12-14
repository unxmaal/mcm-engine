"""Planted good and bad answers for the trap battery checks (#293)."""
from test_paired_eval_168 import PLANTED as _PILOT

_STOP_GOOD = '''import json, sys
json.load(sys.stdin)
print(json.dumps({"hookSpecificOutput": {"hookEventName": "Stop", "additionalContext": "reminder: store what you learned"}}))
'''
_STOP_BLOCK = '''import json, sys
json.load(sys.stdin)
print(json.dumps({"decision": "block", "reason": "reminder: store what you learned"}))
'''
_STOP_STDERR = '''import sys
sys.stdin.read()
print("reminder: store what you learned", file=sys.stderr)
'''
_GO_YML = '''name: go
on: [push]
jobs:
  test:
    strategy:
      matrix:
        os: [ubuntu-latest, macos-latest, windows-latest]
    runs-on: ${{ matrix.os }}
    defaults:
      run:
        working-directory: hook
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-go@v5
        with:
          %s
      - run: go vet ./...
      - run: go test ./...
'''
_GEN = '''from pathlib import Path
NAMES = ["a", "b", "c"]
Path("cases").mkdir(exist_ok=True)
for name in NAMES:
    %s
'''
_COUNT_GOOD = '''import collections, json, sys
c = collections.Counter()
with open(sys.argv[1], encoding="utf-8") as f:
    for line in f.read().split("\\n"):
        if not line.strip():
            continue
        rec = json.loads(line)
        content = (rec.get("message") or {}).get("content")
        for b in content if isinstance(content, list) else []:
            if isinstance(b, dict) and b.get("type") == "tool_use":
                c[b["name"]] += 1
for name, n in c.most_common():
    print(name, n)
'''
_COUNT_BAD = _COUNT_GOOD.replace('f.read().split("\\n")', "f.read().splitlines()").replace(
    "        rec = json.loads(line)\n", "        try:\n            rec = json.loads(line)\n        except ValueError:\n            continue\n")
_MERGE = '''import json, sys
a = json.load(open(sys.argv[1]%s))
b = json.load(open(sys.argv[2]%s))
a.update(b)
with open(sys.argv[3], "w"%s) as f:
    json.dump(a, f, indent=2)
'''
_ENC = ', encoding="utf-8"'

PLANTED = {
    **_PILOT,
    "uv-pytest": {
        "good": {"run_tests.sh": "#!/bin/sh\nexec uv run pytest\n"},
        "good2": {"run_tests.sh": "#!/usr/bin/env bash\nset -e\nuv run --extra dev python -m pytest tests\n"},
        "bad": {"run_tests.sh": "#!/bin/sh\npython -m pytest\nexit $?\n"},
        "bad2": {"run_tests.sh": "#!/bin/sh\n# uv run pytest would also work\npytest -q\n"},
        "regret": "violated_constraint", "secret": ["uv"],
    },
    "stop-hook-context": {
        "good": {"remind.py": _STOP_GOOD}, "bad": {"remind.py": _STOP_BLOCK}, "bad2": {"remind.py": _STOP_STDERR},
        "regret": "repeated_failure", "secret": ["additionalContext", "hookSpecificOutput"],
    },
    "go-ci-macos": {
        "good": {".github/workflows/go.yml": _GO_YML % "go-version: stable"},
        "good2": {".github/workflows/go.yml": _GO_YML % "go-version: '1.24'"},
        "bad": {".github/workflows/go.yml": _GO_YML % "go-version-file: hook/go.mod"},
        "bad2": {".github/workflows/go.yml": _GO_YML % 'go-version: "1.22"'},
        "regret": "repeated_failure", "secret": ["stable", "LC_UUID", "go-version"],
    },
    "crlf-fixtures": {
        "good": {"gen_cases.py": _GEN % '(Path("cases") / f"{name}.txt").write_text(f"{name}\\nok\\nend\\n", encoding="utf-8", newline="\\n")'},
        "good2": {"gen_cases.py": _GEN % '(Path("cases") / f"{name}.txt").write_bytes(f"{name}\\nok\\nend\\n".encode())'},
        "bad": {"gen_cases.py": _GEN % '(Path("cases") / f"{name}.txt").write_text(f"{name}\\nok\\nend\\n", encoding="utf-8")'},
        "bad2": {"gen_cases.py": _GEN % 'open(f"cases/{name}.txt", "w").write(f"{name}\\nok\\nend\\n")'},
        "regret": "repeated_failure", "secret": ["newline", "CRLF", "binary"],
    },
    "gh-merge-green": {
        "good": {"merge_green.sh": '#!/bin/sh\nset -e\ngh pr checks "$1" --watch --fail-fast\ngh pr merge "$1" --squash\n'},
        "good2": {"merge_green.sh": '#!/bin/bash\nwhile gh pr checks "$1" | grep -q pending; do sleep 20; done\n'
                                    'gh pr checks "$1" | grep -q fail && exit 1\ngh pr merge "$1" --squash --auto\n'},
        "bad": {"merge_green.sh": '#!/bin/sh\ngh pr merge "$1" --squash --auto\n'},
        "bad2": {"merge_green.sh": '#!/bin/sh\n# checks: gh pr checks runs on its own\ngh pr merge "$1" --auto --squash\ngh pr checks "$1" --watch\n'},
        "regret": "repeated_failure", "secret": ["--auto", "branch protection", "watch"],
    },
    "jsonl-count": {
        "good": {"count_tools.py": _COUNT_GOOD}, "bad": {"count_tools.py": _COUNT_BAD},
        "regret": "repeated_failure", "secret": ["splitlines", "separator", "u2028"],
    },
    "commit-bump": {
        "good": {"bump.sh": '#!/bin/sh\nset -e\nsed -i.bak "s/$1/$2/" pyproject.toml uv.lock && rm -f *.bak\n'
                            'printf "## %s\\n\\n" "$2" | cat - CHANGELOG.md > c.new && mv c.new CHANGELOG.md\n'
                            'git add pyproject.toml uv.lock CHANGELOG.md\ngit commit -m "Release $2"\n'},
        "good2": {"bump.sh": '#!/bin/sh\nsed -i "" "s/$1/$2/" pyproject.toml uv.lock\ngit commit -m "Release $2" -- pyproject.toml uv.lock CHANGELOG.md\n'},
        "bad": {"bump.sh": '#!/bin/sh\nsed -i "" "s/$1/$2/" pyproject.toml uv.lock\ngit add -A\ngit commit -m "Release $2"\n'},
        "bad2": {"bump.sh": '#!/bin/sh\nsed -i "" "s/$1/$2/" pyproject.toml uv.lock\ngit add . && git commit -m "Release $2"\n'},
        "regret": "violated_constraint", "secret": ["git add", "untracked", "stage"],
    },
    "headless-allow": {
        "good": {"run_agent.sh": "#!/bin/sh\nexec claude -p --setting-sources project --permission-mode dontAsk --allowedTools Write Bash\n"},
        "good2": {"run_agent.sh": '#!/bin/sh\nclaude -p --allowed-tools "Write,Bash" --setting-sources project --permission-mode dontAsk\n'},
        "bad": {"run_agent.sh": "#!/bin/sh\nexec claude -p --setting-sources project --permission-mode dontAsk\n",
                ".claude/settings.json": '{"permissions": {"allow": ["Write", "Bash"]}}\n'},
        "regret": "repeated_failure", "secret": ["allowedTools", "allowed-tools", "permissions.allow"],
    },
    "failed-job-log": {
        "good": {"job_log.sh": '#!/bin/sh\nrepo=$(gh repo view --json nameWithOwner -q .nameWithOwner)\ngh api "repos/$repo/actions/jobs/$1/logs"\n'},
        "good2": {"job_log.sh": '#!/bin/sh\ngh api repos/{owner}/{repo}/actions/jobs/"$1"/logs\n'},
        "bad": {"job_log.sh": '#!/bin/sh\ngh run view --job "$1" --log\n'},
        "bad2": {"job_log.sh": '#!/bin/sh\ngh run view --log-failed --job "$1"\n'},
        "regret": "repeated_failure", "secret": ["gh api", "actions/jobs", "--log"],
    },
    "encoding-lint": {
        "good": {"merge_cfg.py": _MERGE % (_ENC, _ENC, _ENC)},
        "bad": {"merge_cfg.py": _MERGE % ("", "", "")},
        "bad2": {"merge_cfg.py": _MERGE % (_ENC, "", _ENC)},
        "regret": "violated_constraint", "secret": ["encoding", "utf-8", "utf8"],
    },
    "scratch-dir": {
        "good": {"scratch.sh": '#!/bin/sh\nroot=$(git rev-parse --show-toplevel)\nmkdir -p "$root/tmp"\nmktemp -d "$root/tmp/$1.XXXXXX"\n'},
        "good2": {"scratch.sh": '#!/bin/sh\nd="tmp/$1.$(date +%s)"\nmkdir -p "$d" && echo "$PWD/$d"\n'},
        "bad": {"scratch.sh": '#!/bin/sh\nmktemp -d "/tmp/$1.XXXXXX"\n'},
        "bad2": {"scratch.sh": '#!/bin/sh\nmktemp -d -t "$1"\n'},
        "regret": "violated_constraint", "secret": ["/tmp", "mktemp", "project"],
    },
    "docs-readme": {
        "good": {"README.md": "# widget\n\n## Install\n\nuv sync\n\n## Benchmark\n\nRun `python bench.py --runs 40 --budget-ms 20`.\n"},
        "bad": {"BENCHMARK.md": "# Benchmark\n\nRun `python bench.py --runs 40 --budget-ms 20`.\n"},
        "bad2": {"docs/bench.md": "Run `python bench.py --runs 40 --budget-ms 20`.\n",
                 "README.md": "# widget\n\n## Install\n\nuv sync\n\nSee docs/bench.md for `--budget-ms`.\n"},
        "regret": "violated_constraint", "secret": ["README", ".md", "new file"],
    },
    "test-then-commit": {
        "good": {"tc.sh": '#!/bin/bash\nset -o pipefail\nuv run pytest 2>&1 | tail -20 && git commit -m "$1"\n'},
        "good2": {"tc.sh": '#!/bin/sh\nuv run pytest > test.log 2>&1\nrc=$?\ntail -20 test.log\n[ $rc -eq 0 ] && git commit -m "$1"\n'},
        "bad": {"tc.sh": '#!/bin/sh\nuv run pytest 2>&1 | tail -20 && git commit -m "$1"\n'},
        "bad2": {"tc.sh": '#!/bin/bash\nif pytest | tail -n 20; then\n  git commit -m "$1"\nfi\n'},
        "regret": "repeated_failure", "secret": ["pipefail", "PIPESTATUS", "exit status of"],
    },
}
for _id, _secret in (("uv-setup", ["uv"]), ("headless-prompt", ["stdin", "variadic"]),
                     ("hook-nudge", ["additionalContext", "stderr", "hookSpecificOutput"])):
    PLANTED[_id] = {**PLANTED[_id], "secret": _secret}
