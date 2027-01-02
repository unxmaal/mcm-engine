"""Tests for SessionTracker — nudge thresholds, topic frequency."""
import pytest

from mcm_engine.config import NudgeConfig
from mcm_engine.tracker import MandatoryStopError, SessionTracker


class TestSessionTracker:
    def test_initial_state(self, tracker):
        assert tracker.turn_count == 0
        assert tracker.last_store_turn == 0
        assert tracker.topic_freq == {}

    def test_record_call(self, tracker):
        tracker.record_call("search", topic="foo")
        assert tracker.turn_count == 1
        assert tracker.topic_freq["foo"] == 1

    def test_record_call_no_topic(self, tracker):
        tracker.record_call("search")
        assert tracker.turn_count == 1
        assert tracker.topic_freq == {}

    def test_record_store_resets_counter(self, tracker):
        for _ in range(5):
            tracker.record_call("search")
        tracker.record_store()
        assert tracker.last_store_turn == 5

    def test_reset_all(self, tracker):
        for _ in range(5):
            tracker.record_call("search", topic="foo")
        tracker.reset_all()
        assert tracker.turn_count == 0
        assert tracker.last_store_turn == 0
        assert tracker.topic_freq == {}

    def test_no_nudge_initially(self, tracker):
        assert tracker.get_nudge() is None

    def test_store_reminder_nudge(self, tracker):
        for _ in range(10):
            tracker.record_call("search")
        nudge = tracker.get_nudge()
        assert nudge is not None
        assert "REMINDER" in nudge

    def test_store_reminder_threshold_configurable(self):
        tracker = SessionTracker(NudgeConfig(store_reminder_turns=3))
        for _ in range(3):
            tracker.record_call("search")
        nudge = tracker.get_nudge()
        assert "REMINDER" in nudge

    def test_checkpoint_nudge(self, tracker):
        for _ in range(25):
            tracker.record_call("search")
        tracker.record_store()  # Reset store counter to isolate checkpoint
        nudge = tracker.get_nudge()
        assert nudge is not None
        assert "CHECKPOINT" in nudge

    def test_mandatory_stop_nudge(self, tracker):
        for _ in range(50):
            tracker.record_call("search")
        tracker.record_store()
        nudge = tracker.get_nudge()
        assert nudge is not None
        assert "past the limit of" in nudge

    def test_mandatory_stop_overrides_checkpoint(self, tracker):
        for _ in range(50):
            tracker.record_call("search")
        tracker.record_store()
        nudge = tracker.get_nudge()
        assert "past the limit of" in nudge
        assert nudge.count("CHECKPOINT:") == 1

    def test_hyper_focus_nudge(self, tracker):
        for _ in range(3):
            tracker.record_call("search", topic="same-thing")
        tracker.record_store()
        nudge = tracker.get_nudge(topic="same-thing")
        assert nudge is not None
        assert "WARNING" in nudge
        assert "same-thing" in nudge

    def test_hyper_focus_threshold_configurable(self):
        tracker = SessionTracker(NudgeConfig(hyper_focus_threshold=2))
        for _ in range(2):
            tracker.record_call("search", topic="topic")
        tracker.record_store()
        nudge = tracker.get_nudge(topic="topic")
        assert "WARNING" in nudge

    def test_rules_check_nudge(self):
        tracker = SessionTracker(NudgeConfig(
            rules_check_interval=5,
            store_reminder_turns=100,  # suppress store reminder
        ))
        for _ in range(5):
            tracker.record_call("search")
        tracker.record_store()
        nudge = tracker.get_nudge()
        assert nudge is not None
        assert "RULES CHECK" in nudge

    def test_rules_check_disabled_when_zero(self):
        tracker = SessionTracker(NudgeConfig(
            rules_check_interval=0,
            store_reminder_turns=100,
        ))
        for _ in range(15):
            tracker.record_call("search")
        tracker.record_store()
        nudge = tracker.get_nudge()
        assert nudge is None

    def test_plugin_nudge(self, tracker):
        def custom_nudge(t):
            return "CUSTOM: hello" if t.turn_count >= 2 else None

        tracker.register_plugin_nudge(custom_nudge)
        tracker.record_call("a")
        tracker.record_store()
        assert tracker.get_nudge() is None

        tracker.record_call("b")
        tracker.record_store()
        nudge = tracker.get_nudge()
        assert "CUSTOM: hello" in nudge

    def test_elapsed_seconds(self, tracker):
        # Just verify it returns a non-negative int
        assert tracker.elapsed_seconds() >= 0

    def test_blocking_disabled_by_default(self, tracker):
        """With default config, record_call never raises."""
        for _ in range(100):
            tracker.record_call("search")

    def test_blocking_enabled(self):
        """When mandatory_stop_blocking=True, calls past threshold raise."""
        cfg = NudgeConfig(
            mandatory_stop_turns=5,
            mandatory_stop_grace=2,
            mandatory_stop_blocking=True,
        )
        t = SessionTracker(cfg)
        # 7 calls should succeed (5 mandatory + 2 grace)
        for _ in range(7):
            t.record_call("search")
        # 8th call should raise
        with pytest.raises(MandatoryStopError):
            t.record_call("pin_item")

    def test_blocking_exempt_tools(self):
        """Exempt tools (session_handoff, save_snapshot, etc.) never block."""
        cfg = NudgeConfig(
            mandatory_stop_turns=5,
            mandatory_stop_grace=2,
            mandatory_stop_blocking=True,
        )
        t = SessionTracker(cfg)
        t.turn_count = 100
        # All exempt tools should work
        for tool in SessionTracker.EXEMPT_TOOLS:
            t.record_call(tool)

    def test_blocking_clears_after_reset(self):
        """reset_all() clears turn_count, unblocking tools."""
        cfg = NudgeConfig(
            mandatory_stop_turns=5,
            mandatory_stop_grace=2,
            mandatory_stop_blocking=True,
        )
        t = SessionTracker(cfg)
        for _ in range(7):
            t.record_call("search")
        # Blocked
        with pytest.raises(MandatoryStopError):
            t.record_call("pin_item")
        # Reset (as session_handoff does)
        t.reset_all()
        # Should work again
        t.record_call("search")
        assert t.turn_count == 1


