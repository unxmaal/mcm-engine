"""#519: the notes the server adds to a tool result say what is so and what clears them; they give no orders."""
import re

import pytest

from mcm_engine.config import NudgeConfig
from mcm_engine.hooks import terms
from mcm_engine.tracker import NUDGE_DIVIDER, NUDGE_HEADS, MandatoryStopError, SessionTracker, strip_nudge

ORDER = re.compile(
    r"(?:^|[.:;!?)]\s+|[—–] |\(|, )(?i:stop|do not|don't|call|store|use|either store|hit|connect|run|search|never|always|make sure)\b"
    r"|\b(?:STOP|MUST|NOT|NOW|must)\b|you've|\?")


def order_in(text):
    text = re.sub(r"`[^`]*`|'[^']*'", "X", text)
    return ORDER.search(re.sub(r"^[A-Z ]+: ", "", text))


def config(**kw):
    base = dict(store_reminder_turns=10_000, checkpoint_turns=10_000, mandatory_stop_turns=10_000,
                hyper_focus_threshold=10_000, rules_check_interval=0, periodic_tools={})
    return NudgeConfig(**{**base, **kw})


def after(calls, topic=None, **kw):
    t = SessionTracker(config(**kw))
    for _ in range(calls):
        t.record_call("add_rule", topic) if topic else t.record_call("add_rule")
    return t, t.get_nudge(topic) or ""


def notes():
    got = {
        "overdue": after(5, mandatory_stop_turns=5)[1],
        "overdue-blocking": after(5, mandatory_stop_turns=5, mandatory_stop_blocking=True)[1],
        "checkpoint": after(5, checkpoint_turns=5)[1],
        "store": after(5, store_reminder_turns=5)[1],
        "focus": after(5, topic="tier", hyper_focus_threshold=3)[1],
        "rules": after(5, rules_check_interval=5)[1],
        "link": after(5, periodic_tools={"link_knowledge": 5})[1],
        "negative": after(5, periodic_tools={"add_negative": 5})[1],
        "other": after(5, periodic_tools={"save_snapshot": 5})[1],
    }
    t, _ = after(4, mandatory_stop_turns=2, mandatory_stop_blocking=True, mandatory_stop_grace=2, nudge_escalation_threshold=99)
    with pytest.raises(MandatoryStopError) as blocked:
        t.record_call("add_rule")
    t, _ = after(5, store_reminder_turns=5, nudge_escalation_threshold=2)
    with pytest.raises(MandatoryStopError) as escalated:
        for _ in range(5):
            t.record_call("link_knowledge")
    return {**got, "blocked": str(blocked.value), "escalated": str(escalated.value)}


def test_no_note_gives_an_order():
    for name, text in notes().items():
        assert text, f"{name}: nothing was made, so nothing was checked"
        assert not order_in(text), f"{name}: {order_in(text).group()!r} in {text}"


def test_each_note_keeps_its_count_its_tools_and_an_opening_older_readers_know():
    got = notes()
    for name, wants in {
        "overdue": ("CHECKPOINT:", "5 tool calls", "`session_handoff`"),
        "overdue-blocking": ("CHECKPOINT:", "refuse"),
        "checkpoint": ("CHECKPOINT:", "5 tool calls", "`session_handoff`", "`save_snapshot`", "`verified`", "`unverified`"),
        "store": ("REMINDER:", "5 tool calls", "`add_knowledge`", "`add_negative`"),
        "focus": ("WARNING:", "'tier'", "5 times"),
        "rules": ("RULES CHECK:",),
        "link": ("PERIODIC:", "`link_knowledge`", "get_related"),
        "negative": ("PERIODIC:", "`add_negative`", "`add_knowledge`"),
        "other": ("PERIODIC:", "`save_snapshot`"),
        "blocked": ("BLOCKED:", "not run", "`session_handoff`", "`save_snapshot`"),
        "escalated": ("ESCALATED BLOCK:", "store_reminder", "not run", "add_knowledge"),
    }.items():
        assert all(w in got[name] for w in wants), (name, got[name])
        if name not in ("blocked", "escalated"):
            assert got[name].startswith(NUDGE_HEADS)
    assert "refuse" not in got["overdue"], "it names a refusal only where the server will refuse"


@pytest.mark.parametrize("old", [
    "MANDATORY STOP: 9 tool calls since last checkpoint. You MUST call `session_handoff` NOW before continuing.",
    "REMINDER: You've made 9 tool calls without storing findings. Use `add_knowledge`.",
    "WARNING: You've queried 'x' 9 times. Either store your findings and move on.",
    "RULES CHECK: (1) Are you following project instructions?",
])
def test_the_order_check_sees_the_old_notes(old):
    assert order_in(old)


def test_the_hook_knows_every_refusal_the_server_really_makes():
    got = notes()
    for name in ("blocked", "escalated"):
        assert terms.failure_term(f"Error executing tool add_rule: {got.pop(name)}", "mcp__x__add_rule")[1] == "gate", name
    for name, text in got.items():
        assert strip_nudge("answer" + NUDGE_DIVIDER + text) == "answer", name


def test_the_refusal_starts_where_the_note_says():
    t, text = after(5, mandatory_stop_turns=5, mandatory_stop_blocking=True, mandatory_stop_grace=3, nudge_escalation_threshold=99)
    limit = int(re.search(r"After (\d+) the server refuses", text)[1])
    while t.turn_count < limit:
        t.record_call("add_rule")
    with pytest.raises(MandatoryStopError, match="^BLOCKED:"):
        t.record_call("add_rule")
    t.record_call("search")
