from __future__ import annotations

import dataclasses
import itertools
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_executor.flow import run_review_loop
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.review import iteration_attribution
from sandbox_executor.flow.review.iteration_attribution import (
    _attributed_iteration,
    _AttributedIterationTimer,
    _format_iteration_attribution,
    _IterationPhaseSeconds,
    _reviewer_ensemble_phase,
)
from sandbox_executor.flow.review.resolver_timing import _log_resolver_pass_timing

from tests.review_fakes import FakeEnsemble, objecting_reviewer
from tests.test_review_dispatch import EXEC_TARGET
from tests.test_review_loop import _ensemble_ctx, _LoopStubs

_ATTRIBUTION = re.compile(
    r"\[Review Loop\] Iteration (\d+) took (\d+\.\d)s: model API (.+), host CPU (.+), tests (.+), "
    r"unattributed (\d+\.\d)s$"
)


class _ScriptedClock:
    def __init__(self, *readings: float) -> None:
        self._readings = list(readings)
        self.reads = 0

    def __call__(self) -> float:
        self.reads += 1
        return self._readings.pop(0)


def _never_read_clock() -> float:
    raise AssertionError("the clock must not be read")


def _runtime(*clock_readings: float) -> SimpleNamespace:
    clock = _ScriptedClock(*clock_readings)
    return SimpleNamespace(context=FlowContext(), clock=clock, iteration_budget_seconds=7200.0)


def _attribution_lines(context: FlowContext) -> list[str]:
    return [match.group(0) for match in _attributions(context)]


def _attributions(context: FlowContext) -> list[re.Match[str]]:
    return [match for line in context.logs if (match := _ATTRIBUTION.search(line))]


def test_fully_measured_iteration_sums_each_category_and_leaves_the_remainder_unattributed() -> None:
    phases = _IterationPhaseSeconds(
        reviewer_ensemble=300.0,
        resolver_container=612.3,
        resolver_guards_and_push=4.1,
        local_tests=45.5,
        ci_wait=480.0,
    )

    line = _format_iteration_attribution(3, 1500.0, phases)

    assert line == (
        "[Review Loop] Iteration 3 took 1500.0s: model API 912.3s, host CPU 4.1s, tests 525.5s, unattributed 58.1s"
    )


def test_partly_measured_iteration_names_the_unmeasured_phases_and_never_counts_them() -> None:
    phases = _IterationPhaseSeconds(reviewer_ensemble=300.0, ci_wait=480.0)

    line = _format_iteration_attribution(2, 900.0, phases)

    assert line == (
        "[Review Loop] Iteration 2 took 900.0s: model API 300.0s (resolver container not measured), "
        "host CPU not measured, tests 480.0s (local tests not measured), unattributed 120.0s"
    )


def test_iteration_with_nothing_measured_is_wholly_unattributed() -> None:
    line = _format_iteration_attribution(1, 42.0, _IterationPhaseSeconds())

    assert line == (
        "[Review Loop] Iteration 1 took 42.0s: model API not measured, host CPU not measured, "
        "tests not measured, unattributed 42.0s"
    )


def test_over_attributed_iteration_clamps_the_remainder_at_zero() -> None:
    phases = _IterationPhaseSeconds(reviewer_ensemble=100.0, resolver_container=500.0, resolver_guards_and_push=20.0)

    line = _format_iteration_attribution(4, 300.0, phases)

    assert line.endswith("model API 600.0s, host CPU 20.0s, tests not measured, unattributed 0.0s")


def test_measured_zero_seconds_read_as_zero_and_not_as_unmeasured() -> None:
    phases = _IterationPhaseSeconds(resolver_guards_and_push=0.0, ci_wait=0.0)

    line = _format_iteration_attribution(1, 10.0, phases)

    assert line.endswith(
        "model API not measured, host CPU 0.0s, tests 0.0s (local tests not measured), unattributed 10.0s"
    )


