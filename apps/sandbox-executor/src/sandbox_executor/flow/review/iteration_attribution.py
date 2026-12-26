from __future__ import annotations

import contextlib
import dataclasses
from collections.abc import Callable, Generator, Sequence
from typing import TYPE_CHECKING

from sandbox_executor.budgets import StageTimer
from sandbox_executor.flow.review import resolver_timing
from sandbox_executor.github_rate_limit_wait import PRIMARY_QUOTA_WINDOW_SECONDS, rate_limit_wait_bound

if TYPE_CHECKING:
    from sandbox_executor.flow.context import FlowContext
    from sandbox_executor.flow.review.loop_runtime import _LoopRuntime

_ITERATION_RECORD_ATTR = "_review_iteration_attribution"
_NOT_MEASURED = "not measured"

_LabelledPhase = tuple[str, float | None]


@dataclasses.dataclass(frozen=True)
class _IterationPhaseSeconds:
    reviewer_ensemble: float | None = None
    resolver_container: float | None = None
    resolver_guards_and_push: float | None = None
    local_tests: float | None = None
    ci_wait: float | None = None
    rate_limit_wait: float = 0.0


@dataclasses.dataclass
class _IterationRecord:
    reviewer_ensemble_seconds: float | None = None


class _AttributedIterationTimer(StageTimer):
    def __init__(self, stage: str, budget_seconds: float | None, clock: Callable[[], float]) -> None:
        super().__init__(stage, budget_seconds, clock)
        self.iteration_started = self._start
        self._ci_wait_credited = False

    def credit(self, seconds: float) -> float:
        credited = super().credit(seconds)
        self._ci_wait_credited = True
        return credited

    @property
    def ci_wait_seconds(self) -> float | None:
        if not self._ci_wait_credited:
            return None
        # why: every credit except a rate-limit wait is CI waiting excluded from the iteration budget.
        return max(0.0, self.credited_seconds - self.rate_limit_wait_seconds)


def _measured_seconds(phases: Sequence[_LabelledPhase]) -> list[float]:
    return [seconds for _, seconds in phases if seconds is not None]


def _category_text(phases: Sequence[_LabelledPhase]) -> str:
    measured = _measured_seconds(phases)
    if not measured:
        return _NOT_MEASURED
    measured_total = f"{sum(measured):.1f}s"
    unmeasured = [f"{label} {_NOT_MEASURED}" for label, seconds in phases if seconds is None]
    return f"{measured_total} ({', '.join(unmeasured)})" if unmeasured else measured_total


def _format_iteration_attribution(iteration: int, wall_seconds: float, phases: _IterationPhaseSeconds) -> str:
    model_api = (("reviewer ensemble", phases.reviewer_ensemble), ("resolver container", phases.resolver_container))
    host_cpu = (("guards and push", phases.resolver_guards_and_push),)
    tests = (("local tests", phases.local_tests), ("CI wait", phases.ci_wait))
    measured = sum(_measured_seconds((*model_api, *host_cpu, *tests))) + phases.rate_limit_wait
    unattributed = max(0.0, wall_seconds - measured)
    rate_limit = f"GitHub rate-limit wait {phases.rate_limit_wait:.1f}s, " if phases.rate_limit_wait > 0 else ""
    return (
        f"[Review Loop] Iteration {iteration} took {wall_seconds:.1f}s: "
        f"model API {_category_text(model_api)}, host CPU {_category_text(host_cpu)}, "
        f"tests {_category_text(tests)}, {rate_limit}unattributed {unattributed:.1f}s"
    )


@contextlib.contextmanager
def _reviewer_ensemble_phase(context: FlowContext, clock: Callable[[], float]) -> Generator[None]:
    record: _IterationRecord | None = getattr(context, _ITERATION_RECORD_ATTR, None)
    if record is None:
        yield
        return
    started = clock()
    try:
        yield
    finally:
        record.reviewer_ensemble_seconds = (record.reviewer_ensemble_seconds or 0.0) + max(0.0, clock() - started)


def _iteration_phases(
    context: FlowContext, record: _IterationRecord, timer: _AttributedIterationTimer
) -> _IterationPhaseSeconds:
    resolver_pass = resolver_timing._take_resolver_pass_seconds(context)
    # why: the test gate exposes no duration for its local test run, so local tests are reported as not measured.
    return _IterationPhaseSeconds(
        reviewer_ensemble=record.reviewer_ensemble_seconds,
        resolver_container=resolver_pass.container,
        resolver_guards_and_push=resolver_pass.guards_and_push,
        local_tests=None,
        ci_wait=timer.ci_wait_seconds,
        rate_limit_wait=timer.rate_limit_wait_seconds,
    )


@contextlib.contextmanager
def _attributed_iteration(rt: _LoopRuntime, iteration: int) -> Generator[_AttributedIterationTimer]:
    timer = _AttributedIterationTimer("review", rt.iteration_budget_seconds, rt.clock)
    # why: a carried pre-pass can run a resolver before iteration 1, and its seconds belong to no iteration.
    resolver_timing._take_resolver_pass_seconds(rt.context)
    record = _IterationRecord()
    setattr(rt.context, _ITERATION_RECORD_ATTR, record)
    iteration_bound = rate_limit_wait_bound(
        lambda: timer.remaining_capped(PRIMARY_QUOTA_WINDOW_SECONDS), credit_timer=timer, credits_ci_wait=True
    )
    try:
        with iteration_bound:
            yield timer
    finally:
        delattr(rt.context, _ITERATION_RECORD_ATTR)
        wall_seconds = max(0.0, rt.clock() - timer.iteration_started)
        phases = _iteration_phases(rt.context, record, timer)
        rt.context.log(_format_iteration_attribution(iteration, wall_seconds, phases))