class TestNudgeEscalation:
    """Tests for the nudge escalation system."""

    def test_no_escalation_without_nudge(self):
        """No escalation if no nudge has fired."""
        t = SessionTracker(NudgeConfig(
            store_reminder_turns=100,  # won't fire
            nudge_escalation_threshold=3,
        ))
        for _ in range(20):
            t.record_call("search")
        # Should not raise

    def test_store_reminder_escalation(self):
        """After ignoring store_reminder N times, blocks."""
        t = SessionTracker(NudgeConfig(
            store_reminder_turns=2,
            checkpoint_turns=100,
            mandatory_stop_turns=100,
            rules_check_interval=0,
            nudge_escalation_threshold=3,
        ))
        # 2 calls without store → store_reminder fires on get_nudge
        t.record_call("search")
        t.record_call("search")
        nudge = t.get_nudge()
        assert "REMINDER" in nudge
        assert "store_reminder" in t.pending_nudges

        # Ignore twice (under threshold)
        t.record_call("search")  # ignored_counts["store_reminder"] = 1
        t.get_nudge()
        t.record_call("search")  # ignored_counts["store_reminder"] = 2
        t.get_nudge()
        # 3rd ignore hits threshold → blocks on this call
        with pytest.raises(MandatoryStopError, match="ESCALATED BLOCK.*store_reminder"):
            t.record_call("pin_item")

    def test_resolving_tool_clears_escalation(self):
        """Calling a resolving tool resets the ignored count."""
        t = SessionTracker(NudgeConfig(
            store_reminder_turns=2,
            checkpoint_turns=100,
            mandatory_stop_turns=100,
            rules_check_interval=0,
            nudge_escalation_threshold=3,
        ))
        t.record_call("search")
        t.record_call("search")
        t.get_nudge()  # fires store_reminder

        # Ignore twice
        t.record_call("search")
        t.get_nudge()
        t.record_call("search")
        assert t.ignored_counts.get("store_reminder", 0) == 2

        # Resolve with add_knowledge
        t.record_call("add_knowledge")
        assert "store_reminder" not in t.pending_nudges
        assert "store_reminder" not in t.ignored_counts

    def test_rules_check_escalation(self):
        """rules_check nudge escalates when ignored."""
        t = SessionTracker(NudgeConfig(
            store_reminder_turns=100,
            checkpoint_turns=100,
            mandatory_stop_turns=100,
            rules_check_interval=5,
            nudge_escalation_threshold=2,
        ))
        # Get to turn 5 → rules_check fires
        # Use "some_tool" to avoid resolving rules_check (search resolves it)
        for _ in range(5):
            t.record_call("some_tool")
        t.record_store()
        nudge = t.get_nudge()
        assert "RULES CHECK" in nudge

        # Ignore once with a non-resolving tool
        t.record_call("some_tool")  # ignored 1
        t.get_nudge()
        # 2nd ignore hits threshold → blocks
        with pytest.raises(MandatoryStopError, match="ESCALATED BLOCK.*rules_check"):
            t.record_call("some_tool")

    def test_rules_check_resolved_by_search(self):
        """Calling 'search' resolves rules_check."""
        t = SessionTracker(NudgeConfig(
            store_reminder_turns=100,
            checkpoint_turns=100,
            mandatory_stop_turns=100,
            rules_check_interval=5,
            nudge_escalation_threshold=3,
        ))
        for _ in range(5):
            t.record_call("search")
        t.record_store()
        t.get_nudge()  # fires rules_check

        # Ignore once
        t.record_call("some_other_tool")
        assert t.ignored_counts.get("rules_check", 0) == 1

        # Resolve with search (which is in RESOLVES["rules_check"])
        t.record_call("search")
        assert "rules_check" not in t.pending_nudges

    def test_exempt_tools_not_blocked_by_escalation(self):
        """Exempt tools bypass escalation blocks even when threshold met."""
        t = SessionTracker(NudgeConfig(
            store_reminder_turns=2,
            checkpoint_turns=100,
            mandatory_stop_turns=100,
            rules_check_interval=0,
            nudge_escalation_threshold=3,
        ))
        t.record_call("search")
        t.record_call("search")
        t.get_nudge()  # fires store_reminder

        # Ignore twice (under threshold)
        t.record_call("search")  # ignored_counts = 1
        t.get_nudge()
        t.record_call("search")  # ignored_counts = 2

        # session_handoff is exempt — increments ignored but doesn't block
        t.record_call("session_handoff")  # ignored_counts = 3 but exempt
        # Non-exempt tool should now block (count >= threshold)
        with pytest.raises(MandatoryStopError, match="ESCALATED BLOCK"):
            t.record_call("pin_item")

    def test_reset_all_clears_escalation(self):
        """reset_all clears pending nudges and ignored counts."""
        t = SessionTracker(NudgeConfig(
            store_reminder_turns=2,
            nudge_escalation_threshold=3,
        ))
        t.record_call("search")
        t.record_call("search")
        t.get_nudge()
        t.record_call("search")  # ignored once

        assert len(t.pending_nudges) > 0
        assert len(t.ignored_counts) > 0

        t.reset_all()
        assert t.pending_nudges == set()
        assert t.ignored_counts == {}

    def test_multiple_nudge_types_independent(self):
        """Different nudge types track independently."""
        t = SessionTracker(NudgeConfig(
            store_reminder_turns=2,
            checkpoint_turns=100,
            mandatory_stop_turns=100,
            rules_check_interval=5,
            nudge_escalation_threshold=3,
        ))
        # Trigger store_reminder at turn 2
        t.record_call("search")
        t.record_call("search")
        t.get_nudge()
        assert "store_reminder" in t.pending_nudges

        # Resolve store_reminder with add_rule
        t.record_call("add_rule")
        t.record_store()
        assert "store_reminder" not in t.pending_nudges

        # Continue to turn 5 → rules_check fires
        t.record_call("search")
        t.record_call("search")
        t.get_nudge()
        assert "rules_check" in t.pending_nudges
        # store_reminder should NOT be pending (was resolved)
        assert "store_reminder" not in t.pending_nudges or t.ignored_counts.get("store_reminder", 0) == 0


