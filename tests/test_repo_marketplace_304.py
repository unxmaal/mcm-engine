"""The repository is its own plugin marketplace, pointing at the release for the version in pyproject (#304)."""
from __future__ import annotations

import json
import subprocess
import sys
import tomllib
from pathlib import Path

from mcm_engine import hookbin

REPO = Path(__file__).resolve().parents[1]
FILE = REPO / ".claude-plugin" / "marketplace.json"
VERSION = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]


def test_the_committed_file_is_what_the_generator_writes_for_this_version():
    assert FILE.read_bytes() == hookbin._json_bytes(hookbin.repo_marketplace(VERSION)), (
        "regenerate with: uv run mcm-engine hook-marketplace")


def test_each_plugin_is_the_zip_the_release_for_that_version_carries():
    market = hookbin.repo_marketplace("9.9.9")
    assert market["name"] == hookbin.MARKETPLACE and market["owner"] == {"name": hookbin.OWNER}
    assert [(e["name"], e["source"], e["version"]) for e in market["plugins"]] == [
        (hookbin.plugin_name(*t),
         {"source": "archive", "url": f"{hookbin.RELEASE_URL}/v9.9.9/{hookbin.plugin_name(*t)}.zip"},
         "9.9.9") for t in hookbin.TARGETS]
    assert all(e["description"] for e in market["plugins"])


def test_the_command_writes_the_file_and_names_it(tmp_path):
    out = tmp_path / "deep" / "marketplace.json"
    run = subprocess.run([sys.executable, "-m", "mcm_engine.cli", "hook-marketplace", "--version", "9.9.9",
                          "--out", str(out)], capture_output=True, text=True, cwd=REPO)
    assert run.returncode == 0, run.stderr
    assert run.stdout.strip() == str(out)
    assert json.loads(out.read_text(encoding="utf-8")) == hookbin.repo_marketplace("9.9.9")