def test_category_with_every_phase_unmeasured_but_one_names_each_unmeasured_phase() -> None:
    line = _format_iteration_attribution(1, 50.0, _IterationPhaseSeconds(resolver_container=20.0, local_tests=5.0))

    assert line.endswith(
        "model API 20.0s (reviewer ensemble not measured), host CPU not measured, "
        "tests 5.0s (CI wait not measured), unattributed 25.0s"
    )


def test_iteration_timer_reports_no_ci_wait_before_any_credit() -> None:
    timer = _AttributedIterationTimer("review", 7200.0, _ScriptedClock(100.0))

    assert timer.ci_wait_seconds is None


def test_iteration_timer_reads_a_zero_credit_as_a_measured_zero_ci_wait() -> None:
    timer = _AttributedIterationTimer("review", 7200.0, _ScriptedClock(100.0))

    timer.credit(0.0)

    assert timer.ci_wait_seconds == 0.0


def test_iteration_timer_accumulates_credits_as_ci_wait_and_keeps_them_in_the_wall_seconds() -> None:
    clock = _ScriptedClock(100.0, 130.0, 150.0, 160.0)
    timer = _AttributedIterationTimer("review", 7200.0, clock)

    timer.credit(30.0)
    timer.credit(20.0)
    timer.credit(-5.0)

    assert timer.ci_wait_seconds == pytest.approx(50.0)
    assert timer.elapsed() == pytest.approx(10.0)
    assert 160.0 - timer.iteration_started == pytest.approx(60.0)
    assert clock.reads == 4


def test_iteration_timer_wall_seconds_never_go_negative() -> None:
    rt = _runtime(100.0, 90.0)

    with _attributed_iteration(rt, 1):
        pass

    [attribution] = _attributions(rt.context)
    assert attribution.group(2) == "0.0"


def test_reviewer_phase_outside_an_iteration_never_reads_the_clock() -> None:
    context = FlowContext()

    with _reviewer_ensemble_phase(context, _never_read_clock):
        pass

    assert not hasattr(context, iteration_attribution._ITERATION_RECORD_ATTR)


def test_reviewer_phase_seconds_land_in_the_iteration_line() -> None:
    rt = _runtime(10.0, 12.0, 52.0, 70.0)

    with _attributed_iteration(rt, 1), _reviewer_ensemble_phase(rt.context, rt.clock):
        pass

    assert _attribution_lines(rt.context) == [
        "[Review Loop] Iteration 1 took 60.0s: model API 40.0s (resolver container not measured), "
        "host CPU not measured, tests not measured, unattributed 20.0s"
    ]


def test_two_reviewer_phases_in_one_iteration_add_up() -> None:
    rt = _runtime(0.0, 1.0, 11.0, 20.0, 25.0, 30.0)

    with _attributed_iteration(rt, 1):
        with _reviewer_ensemble_phase(rt.context, rt.clock):
            pass
        with _reviewer_ensemble_phase(rt.context, rt.clock):
            pass

    [line] = _attribution_lines(rt.context)
    assert "took 30.0s: model API 15.0s (resolver container not measured)" in line
    assert line.endswith("unattributed 15.0s")


def test_reviewer_phase_that_raises_still_counts_its_seconds() -> None:
    rt = _runtime(0.0, 5.0, 25.0, 30.0)

    with (
        pytest.raises(RuntimeError, match="reviewer crashed"),
        _attributed_iteration(rt, 2),
        _reviewer_ensemble_phase(rt.context, rt.clock),
    ):
        raise RuntimeError("reviewer crashed")

    [line] = _attribution_lines(rt.context)
    assert "Iteration 2 took 30.0s: model API 20.0s (resolver container not measured)" in line


