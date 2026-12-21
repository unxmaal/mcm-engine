"""Time one call through `mcm-hook mcp` beside the same call over the server's own /mcp, on loopback (#439).

uv run python scripts/adapter_latency.py [--runs N] [--tool NAME]
"""
from __future__ import annotations

import argparse
import json
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from tests.identity_support import Served  # noqa: E402
from tests.test_mcp_adapter_439 import GO, HOOK, NEVER_BLOCKED, Adapter, Direct  # noqa: E402


def _timed(call, runs: int) -> dict:
    took = []
    for _ in range(runs):
        began = time.perf_counter()
        call()
        took.append((time.perf_counter() - began) * 1000)
    took.sort()
    return {"runs": runs, "p50_ms": round(statistics.median(took), 3), "p95_ms": round(took[int(runs * 0.95) - 1], 3)}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--runs", type=int, default=300)
    ap.add_argument("--tool", default="list_rules")
    args = ap.parse_args()
    with tempfile.TemporaryDirectory() as raw:
        tmp = Path(raw)
        binary = tmp / "mcm-hook"
        subprocess.run([GO, "build", "-o", str(binary), "."], cwd=str(HOOK), check=True)
        (tmp / "s").mkdir()
        with Served(tmp / "s", tls=False, config=NEVER_BLOCKED) as up:
            url = f"http://127.0.0.1:{up.port}"
            direct, adapter = Direct(url), Adapter(binary, tmp / "host", {"MCM_SERVER_URL": url})
            direct.start()
            adapter.start()
            for _ in range(20):
                direct.tool(args.tool, {})
                adapter.tool(args.tool, {})
            out = {"tool": args.tool, "server": "one local server, plain http on loopback, SQLite, empty store",
                   "direct_mcp": _timed(lambda: direct.tool(args.tool, {}), args.runs),
                   "adapter": _timed(lambda: adapter.tool(args.tool, {}), args.runs)}
            out["added_p50_ms"] = round(out["adapter"]["p50_ms"] - out["direct_mcp"]["p50_ms"], 3)
            adapter.close()
            direct.close()
    print(json.dumps(out, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
