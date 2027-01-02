"""#516: hook messages state facts; the label tool knows both the old and the new openings."""
import pytest

from mcm_engine.eval import hook_outcomes as ho
from mcm_engine.hooks import session_start


@pytest.mark.parametrize("kind, text", [
    ("session_start", session_start.RESUME_DIRECTIVE),
    ("session_start", session_start.COMPACT_DIRECTIVE),
    ("session_start", "[mcm-engine] Load your working context now via the MCP: call the `session_start` tool."),
    ("gate", "[mcm-engine] No look-first MCP read yet: 8 built-in tool calls (0 edits) this session."),
    ("gate", "[mcm-engine] STOP. Project contract requires a knowledge-base search before further work."),
])
def test_old_and_new_openings_have_the_same_kind(kind, text):
    assert ho.kind_of(text) == kind


def test_the_new_count_note_is_counted_with_the_old_one():
    heads = dict(ho.GATE_SUBS)["count"]
    assert "No look-first MCP read yet:" in heads and "STOP." in heads