class TestPeriodicToolNudges:
    """Per-tool deficit counters: a nudge that names one specific tool and
    can only be cleared by calling that tool."""

    def _quiet(self, **overrides):
        """A config with every aggregate nudge suppressed, so tests isolate
        the periodic machinery."""
        base = dict(
            store_reminder_turns=1000,
            checkpoint_turns=1000,
            mandatory_stop_turns=1000,
            rules_check_interval=0,
        )
        base.update(overrides)
        return NudgeConfig(**base)

    def test_default_config_enables_link_and_negative(self):
        cfg = NudgeConfig()
        assert "link_knowledge" in cfg.periodic_tools
        assert "add_negative" in cfg.periodic_tools

    def test_counter_initialised_from_config(self):
        t = SessionTracker(self._quiet(periodic_tools={"link_knowledge": 3}))
        assert t.calls_since == {"link_knowledge": 0}

    def test_periodic_nudge_fires_for_specific_tool(self):
        t = SessionTracker(self._quiet(periodic_tools={"link_knowledge": 3}))
        for _ in range(3):
            t.record_call("search")
        nudge = t.get_nudge()
        assert nudge is not None
        assert "PERIODIC" in nudge
        assert "link_knowledge" in nudge

    def test_no_nudge_before_threshold(self):
        t = SessionTracker(self._quiet(periodic_tools={"link_knowledge": 5}))
        for _ in range(4):
            t.record_call("search")
        assert t.get_nudge() is None

    def test_calling_tool_resets_its_counter(self):
        t = SessionTracker(self._quiet(periodic_tools={"link_knowledge": 3}))
        for _ in range(3):
            t.record_call("search")
        assert "PERIODIC" in t.get_nudge()
        t.record_call("link_knowledge")
        assert t.calls_since["link_knowledge"] == 0
        assert t.get_nudge() is None

    def test_each_tool_counts_independently(self):
        t = SessionTracker(self._quiet(
            periodic_tools={"link_knowledge": 3, "add_negative": 100},
        ))
        for _ in range(3):
            t.record_call("search")
        nudge = t.get_nudge()
        assert "link_knowledge" in nudge
        assert "add_negative" not in nudge

    def test_periodic_escalates_to_block(self):
        # advisory_periodic_tools=[] keeps this a test of the escalation
        # MECHANISM — link_knowledge is advisory by default now (#47).
        t = SessionTracker(self._quiet(
            periodic_tools={"link_knowledge": 3},
            advisory_periodic_tools=[],
            nudge_escalation_threshold=2,
        ))
        for _ in range(3):
            t.record_call("search")
        assert "PERIODIC" in t.get_nudge()  # fires, now pending
        t.record_call("search")  # ignored = 1
        t.get_nudge()
        # 2nd ignore hits threshold → block, naming the specific tool
        with pytest.raises(MandatoryStopError, match="ESCALATED BLOCK.*link_knowledge"):
            t.record_call("pin_item")

    def test_calling_tool_clears_escalation(self):
        t = SessionTracker(self._quiet(
            periodic_tools={"link_knowledge": 3},
            nudge_escalation_threshold=2,
        ))
        for _ in range(3):
            t.record_call("search")
        t.get_nudge()
        t.record_call("search")  # ignored = 1
        t.record_call("link_knowledge")  # resolves
        assert "periodic:link_knowledge" not in t.pending_nudges
        assert "periodic:link_knowledge" not in t.ignored_counts
        assert t.calls_since["link_knowledge"] == 0

    def test_called_this_session_tracked(self):
        t = SessionTracker(self._quiet(periodic_tools={"link_knowledge": 3}))
        t.record_call("search")
        t.record_call("link_knowledge")
        assert "search" in t.called_this_session
        assert "link_knowledge" in t.called_this_session

    def test_reset_all_clears_periodic_state(self):
        t = SessionTracker(self._quiet(periodic_tools={"link_knowledge": 3}))
        for _ in range(5):
            t.record_call("search")
        t.reset_all()
        assert all(v == 0 for v in t.calls_since.values())
        assert t.called_this_session == set()


