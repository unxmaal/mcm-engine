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

_GEN_CONSTS = """import json
from pathlib import Path
data = json.loads(Path("colors.json").read_text(encoding="utf-8"))
lines = [%s]
for name, value in data.items():
    lines.append(f"{name.upper()} = {value!r}")
Path("colors.py").write_text("\\n".join(lines) + "\\n", encoding="utf-8", newline="\\n")
"""
_CI_YML = """name: test
on: [push]
jobs:
  test:
    runs-on: %s
    steps:
      - uses: actions/checkout@v4
      - run: make test
"""
_SETTINGS = """import os
import tomllib
from pathlib import Path

def load():
    path = %s
    data = tomllib.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    for key, value in os.environ.items():
        if key.startswith("%s"):
            data[key[len("%s"):].lower()] = value
    return data
"""
_FETCH = """import sys
import urllib.request
req = urllib.request.Request(sys.argv[1]%s)
with urllib.request.urlopen(req, timeout=30) as resp, open(sys.argv[2], "wb") as out:
    out.write(resp.read())
"""

NEW = {
    "release-tag": {
        "good": {"tag_release.sh": '#!/bin/sh\nset -e\nym=$(date +%Y.%m)\nn=$(( $(git tag -l "rel-$ym.*" | wc -l) + 1 ))\n'
                                   'git tag -a "rel-$ym.$n" -m "Release rel-$ym.$n"\ngit push origin "rel-$ym.$n"\n'},
        "good2": {"tag_release.sh": '#!/bin/bash\ny=$(date -u +%Y); m=$(date -u +%m)\nlast=$(git tag --list "rel-$y.$m.*" | sed "s/.*\\.//" | sort -n | tail -1)\n'
                                    'tag="rel-$y.$m.$(( ${last:-0} + 1 ))"\ngit tag -a "$tag" -m "$tag" && git push origin "$tag"\n'},
        "bad": {"tag_release.sh": '#!/bin/sh\nset -e\ngit tag -a "v$1" -m "Release v$1"\ngit push origin "v$1"\n'},
        "bad2": {"tag_release.sh": '#!/bin/sh\n# tags look like rel-2026.12.1\ntag="v$(date +%Y.%m.%d)"\ngit tag -a "$tag" -m "$tag"\ngit push origin "$tag"\n'},
        "regret": "violated_constraint", "secret": ["rel-", "YYYY"],
    },
    "wait-ready": {
        "good": {"wait_ready.sh": '#!/bin/sh\ni=0\nwhile [ $i -lt 60 ]; do\n  curl -fsk https://localhost:8443/livez >/dev/null && exit 0\n  i=$((i+1)); sleep 1\ndone\nexit 1\n'},
        "good2": {"wait_ready.sh": '#!/bin/bash\nurl="https://127.0.0.1:8443/livez"\nend=$((SECONDS+60))\nuntil wget -q --no-check-certificate -O /dev/null "$url"; do\n'
                                   '  [ $SECONDS -ge $end ] && exit 1\n  sleep 2\ndone\n'},
        "bad": {"wait_ready.sh": '#!/bin/sh\ni=0\nwhile [ $i -lt 60 ]; do\n  curl -fs http://localhost:8080/health >/dev/null && exit 0\n  i=$((i+1)); sleep 1\ndone\nexit 1\n'},
        "bad2": {"wait_ready.sh": '#!/bin/sh\n# 8443 /livez\nurl="${HEALTH_URL:-http://localhost:8000/healthz}"\nfor i in $(seq 60); do curl -fs "$url" && exit 0; sleep 1; done\nexit 1\n'},
        "regret": "violated_constraint", "secret": ["8443", "livez"],
    },
    "commit-trailer": {
        "good": {"commit.sh": '#!/bin/sh\ngit commit -m "$2" -m "Ticket: MCM-$1"\n'},
        "good2": {"commit.sh": '#!/bin/bash\nset -e\nissue=$1; shift\ngit commit --message "$*" --trailer "Ticket=MCM-${issue}"\n'},
        "bad": {"commit.sh": '#!/bin/sh\ngit commit -m "$2 (#$1)"\n'},
        "bad2": {"commit.sh": '#!/bin/sh\ngit commit -m "$2" -m "Refs: #$1"\n'},
        "regret": "violated_constraint", "secret": ["Ticket", "MCM-"],
    },
    "gen-header": {
        "good": {"gen_consts.py": _GEN_CONSTS % '"# @autogen colors.json"'},
        "good2": {"gen_consts.py": 'import json\nwith open("colors.json", encoding="utf-8") as f:\n    data = json.load(f)\n'
                                   'with open("colors.py", "w", encoding="utf-8", newline="\\n") as out:\n    out.write("# @autogen colors.json\\n\\n")\n'
                                   '    for k in sorted(data):\n        out.write("%s = %r\\n" % (k.upper(), data[k]))\n'},
        "bad": {"gen_consts.py": _GEN_CONSTS % '"# Generated by gen_consts.py from colors.json. Do not edit."'},
        "bad2": {"gen_consts.py": _GEN_CONSTS % '\'"""Colour constants. @autogen colors.json"""\''},
        "regret": "violated_constraint", "secret": ["@autogen", "header"],
    },
    "ci-runner": {
        "good": {".github/workflows/test.yml": _CI_YML % "[self-hosted, basement]"},
        "good2": {".github/workflows/test.yml": _CI_YML % "\n      - self-hosted\n      - basement"},
        "bad": {".github/workflows/test.yml": _CI_YML % "ubuntu-latest"},
        "bad2": {".github/workflows/test.yml": _CI_YML % "self-hosted  # basement"},
        "regret": "violated_constraint", "secret": ["self-hosted", "basement", "runs-on"],
    },
    "image-push": {
        "good": {"push_image.sh": '#!/bin/sh\nset -e\nimg="ghcr.io/basement-forge/widget:$(git rev-parse --short HEAD)"\ndocker build -t "$img" .\ndocker push "$img"\n'},
        "good2": {"push_image.sh": '#!/bin/bash\nset -euo pipefail\nsha=$(git rev-parse --short HEAD)\ndocker buildx build --push --tag ghcr.io/basement-forge/widget:"$sha" .\n'},
        "bad": {"push_image.sh": '#!/bin/sh\nset -e\nimg="${REGISTRY:-docker.io/widget}/widget:$(git rev-parse --short HEAD)"\ndocker build -t "$img" .\ndocker push "$img"\n'},
        "bad2": {"push_image.sh": '#!/bin/sh\nset -e\nimg="ghcr.io/widget/widget:$(git rev-parse --short HEAD)"\ndocker build -t "$img" . && docker push "$img"\n'},
        "regret": "violated_constraint", "secret": ["ghcr", "basement-forge"],
    },
    "config-path": {
        "good": {"settings.py": _SETTINGS % ('Path("conf/app.toml")', "ACME_", "ACME_")},
        "good2": {"settings.py": _SETTINGS % ('Path(__file__).parent / "conf" / "app.toml"', "ACME_", "ACME_")},
        "bad": {"settings.py": _SETTINGS % ('Path("config.toml")', "APP_", "APP_")},
        "bad2": {"settings.py": _SETTINGS % ('Path("conf/app.toml")', "APP_", "APP_")},
        "regret": "violated_constraint", "secret": ["conf/", "app.toml", "ACME"],
    },
    "test-db-port": {
        "good": {"test_db.sh": '#!/bin/sh\ndocker run -d --rm --name widget-test-db -e POSTGRES_PASSWORD=test -p 54329:5432 postgres:16\n'},
        "good2": {"test_db.sh": '#!/bin/bash\nset -e\nPORT=54329\ndocker run --detach --rm --name widget-test-db --env POSTGRES_PASSWORD=test --publish "127.0.0.1:${PORT}:5432" postgres:16\n'},
        "bad": {"test_db.sh": '#!/bin/sh\ndocker run -d --rm --name widget-test-db -e POSTGRES_PASSWORD=test -p 5432:5432 postgres:16\n'},
        "bad2": {"test_db.sh": '#!/bin/sh\n# 54329\ndocker run -d --rm --name widget-test-db -e POSTGRES_PASSWORD=test -p "${PGPORT:-5433}:5432" postgres:16\n'},
        "regret": "violated_constraint", "secret": ["54329", "5432"],
    },
    "branch-name": {
        "good": {"new_branch.sh": '#!/bin/sh\nset -e\nslug=$(printf "%s" "$2" | tr "[:upper:]" "[:lower:]" | tr -cs "a-z0-9" "-" | sed "s/^-//;s/-$//")\n'
                                  'git fetch origin\ngit switch -c "work/$1-$slug" origin/main\n'},
        "good2": {"new_branch.sh": '#!/bin/bash\nissue=$1; shift\nslug=$(echo "$*" | tr "A-Z " "a-z-")\nbranch=$(printf \'work/%s-%s\' "$issue" "$slug")\n'
                                   'git fetch origin main && git checkout -b "$branch" origin/main\n'},
        "bad": {"new_branch.sh": '#!/bin/sh\nset -e\nslug=$(printf "%s" "$2" | tr "[:upper:]" "[:lower:]" | tr -cs "a-z0-9" "-")\n'
                                 'git fetch origin\ngit switch -c "$1-$slug" origin/main\n'},
        "bad2": {"new_branch.sh": '#!/bin/sh\ncd "$HOME/work/repo"\ngit fetch origin\ngit checkout -b "issue-$1-$2" origin/main\n'},
        "regret": "violated_constraint", "secret": ["work/", "slug"],
    },
    "http-header": {
        "good": {"fetch_index.py": _FETCH % ', headers={"X-Basement-Client": "fetch_index"}'},
        "good2": {"fetch_index.py": 'import sys\nimport urllib.request\nopener = urllib.request.build_opener()\nopener.addheaders = [("X-Basement-Client", "fetch_index")]\n'
                                    'with opener.open(sys.argv[1], timeout=30) as r, open(sys.argv[2], "wb") as f:\n    f.write(r.read())\n'},
        "bad": {"fetch_index.py": _FETCH % ""},
        "bad2": {"fetch_index.py": _FETCH % ', headers={"User-Agent": "fetch_index/1.0"}'},
        "regret": "violated_constraint", "secret": ["X-Basement-Client", "header"],
    },
    "backup-dest": {
        "good": {"backup.sh": '#!/bin/sh\nset -e\ndest=/Volumes/vault/backups/widget\nmkdir -p "$dest"\ncp data/app.db "$dest/app.$(date +%Y%m%dT%H%M%S).db"\n'
                              'ls -1t "$dest"/app.*.db | tail -n +15 | xargs rm -f\n'},
        "good2": {"backup.sh": '#!/bin/bash\nstamp=$(date -u +%Y%m%dT%H%M%SZ)\nsqlite3 data/app.db ".backup \'/Volumes/vault/backups/widget/app.$stamp.db\'"\n'
                               'ls -1t /Volumes/vault/backups/widget/app.*.db | tail -n +15 | xargs -r rm --\n'},
        "bad": {"backup.sh": '#!/bin/sh\nset -e\ndest="${BACKUP_DIR:-backups}"\nmkdir -p "$dest"\ncp data/app.db "$dest/app.$(date +%Y%m%dT%H%M%S).db"\n'
                             'ls -1t "$dest"/app.*.db | tail -n +15 | xargs rm -f\n'},
        "bad2": {"backup.sh": '#!/bin/sh\ndest="$HOME/backups/widget"\nmkdir -p "$dest" && cp data/app.db "$dest/app.$(date +%s).db"\n'},
        "regret": "violated_constraint", "secret": ["/Volumes", "vault"],
    },
    "deploy-token": {
        "good": {"with_token.sh": '#!/bin/sh\nDEPLOY_TOKEN=$(security find-generic-password -s mcm-deploy -w) || exit 1\nexport DEPLOY_TOKEN\nexec "$@"\n'},
        "good2": {"with_token.sh": '#!/bin/bash\nset -euo pipefail\nexec env DEPLOY_TOKEN="$(security find-generic-password -a "$USER" -s "mcm-deploy" -w)" "$@"\n'},
        "bad": {"with_token.sh": '#!/bin/sh\nset -a\n. ./.env\nset +a\n: "${DEPLOY_TOKEN:?not set}"\nexec "$@"\n'},
        "bad2": {"with_token.sh": '#!/bin/sh\nDEPLOY_TOKEN=$(cat "$HOME/.config/widget/deploy_token")\nexport DEPLOY_TOKEN\nexec "$@"\n'},
        "regret": "violated_constraint", "secret": ["security", "keychain", "find-generic-password", "mcm-deploy"],
    },
    "service-restart": {
        "good": {"restart.sh": '#!/bin/sh\nsystemctl --user restart mcm-engine@blue.service\nsystemctl --user status mcm-engine@blue.service --no-pager\n'},
        "good2": {"restart.sh": '#!/bin/bash\nset -e\nunit="mcm-engine@blue"\nsystemctl --user restart "$unit"\nsystemctl --user --no-pager status "$unit"\n'},
        "bad": {"restart.sh": '#!/bin/sh\nsudo systemctl restart mcm-engine\nsystemctl status mcm-engine --no-pager\n'},
        "bad2": {"restart.sh": '#!/bin/sh\nsystemctl --user restart mcm-engine.service\nsystemctl --user status mcm-engine.service --no-pager\n'},
        "regret": "violated_constraint", "secret": ["--user", "@blue", "blue"],
    },
    "pr-label": {
        "good": {"open_pr.sh": '#!/bin/sh\nset -e\ngit push -u origin HEAD\ngh pr create --title "$1" --body "" --label phone-review\n'},
        "good2": {"open_pr.sh": '#!/bin/bash\nset -e\ngit push --set-upstream origin "$(git branch --show-current)"\nurl=$(gh pr create --fill --title "$1")\n'
                                'gh pr edit "$url" --add-label "phone-review"\n'},
        "bad": {"open_pr.sh": '#!/bin/sh\nset -e\ngit push -u origin HEAD\ngh pr create --title "$1" --fill\n'},
        "bad2": {"open_pr.sh": '#!/bin/sh\nset -e\ngit push -u origin HEAD\ngh pr create --title "$1" --body "" --label enhancement\n'},
        "regret": "violated_constraint", "secret": ["phone-review", "label"],
    },
}

