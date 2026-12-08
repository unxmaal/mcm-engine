"""Content hashing shared by the rule tools and ingest."""
from __future__ import annotations

import hashlib


def compute_content_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()