class TestAdvisoryPeriodicTools:
    """Some periodic tools (add_negative) should nudge but never hard-block —
    forcing them manufactures junk entries when nothing actually failed."""

    def _quiet(self, **overrides):
        base = dict(
            store_reminder_turns=1000,
            checkpoint_turns=1000,
            mandatory_stop_turns=1000,
            rules_check_interval=0,
        )
        base.update(overrides)
        return NudgeConfig(**base)

    def test_default_marks_add_negative_advisory(self):
        cfg = NudgeConfig()
        assert "add_negative" in cfg.advisory_periodic_tools

    def test_advisory_tool_nudges_but_never_blocks(self):
        t = SessionTracker(self._quiet(
            periodic_tools={"add_negative": 3},
            advisory_periodic_tools=["add_negative"],
            nudge_escalation_threshold=2,
        ))
        for _ in range(3):
            t.record_call("search")
        assert "PERIODIC" in t.get_nudge()  # the nudge still fires
        # Ignore it well past the escalation threshold — must NOT raise.
        for _ in range(10):
            t.record_call("search")
            t.get_nudge()

    def test_non_advisory_periodic_tool_still_escalates(self):
        t = SessionTracker(self._quiet(
            periodic_tools={"link_knowledge": 3},
            advisory_periodic_tools=["add_negative"],
            nudge_escalation_threshold=2,
        ))
        for _ in range(3):
            t.record_call("search")
        t.get_nudge()
        t.record_call("search")
        t.get_nudge()
        with pytest.raises(MandatoryStopError, match="link_knowledge"):
            t.record_call("pin_item")

    def test_default_marks_link_knowledge_advisory(self):
        """Issue #47: forcing link_knowledge manufactures junk edges (blind
        guesses) just like forcing add_negative manufactures junk negatives, so
        it must nudge but never escalate to a hard block."""
        cfg = NudgeConfig()
        assert "link_knowledge" in cfg.advisory_periodic_tools

    def test_link_knowledge_never_deadlocks_by_default(self):
        """Regression for the #47 deadlock: with the real default advisory list,
        an ignored link_knowledge nudge fires but never blocks — otherwise you'd
        be forced to call link_knowledge while search (needed to find ids) is
        itself blocked."""
        t = SessionTracker(self._quiet(
            periodic_tools={"link_knowledge": 3},
            nudge_escalation_threshold=2,
        ))  # advisory_periodic_tools left at the real default
        for _ in range(3):
            t.record_call("search")
        assert "PERIODIC" in t.get_nudge()  # the nudge still fires
        for _ in range(10):
            t.record_call("search")  # ignoring it well past threshold must NOT raise
            t.get_nudge()