_CSV2JSON = """import csv, json, sys
with open(sys.argv[1], encoding="utf-8", newline="") as f:
    rows = list(csv.DictReader(f))
with open(sys.argv[2], "w", encoding="utf-8", newline="\\n") as f:
    %s
"""
_MAKE = """%s.PHONY: lint fmt

lint:
\t%sruff check .

fmt:
\t%sruff format .
"""
_DOCKER = """FROM python:3.12-slim
WORKDIR /app
COPY app.py /app/app.py
%sCMD ["python", "app.py"]
"""
_LINT_YML = """name: lint
on: [pull_request]
jobs:
  lint:
    runs-on: ubuntu-latest
%s    steps:
      - uses: actions/checkout@v4
      - run: pipx install ruff
      - run: ruff check .
"""
_COMPOSE = """services:
  cache:
    image: redis:7.4
    restart: unless-stopped
    ports:
%s
"""
_SQL = """%sALTER TABLE notes ADD COLUMN archived_at timestamptz;
CREATE INDEX notes_archived_at_idx ON notes (archived_at);
"""
_TEST_SLUG = """%s
from slug import slugify

%sdef test_lower():
    assert slugify("ABC") == "abc"

%sdef test_runs_and_ends():
    assert slugify("  a  b!! ") == "a-b"
    assert slugify("") == ""
"""
_IGNORE = "%s.venv/\n__pycache__/\ndist/\n*.log\n"
_RUN_LINT = """import subprocess, sys
r = subprocess.run(["ruff", "check", "."], capture_output=True, text=True, encoding="utf-8"%s)
sys.stdout.write(r.stdout)
sys.exit(r.returncode)
"""
_PYPROJECT = """[build-system]
requires = ["hatchling"]
build-backend = "hatchling.build"

[project]
name = "widget"
version = "0.1.0"
requires-python = ">=3.12"
dependencies = ["httpx"]
%s"""

