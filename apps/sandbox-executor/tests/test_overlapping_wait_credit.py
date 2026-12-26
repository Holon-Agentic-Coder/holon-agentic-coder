from __future__ import annotations

from collections.abc import Callable
from typing import Any, NamedTuple

import pytest
from sandbox_executor import github_rate_limit_wait
from sandbox_executor.base_ci_gate import BaseCiVerdict
from sandbox_executor.budgets import StageTimer, active_stage_timer
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.github.ci_wait import CiWaitPolicy, settle_pending_ci
from sandbox_executor.flow.pipeline_base_ci import _exclude_base_ci_wait
from sandbox_executor.flow.review.ci_wait_exclusion import _excluded_iteration_ci_wait
from sandbox_executor.flow.review.iteration_attribution import _AttributedIterationTimer
from sandbox_executor.flow.stage5_ci_budget import _EXCLUDED_TOTAL_KEY, _outside_stage_budget
from sandbox_executor.github_rate_limit_wait import rate_limit_wait_bound, stopped_while_waiting

CI_WAIT_STARTS, CI_WAIT_ENDS, ITERATION_ENDS = 100.0, 400.0, 500.0
ITERATION_BUDGET_SECONDS = 1800.0


class _Timeline:
    def __init__(self) -> None:
        self.now = 0.0
        self._due: list[tuple[float, Callable[[], object]]] = []
        self.sleep: Callable[[float], None] = lambda seconds: self.advance_to(self.now + seconds)

    def __call__(self) -> float:
        return self.now

    def at(self, moment: float, fire: Callable[[], object]) -> None:
        self._due = sorted([*self._due, (moment, fire)], key=lambda due: due[0])

    def advance_to(self, moment: float) -> None:
        while self._due and self._due[0][0] <= moment:
            self.now, fire = self._due.pop(0)
            fire()
        self.now = max(self.now, moment)


def _rate_limit_wait_on_another_thread(timeline: _Timeline, timer: StageTimer, span: tuple[float, float]) -> None:
    rate_limit_wait = timer.crediting_rate_limit_wait()
    timeline.at(span[0], rate_limit_wait.__enter__)
    timeline.at(span[1], lambda: rate_limit_wait.__exit__(None, None, None))


def _review_iteration_ci_wait(timeline: _Timeline, timer: StageTimer, context: FlowContext) -> None:
    with _excluded_iteration_ci_wait(timer, timeline):
        timeline.advance_to(CI_WAIT_ENDS)


def _stage5_outside_budget_wait(timeline: _Timeline, timer: StageTimer, context: FlowContext) -> None:
    with active_stage_timer(timer):
        _outside_stage_budget(context, "final head", lambda: timeline.advance_to(CI_WAIT_ENDS), starts_total=True)


def _base_ci_wait(timeline: _Timeline, timer: StageTimer, context: FlowContext) -> None:
    timeline.advance_to(CI_WAIT_ENDS)
    waited = BaseCiVerdict(
        branch="main", head_sha="a" * 40, verdict="green", waited_seconds=CI_WAIT_ENDS - CI_WAIT_STARTS
    )
    with active_stage_timer(timer):
        _exclude_base_ci_wait(context, waited)


CI_WAIT_CALLERS = {
    "review iteration": _review_iteration_ci_wait,
    "stage 5": _stage5_outside_budget_wait,
    "base CI": _base_ci_wait,
}


class _Credited(NamedTuple):
    total: float
    rate_limit: float
    ci_wait: float
    stage5_excluded: float


CLOSED_LIST = [
    pytest.param((20.0, 80.0), _Credited(360.0, 60.0, 300.0, 300.0), id="before"),
    pytest.param((150.0, 250.0), _Credited(300.0, 100.0, 200.0, 200.0), id="inside"),
    pytest.param((420.0, 470.0), _Credited(350.0, 50.0, 300.0, 300.0), id="after"),
    pytest.param((50.0, 150.0), _Credited(350.0, 100.0, 250.0, 250.0), id="partly-over-start"),
    pytest.param((350.0, 450.0), _Credited(350.0, 100.0, 250.0, 300.0), id="partly-over-end"),
]


def _run_ci_wait_with_rate_limit_wait(
    caller: Callable[[_Timeline, StageTimer, FlowContext], None], span: tuple[float, float]
) -> tuple[_AttributedIterationTimer, FlowContext]:
    timeline, context = _Timeline(), FlowContext()
    timer = _AttributedIterationTimer("review", ITERATION_BUDGET_SECONDS, timeline)
    _rate_limit_wait_on_another_thread(timeline, timer, span)
    timeline.advance_to(CI_WAIT_STARTS)
    caller(timeline, timer, context)
    timeline.advance_to(ITERATION_ENDS)
    return timer, context


@pytest.mark.parametrize("caller", CI_WAIT_CALLERS.values(), ids=CI_WAIT_CALLERS.keys())
@pytest.mark.parametrize(("span", "expected"), CLOSED_LIST)
def test_every_second_of_a_ci_and_rate_limit_wait_is_credited_once_in_any_order(
    caller: Any, span: tuple[float, float], expected: _Credited
) -> None:
    timer, _ = _run_ci_wait_with_rate_limit_wait(caller, span)

    assert timer.credited_seconds == expected.total
    assert timer.rate_limit_wait_seconds == expected.rate_limit
    assert timer.elapsed() == ITERATION_ENDS - expected.total


@pytest.mark.parametrize(("span", "expected"), CLOSED_LIST)
def test_the_iteration_line_never_reports_rate_limit_seconds_as_ci_wait(
    span: tuple[float, float], expected: _Credited
) -> None:
    timer, _ = _run_ci_wait_with_rate_limit_wait(_review_iteration_ci_wait, span)

    assert timer.ci_wait_seconds == expected.ci_wait
    assert timer.ci_wait_seconds + timer.rate_limit_wait_seconds == expected.total