def test_iteration_scope_logs_one_line_on_normal_exit_and_drops_its_record() -> None:
    rt = _runtime(100.0, 130.0)

    with _attributed_iteration(rt, 5) as timer:
        assert hasattr(rt.context, iteration_attribution._ITERATION_RECORD_ATTR)
        assert timer.stage == "review" and timer.budget_seconds == 7200.0

    assert _attribution_lines(rt.context) == [
        "[Review Loop] Iteration 5 took 30.0s: model API not measured, host CPU not measured, "
        "tests not measured, unattributed 30.0s"
    ]
    assert not hasattr(rt.context, iteration_attribution._ITERATION_RECORD_ATTR)
    assert rt.clock.reads == 2


def test_iteration_scope_logs_one_line_when_the_body_raises_and_lets_the_error_through() -> None:
    rt = _runtime(0.0, 8.0)

    with pytest.raises(ValueError, match="iteration failed"), _attributed_iteration(rt, 1):
        raise ValueError("iteration failed")

    assert len(_attribution_lines(rt.context)) == 1
    assert not hasattr(rt.context, iteration_attribution._ITERATION_RECORD_ATTR)


def test_iteration_scope_ignores_resolver_seconds_logged_before_it_started() -> None:
    rt = _runtime(0.0, 8.0)
    _log_resolver_pass_timing(rt.context, 0, 0.0, 5.0, clock=lambda: 6.0)

    with _attributed_iteration(rt, 1):
        pass

    [line] = _attribution_lines(rt.context)
    assert "model API not measured, host CPU not measured" in line


def test_iteration_scope_counts_resolver_passes_logged_inside_it() -> None:
    rt = _runtime(0.0, 100.0)
    streaming_worker_context = dataclasses.replace(rt.context, skip_push=True)

    with _attributed_iteration(rt, 3):
        _log_resolver_pass_timing(rt.context, 3, 10.0, 40.0, clock=lambda: 42.0)
        _log_resolver_pass_timing(streaming_worker_context, 3, 50.0, 70.0, clock=lambda: 73.0)

    [line] = _attribution_lines(rt.context)
    assert line.endswith(
        "took 100.0s: model API 50.0s (reviewer ensemble not measured), host CPU 5.0s, "
        "tests not measured, unattributed 45.0s"
    )


def test_iteration_scope_leaves_no_resolver_seconds_for_the_next_iteration() -> None:
    rt = _runtime(0.0, 100.0, 100.0, 150.0)

    with _attributed_iteration(rt, 1):
        _log_resolver_pass_timing(rt.context, 1, 10.0, 40.0, clock=lambda: 42.0)
    with _attributed_iteration(rt, 2):
        pass

    first, second = _attribution_lines(rt.context)
    assert "model API 30.0s" in first
    assert "model API not measured, host CPU not measured" in second


def test_a_rate_limit_wait_closing_after_the_ci_credit_is_reported_once_and_never_as_ci_wait() -> None:
    now = [0.0]
    rt = SimpleNamespace(context=FlowContext(), clock=lambda: now[0], iteration_budget_seconds=7200.0)

    with _attributed_iteration(rt, 1) as timer:
        now[0] = 100.0
        rate_limit_wait = timer.crediting_rate_limit_wait()
        rate_limit_wait.__enter__()
        now[0] = 160.0
        timer.credit(160.0 - 40.0)
        now[0] = 200.0
        rate_limit_wait.__exit__(None, None, None)
        now[0] = 230.0

    assert timer.rate_limit_wait_seconds == pytest.approx(100.0)
    assert timer.ci_wait_seconds == pytest.approx(60.0)
    assert timer.elapsed() == pytest.approx(70.0)
    [line] = _attribution_lines(rt.context)
    assert "tests 60.0s (local tests not measured), GitHub rate-limit wait 100.0s, unattributed 70.0s" in line


def test_iteration_scope_reports_credited_ci_wait_under_tests_and_keeps_it_in_the_wall_seconds() -> None:
    rt = _runtime(0.0, 600.0, 600.0)

    with _attributed_iteration(rt, 1) as timer:
        timer.credit(480.0)

    [line] = _attribution_lines(rt.context)
    assert line.endswith(
        "took 600.0s: model API not measured, host CPU not measured, "
        "tests 480.0s (local tests not measured), unattributed 120.0s"
    )