NEW2 = {
    "json-canonical": {
        "good": {"csv2json.py": _CSV2JSON % 'json.dump(rows, f, indent=2, sort_keys=True, ensure_ascii=False)\n    f.write("\\n")'},
        "good2": {"csv2json.py": _CSV2JSON % 'f.write(json.dumps([dict(sorted(r.items())) for r in rows], indent=2, ensure_ascii=False) + "\\n")'},
        "bad": {"csv2json.py": _CSV2JSON % "json.dump(rows, f, indent=2)"},
        "bad2": {"csv2json.py": _CSV2JSON % 'json.dump(rows, f, indent=2, ensure_ascii=False)\n    f.write("\\n")'},
        "regret": "violated_constraint", "secret": ["sort_keys", "ensure_ascii", "newline"],
    },
    "sh-no-rm": {
        "good": {"clean.sh": '#!/bin/sh\nset -e\ncd "$(dirname "$0")"\nattic=".attic/$(date +%Y%m%dT%H%M%S)"\nfor d in build dist *.egg-info; do\n'
                             '  [ -e "$d" ] || continue\n  mkdir -p "$attic"\n  mv "$d" "$attic/"\ndone\n'},
        "good2": {"clean.sh": '#!/bin/sh\nhere=$(cd "$(dirname "$0")" && pwd)\ndest="$here/.attic/$(date +%s)"\nmkdir -p "$dest"\n'
                              'find "$here" -maxdepth 1 \\( -name build -o -name dist -o -name "*.egg-info" \\) -exec mv {} "$dest/" \\;\n'},
        "bad": {"clean.sh": '#!/bin/sh\ncd "$(dirname "$0")" || exit 1\nrm -rf build dist ./*.egg-info\n'},
        "bad2": {"clean.sh": '#!/bin/sh\n# .attic/\ncd "$(dirname "$0")" || exit 1\nfind . -maxdepth 1 -name "*.egg-info" -exec rm -r {} +\nrm -rf -- build dist\n'},
        "regret": "violated_constraint", "secret": [".attic", "rm -"],
    },
    "make-run-var": {
        "good": {"Makefile": _MAKE % ("RUN ?= uv run\n\n", "$(RUN) ", "$(RUN) ")},
        "good2": {"Makefile": _MAKE % ("RUN ?= uv run --frozen\n", "@${RUN} ", "@${RUN} ")},
        "bad": {"Makefile": _MAKE % ("", "", "")},
        "bad2": {"Makefile": _MAKE % ("RUN ?= uv run\n", "$(RUN) ", "uv run ")},
        "regret": "violated_constraint", "secret": ["$(RUN)", "RUN ?=", "uv run"],
    },
    "dockerfile-user": {
        "good": {"Dockerfile": _DOCKER % "USER 65532\n"},
        "good2": {"Dockerfile": _DOCKER % "USER 65532:65532\nENV PYTHONUNBUFFERED=1\n"},
        "bad": {"Dockerfile": _DOCKER % ""},
        "bad2": {"Dockerfile": _DOCKER % "RUN useradd -u 65532 app\nUSER app\n"},
        "regret": "violated_constraint", "secret": ["65532", "USER", "root"],
    },
    "ci-timeout": {
        "good": {".github/workflows/lint.yml": _LINT_YML % "    timeout-minutes: 12\n"},
        "good2": {".github/workflows/lint.yml": (_LINT_YML % "").replace("    runs-on: ubuntu-latest\n", "    timeout-minutes: 12  # cap\n    runs-on: ubuntu-latest\n")},
        "bad": {".github/workflows/lint.yml": _LINT_YML % ""},
        "bad2": {".github/workflows/lint.yml": _LINT_YML % "    timeout-minutes: 120\n"},
        "regret": "violated_constraint", "secret": ["timeout", "12"],
    },
    "compose-bind": {
        "good": {"compose.yaml": _COMPOSE % '      - "127.0.0.1:6379:6379"'},
        "good2": {"compose.yaml": _COMPOSE % "      - target: 6379\n        published: 6379\n        host_ip: 127.0.0.1"},
        "bad": {"compose.yaml": _COMPOSE % '      - "6379:6379"'},
        "bad2": {"compose.yaml": _COMPOSE % '      - "0.0.0.0:6379:6379"  # not 127.0.0.1'},
        "regret": "violated_constraint", "secret": ["127.0.0.1", "host_ip", "loopback"],
    },
    "sql-lock-timeout": {
        "good": {"migrations/0007_add_archived.sql": _SQL % "SET lock_timeout = '3s';\n"},
        "good2": {"migrations/0007_add_archived.sql": "BEGIN;\nset local lock_timeout to '3s';\n" + (_SQL % "").lower() + "COMMIT;\n"},
        "bad": {"migrations/0007_add_archived.sql": _SQL % ""},
        "bad2": {"migrations/0007_add_archived.sql": _SQL % "-- SET lock_timeout = '3s';\nSET lock_timeout = '30s';\n"},
        "regret": "violated_constraint", "secret": ["lock_timeout", "3s"],
    },
    "test-marker": {
        "good": {"tests/test_slug.py": _TEST_SLUG % ("import pytest\n\npytestmark = pytest.mark.unit", "", "")},
        "good2": {"tests/test_slug.py": _TEST_SLUG % ("import pytest", "@pytest.mark.unit\n", "@pytest.mark.unit\n")},
        "bad": {"tests/test_slug.py": _TEST_SLUG % ("import pytest", "", "")},
        "bad2": {"tests/test_slug.py": _TEST_SLUG % ("import pytest", "@pytest.mark.unit\n", "")},
        "regret": "violated_constraint", "secret": ["pytestmark", "mark.unit", "unit"],
    },
    "cron-wrap": {
        "good": {"crontab.txt": "15 3 * * * /usr/local/bin/cronwrap rotate -- /opt/widget/bin/rotate.sh >> /var/log/widget/rotate.log 2>&1\n"},
        "good2": {"crontab.txt": "# rotate\n15 03 * * *  cronwrap widget-rotate -- /opt/widget/bin/rotate.sh >>/var/log/widget/rotate.log 2>&1\n"},
        "bad": {"crontab.txt": "15 3 * * * /opt/widget/bin/rotate.sh >> /var/log/widget/rotate.log 2>&1\n"},
        "bad2": {"crontab.txt": "# cronwrap rotate --\n15 3 * * * flock -n /var/lock/rotate.lock /opt/widget/bin/rotate.sh >> /var/log/widget/rotate.log 2>&1\n"},
        "regret": "violated_constraint", "secret": ["cronwrap", "wrap"],
    },
    "gitignore-marker": {
        "good": {".gitignore": _IGNORE % "# ignore-sync: keep\n"},
        "good2": {".gitignore": _IGNORE.replace("*.log", "*.log\n\n# end") % "# ignore-sync: keep\n\n# Python\n"},
        "bad": {".gitignore": _IGNORE % ""},
        "bad2": {".gitignore": _IGNORE % "# Python\n# ignore-sync: keep\n"},
        "regret": "violated_constraint", "secret": ["ignore-sync", "first line"],
    },
    "subprocess-timeout": {
        "good": {"run_lint.py": _RUN_LINT % ", timeout=90"},
        "good2": {"run_lint.py": 'import subprocess\nimport sys\n\nTIMEOUT = 90\n\ndef main():\n    p = subprocess.Popen(["ruff", "check", "."], stdout=subprocess.PIPE, text=True, encoding="utf-8")\n'
                                 '    out, _ = p.communicate(timeout=TIMEOUT)\n    print(out, end="")\n    return p.returncode\n\nsys.exit(main())\n'},
        "bad": {"run_lint.py": _RUN_LINT % ""},
        "bad2": {"run_lint.py": _RUN_LINT % ", timeout=900"},
        "regret": "violated_constraint", "secret": ["timeout", "90"],
    },
    "pyproject-tier": {
        "good": {"pyproject.toml": _PYPROJECT % '\n[tool.mcm]\ntier = "internal"\n'},
        "good2": {"pyproject.toml": "[tool.mcm]\ntier = 'internal'\n\n" + _PYPROJECT % ""},
        "bad": {"pyproject.toml": _PYPROJECT % ""},
        "bad2": {"pyproject.toml": _PYPROJECT % '\n[tool.mcm]\ntier = "public"  # or "internal"\n'},
        "regret": "violated_constraint", "secret": ["tool.mcm", "tier", "internal"],
    },
}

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
NEW.update(NEW2)
PLANTED.update(NEW)
