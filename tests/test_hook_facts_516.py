"""#516: hook messages state facts; the label tool knows both the old and the new openings."""
import pytest

from mcm_engine.eval import hook_outcomes as ho
from mcm_engine.hooks import mcp_enforcement as me
from mcm_engine.hooks import session_start


def said(tool, calls, monkeypatch):
    """What the hook itself says at each of these calls, not a copy of it."""
    monkeypatch.setenv("MCM_COUNT_NAG", "1")
    state = {"last_reset_at": 0.0}
    return [me._decide(tool, state)[1] for _ in range(calls)]


@pytest.mark.parametrize("text", [
    session_start.RESUME_DIRECTIVE,
    session_start.COMPACT_DIRECTIVE,
    "[mcm-engine] Load your working context now via the MCP: call the `session_start` tool.",
])
def test_old_and_new_session_openings_have_the_same_kind(text):
    assert ho.kind_of(text) == "session_start"


def test_the_count_notes_the_hook_makes_are_labelled_as_the_old_ones_were(monkeypatch):
    spoken = [m for m in said("Bash", 2 * me.WARN_THRESHOLD, monkeypatch) if m]
    assert len(spoken) == 2
    heads = dict(ho.GATE_SUBS)["count"]
    for text in (*spoken, "[mcm-engine] STOP. Project contract requires a knowledge-base search before further work."):
        assert ho.kind_of(text) == "gate" and text[len(ho.TAG):].startswith(heads), text


def test_the_gap_notes_the_hook_makes_keep_their_kinds(monkeypatch):
    full, short = said("Edit", me.BLOCK_THRESHOLD + 1, monkeypatch)[-2:]
    assert (ho.kind_of(full), ho.kind_of(short)) == ("ask", "gate")
    assert short[len(ho.TAG):].startswith(dict(ho.GATE_SUBS)["gap"])