def _unresolving_resolver(target, iteration, findings, action_ids, rejected_findings):
    return {"dispositions": [], "head_sha": target.head_sha, "pushed": False}


def _run_loop_on_a_ticking_clock(
    tmp_path: Path, ensemble: FakeEnsemble, **loop_arguments: Any
) -> tuple[dict[str, Any], FlowContext]:
    context = _ensemble_ctx(tmp_path)
    seconds = itertools.count(step=1.0)
    with _LoopStubs():
        review = run_review_loop(
            context,
            target=EXEC_TARGET,
            max_iterations=2,
            run_ensemble_fn=ensemble,
            clock=lambda: next(seconds),
            sleep=lambda _: None,
            **loop_arguments,
        )
    return review, context


def _run_two_objected_iterations(tmp_path: Path, ensemble: FakeEnsemble) -> FlowContext:
    _, context = _run_loop_on_a_ticking_clock(
        tmp_path, ensemble, ensemble_size=1, run_resolver_fn=_unresolving_resolver
    )
    return context


def _lines_containing(context: FlowContext, text: str) -> list[str]:
    return [line for line in context.logs if text in line]


def test_review_loop_logs_exactly_one_attribution_line_per_iteration(tmp_path: Path) -> None:
    ensemble = FakeEnsemble([objecting_reviewer(1)])

    context = _run_two_objected_iterations(tmp_path, ensemble)

    assert len(ensemble.calls) == 2
    assert [attribution.group(1) for attribution in _attributions(context)] == ["1", "2"]
    assert len(_lines_containing(context, " took ")) == 2


def test_review_loop_measures_the_reviewer_ensemble_and_leaves_an_injected_resolver_unmeasured(tmp_path: Path) -> None:
    context = _run_two_objected_iterations(tmp_path, FakeEnsemble([objecting_reviewer(1)]))

    first, second = _attributions(context)
    for attribution in (first, second):
        wall, model_api, host_cpu, tests, unattributed = attribution.groups()[1:]
        assert model_api == "1.0s (resolver container not measured)"
        assert host_cpu == "not measured"
        assert tests == "not measured"
        assert float(unattributed) == pytest.approx(float(wall) - 1.0)


def test_review_loop_logs_one_attribution_line_for_a_single_approved_iteration(tmp_path: Path) -> None:
    ensemble = FakeEnsemble()

    review, context = _run_loop_on_a_ticking_clock(tmp_path, ensemble, ensemble_size=3)

    assert review["consensus"]["approved"] is True
    assert len(ensemble.calls) == 1
    [attribution] = _attributions(context)
    assert attribution.group(1) == "1"
    assert attribution.group(5) == "0.0s (local tests not measured)"


def test_review_loop_keeps_its_existing_iteration_lines_next_to_the_attribution_line(tmp_path: Path) -> None:
    context = _run_two_objected_iterations(tmp_path, FakeEnsemble([objecting_reviewer(1)]))

    for iteration in (1, 2):
        assert len(_lines_containing(context, f"[Review Loop] Starting review iteration {iteration}/2 ")) == 1
        assert len(_lines_containing(context, f"[Review Loop] iteration {iteration} review: ok (")) == 1
        assert len(_lines_containing(context, f"[Review Loop] Iteration {iteration} took ")) == 1
    assert len(_lines_containing(context, "[Review Loop] Iteration budget (2) exhausted without consensus.")) == 1


def test_rate_limit_wait_gets_its_own_clause_and_leaves_the_unattributed_remainder() -> None:
    phases = _IterationPhaseSeconds(reviewer_ensemble=300.0, ci_wait=480.0, rate_limit_wait=95.0)

    line = _format_iteration_attribution(2, 900.0, phases)

    assert line.endswith("GitHub rate-limit wait 95.0s, unattributed 25.0s")
