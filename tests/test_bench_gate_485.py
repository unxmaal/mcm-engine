"""#485: the hook-bench gate is the median of a command, which a loaded runner's stalled runs cannot move."""
from __future__ import annotations

from mcm_engine import hookbin

STALLED = {"post-tool-use-failure": {"runs": 40, "p50_ms": 5.9, "p95_ms": 318.5, "max_ms": 349.7},
           "pre-tool-use": {"runs": 40, "p50_ms": 6.1, "p95_ms": 9.0, "max_ms": 11.0}}
SLOW = {"pre-tool-use": {"runs": 40, "p50_ms": 306.0, "p95_ms": 312.0, "max_ms": 330.0}}


def test_a_few_stalled_runs_do_not_fail_the_gate():
    assert hookbin.over_budget(STALLED, 250) == []


def test_a_command_that_is_slow_every_time_fails_the_gate():
    assert hookbin.over_budget(SLOW, 250) == ["pre-tool-use"]


def test_the_table_still_reports_the_tail_and_marks_only_the_gated_median():
    ok = hookbin.format_bench(STALLED, 250)
    assert "318.5" in ok and "over" not in ok and "p50 under 250" in ok
    assert "over" in hookbin.format_bench(SLOW, 250)