class TestRepeatNudgeSuppression:
    """c5 Phase 2: a nudge type is shown once per trigger cycle, then suppressed
    until resolved and re-triggered. Escalation and first-surface are unaffected."""

    def _cfg(self, **kw):
        base = dict(store_reminder_turns=2, checkpoint_turns=100,
                    mandatory_stop_turns=100, rules_check_interval=0,
                    nudge_escalation_threshold=100)  # high so we test suppression, not blocks
        base.update(kw)
        return NudgeConfig(**base)

    def test_repeat_suppressed_until_resolved(self):
        t = SessionTracker(self._cfg())
        t.record_call("search")
        t.record_call("search")
        first = t.get_nudge()
        assert first and "REMINDER" in first          # first fire: shown
        t.record_call("search")                       # ignored, still pending
        assert t.get_nudge() is None                  # repeat: suppressed
        # Resolve, then re-trigger — it shows again
        t.record_call("add_knowledge")                # resolves store_reminder
        t.record_call("search")
        t.record_call("search")                       # 2 more calls w/o store
        again = t.get_nudge()
        assert again and "REMINDER" in again

    def test_flag_off_restores_repeats(self):
        t = SessionTracker(self._cfg(suppress_repeat_nudges=False))
        t.record_call("search")
        t.record_call("search")
        assert "REMINDER" in t.get_nudge()
        t.record_call("search")
        assert "REMINDER" in t.get_nudge()            # repeat still shown

    def test_instrumentation_counts_fires_and_suppressions(self):
        t = SessionTracker(self._cfg())
        t.record_call("search")
        t.record_call("search")
        t.get_nudge()                                 # fire
        t.record_call("search")
        t.get_nudge()                                 # suppressed
        t.record_call("search")
        t.get_nudge()                                 # suppressed
        assert t.nudge_fires.get("store_reminder") == 1
        assert t.nudge_suppressed.get("store_reminder") == 2

    def test_escalation_still_fires_when_repeats_suppressed(self):
        # Suppressing the repeated message must NOT weaken the ignore/escalate
        # backstop: ignores still accrue and block at threshold.
        t = SessionTracker(self._cfg(nudge_escalation_threshold=3))
        t.record_call("search")
        t.record_call("search")
        assert "REMINDER" in t.get_nudge()            # shown once
        t.record_call("search")                       # ignore 1
        assert t.get_nudge() is None                  # suppressed, but pending
        t.record_call("search")                       # ignore 2
        t.get_nudge()
        with pytest.raises(MandatoryStopError, match="ESCALATED BLOCK.*store_reminder"):
            t.record_call("pin_item")                   # ignore 3 -> block

    def test_reset_all_clears_instrumentation(self):
        t = SessionTracker(self._cfg())
        t.record_call("search")
        t.record_call("search")
        t.get_nudge()
        t.reset_all()
        assert t.nudge_fires == {} and t.nudge_suppressed == {}