@pytest.mark.parametrize(("span", "expected"), CLOSED_LIST)
def test_stage5_excludes_only_the_seconds_its_wait_newly_credited(
    span: tuple[float, float], expected: _Credited
) -> None:
    timer, context = _run_ci_wait_with_rate_limit_wait(_stage5_outside_budget_wait, span)

    assert vars(context)[_EXCLUDED_TOTAL_KEY] == expected.stage5_excluded
    assert timer.elapsed() == ITERATION_ENDS - expected.total


@pytest.mark.parametrize("timer_kind", [StageTimer, _AttributedIterationTimer])
def test_a_bare_rate_limit_wait_is_credited_as_rate_limit_time_only(timer_kind: type[StageTimer]) -> None:
    timeline = _Timeline()
    timer = timer_kind("review", ITERATION_BUDGET_SECONDS, timeline)
    with rate_limit_wait_bound(lambda: timer.remaining_capped(3600.0), credit_timer=timer):
        timeline.advance_to(CI_WAIT_STARTS)
        assert stopped_while_waiting(CI_WAIT_ENDS - CI_WAIT_STARTS, timeline.sleep) is False
    timeline.advance_to(ITERATION_ENDS)

    assert timer.rate_limit_wait_seconds == 300.0
    assert timer.credited_seconds == 300.0
    assert timer.elapsed() == 200.0
    assert getattr(timer, "ci_wait_seconds", None) is None


def test_nested_stage_and_iteration_scopes_and_a_timer_registered_twice_are_each_credited_once() -> None:
    timeline = _Timeline()
    stage_timer = StageTimer("review", 7200.0, timeline)
    iteration_timer = _AttributedIterationTimer("review", ITERATION_BUDGET_SECONDS, timeline)
    with (
        rate_limit_wait_bound(lambda: stage_timer.remaining_capped(3600.0), credit_timer=stage_timer),
        rate_limit_wait_bound(lambda: iteration_timer.remaining_capped(3600.0), credit_timer=iteration_timer),
        rate_limit_wait_bound(lambda: iteration_timer.remaining_capped(3600.0), credit_timer=iteration_timer),
    ):
        timeline.advance_to(CI_WAIT_STARTS)
        with _excluded_iteration_ci_wait(iteration_timer, timeline):
            timeline.advance_to(150.0)
            stopped_while_waiting(100.0, timeline.sleep)
            timeline.advance_to(CI_WAIT_ENDS)
    timeline.advance_to(ITERATION_ENDS)

    assert stage_timer.rate_limit_wait_seconds == 100.0
    assert stage_timer.elapsed() == 400.0
    assert iteration_timer.rate_limit_wait_seconds == 100.0
    assert iteration_timer.ci_wait_seconds == 200.0
    assert iteration_timer.elapsed() == 200.0


def test_a_refusal_late_in_a_running_settle_wait_is_bounded_by_the_iteration_time_left() -> None:
    timeline = _Timeline()
    timer = _AttributedIterationTimer("review", ITERATION_BUDGET_SECONDS, timeline)
    policy = CiWaitPolicy(3000.0, 15.0, ceiling=15.0, clock=timeline, sleep=timeline.sleep)
    pending = {"source": "github_cli", "pending": 1, "failed": 0, "total": 1, "checks": []}
    bounds_seen: list[float] = []

    def probe() -> dict[str, Any]:
        bounds_seen.append(github_rate_limit_wait._wait_bound_seconds())
        settled = timeline.now >= 2700.0
        return {**pending, "pending": 0, "passed": 1} if settled else dict(pending)

    with rate_limit_wait_bound(lambda: timer.remaining_capped(3600.0), credit_timer=timer, credits_ci_wait=True):
        timeline.advance_to(CI_WAIT_STARTS)
        _, waited = settle_pending_ci(FlowContext(), probe, dict(pending), policy, False)
        assert waited is not None
        timer.credit(waited.waited_seconds)
        late_bound = github_rate_limit_wait._wait_bound_seconds()

    assert timeline.now >= 2700.0
    assert set(bounds_seen) == {ITERATION_BUDGET_SECONDS - CI_WAIT_STARTS}
    assert late_bound == ITERATION_BUDGET_SECONDS - CI_WAIT_STARTS
    assert timer.ci_wait_seconds == timeline.now - CI_WAIT_STARTS


def test_a_settle_wait_in_a_scope_that_never_credits_it_does_not_freeze_that_timer() -> None:
    timeline = _Timeline()
    stage_timer = StageTimer("review", 7200.0, timeline)
    policy = CiWaitPolicy(3000.0, 15.0, ceiling=15.0, clock=timeline, sleep=timeline.sleep)
    pending = {"source": "github_cli", "pending": 1, "failed": 0, "total": 1, "checks": []}
    elapsed_seen: list[float] = []

    def probe() -> dict[str, Any]:
        elapsed_seen.append(stage_timer.elapsed())
        settled = timeline.now >= 400.0
        return {**pending, "pending": 0, "passed": 1} if settled else dict(pending)

    with rate_limit_wait_bound(lambda: stage_timer.remaining_capped(3600.0), credit_timer=stage_timer):
        timeline.advance_to(CI_WAIT_STARTS)
        settle_pending_ci(FlowContext(), probe, dict(pending), policy, False)

    assert elapsed_seen == sorted(elapsed_seen)
    assert elapsed_seen[-1] > CI_WAIT_STARTS
    assert stage_timer.elapsed() == timeline.now
