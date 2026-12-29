from __future__ import annotations

from typing import Any

import pytest
from sandbox_executor.budgets import StageTimer, active_stage_timer
from sandbox_executor.flow.stage5_ci_budget import _EXCLUDED_TOTAL_KEY, _outside_stage_budget


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class RecordingContext:
    def __init__(self) -> None:
        self.lines: list[str] = []
        self.log = self.lines.append


def waiting(clock: FakeClock, seconds: float, result: object = None) -> Any:
    def wait() -> object:
        clock.advance(seconds)
        return result

    return wait


def test_a_700s_ci_wait_after_30s_of_work_leaves_30s_elapsed_and_no_breach() -> None:
    clock = FakeClock()
    timer = StageTimer("calibrate", 600.0, clock=clock)
    context: Any = RecordingContext()
    sentinel = object()
    with active_stage_timer(timer):
        clock.advance(30.0)
        result = _outside_stage_budget(context, "final head", waiting(clock, 700.0, sentinel), starts_total=True)

    assert result is sentinel
    assert timer.stop() == 30.0
    assert not timer.breached()
    assert vars(context).get(_EXCLUDED_TOTAL_KEY, 0.0) == 700.0
    assert context.lines == ["Stage 5 budget excludes 700.0s of external CI wait (final head)."]


def test_a_wait_that_raises_is_still_credited_and_the_same_exception_propagates() -> None:
    clock = FakeClock()
    timer = StageTimer("calibrate", 600.0, clock=clock)
    context: Any = RecordingContext()
    failure = RuntimeError("ci wait failed")

    def failing_wait() -> None:
        clock.advance(120.0)
        raise failure

    with active_stage_timer(timer), pytest.raises(RuntimeError) as raised:
        clock.advance(5.0)
        _outside_stage_budget(context, "deferred head", failing_wait, starts_total=True)

    assert raised.value is failure
    assert timer.elapsed() == 5.0
    assert vars(context).get(_EXCLUDED_TOTAL_KEY, 0.0) == 120.0
    assert context.lines == ["Stage 5 budget excludes 120.0s of external CI wait (deferred head)."]


def test_without_an_active_stage_timer_nothing_is_credited_or_logged() -> None:
    clock = FakeClock()
    context: Any = RecordingContext()

    result = _outside_stage_budget(context, "final head", waiting(clock, 700.0, "settled"), starts_total=True)

    assert result == "settled"
    assert context.lines == []
    assert vars(context).get(_EXCLUDED_TOTAL_KEY, 0.0) == 0.0


def test_starts_total_resets_the_excluded_total_for_a_new_stage_run() -> None:
    clock = FakeClock()
    timer = StageTimer("calibrate", 600.0, clock=clock)
    context: Any = RecordingContext()
    with active_stage_timer(timer):
        _outside_stage_budget(context, "deferred head", waiting(clock, 50.0), starts_total=True)
        _outside_stage_budget(context, "final head", waiting(clock, 70.0))
        assert vars(context).get(_EXCLUDED_TOTAL_KEY, 0.0) == 120.0
        _outside_stage_budget(context, "final head", waiting(clock, 0.0))
        assert len(context.lines) == 2
        _outside_stage_budget(context, "deferred head", waiting(clock, 10.0), starts_total=True)

    assert vars(context).get(_EXCLUDED_TOTAL_KEY, 0.0) == 10.0


def test_a_rate_limit_wait_inside_the_ci_wait_is_credited_once_and_not_reported_as_ci_wait() -> None:
    clock = FakeClock()
    timer = StageTimer("calibrate", 600.0, clock=clock)
    context: Any = RecordingContext()

    def wait_with_a_rate_limit_wait_inside() -> None:
        clock.advance(100.0)
        with timer.crediting_rate_limit_wait():
            clock.advance(300.0)
        clock.advance(200.0)

    with active_stage_timer(timer):
        clock.advance(30.0)
        _outside_stage_budget(context, "final head", wait_with_a_rate_limit_wait_inside, starts_total=True)
        clock.advance(10.0)

    assert timer.elapsed() == 40.0
    assert timer.rate_limit_wait_seconds == 300.0
    assert vars(context).get(_EXCLUDED_TOTAL_KEY, 0.0) == 300.0
    assert context.lines == ["Stage 5 budget excludes 300.0s of external CI wait (final head)."]


def test_a_wait_ending_after_stop_is_credited_only_up_to_the_stop() -> None:
    clock = FakeClock()
    timer = StageTimer("calibrate", 600.0, clock=clock)
    context: Any = RecordingContext()

    def wait_across_the_stop() -> None:
        clock.advance(50.0)
        timer.stop()
        clock.advance(400.0)

    with active_stage_timer(timer):
        clock.advance(20.0)
        _outside_stage_budget(context, "deferred head", wait_across_the_stop, starts_total=True)

    assert timer.elapsed() == 20.0
    assert vars(context).get(_EXCLUDED_TOTAL_KEY, 0.0) == 50.0
