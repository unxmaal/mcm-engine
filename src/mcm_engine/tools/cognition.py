"""cognition_candidates: the read-only scan for unprompted observations (#301)."""
from __future__ import annotations

import json

from mcp.server.fastmcp import FastMCP

from .. import cognition
from ..principal import get_transport_principal
from ..wiring import coerce_context


def register_cognition_tools(mcp: FastMCP, ctx_or_db, project_name: str = "") -> None:
    """Register cognition_candidates. It takes no tracker: a scan is not a session step."""
    storage = coerce_context(ctx_or_db).storage

    @mcp.tool()
    def cognition_candidates(
        workspace: str = "",
        project: str = "",
        watched: list[str] | None = None,
        producers: list[str] | None = None,
        cursor: str = "",
        seed: int = 0,
        limit: int = 8,
    ) -> str:
        """Observations chosen from lifecycle, handoff and graph evidence, never from the current task. Read-only and counter-neutral, JSON: {"version", "policy", "candidates", "producers", "cursor"}. watched: typed refs like "rule#12"; producers: any of changed_basis, conflicting_evidence, pending_intention, exploration."""
        try:
            doc = cognition.scan_store(
                storage, workspace=workspace, project=project or project_name,
                principal=get_transport_principal(), watched=watched or [],
                producers=producers, cursor=cursor, seed=seed, limit=limit)
        except Exception:
            doc = {"version": cognition.PROTOCOL_VERSION, "policy": cognition.POLICY.version,
                   "error": "store_unavailable"}
        return json.dumps(doc, ensure_ascii=False)
