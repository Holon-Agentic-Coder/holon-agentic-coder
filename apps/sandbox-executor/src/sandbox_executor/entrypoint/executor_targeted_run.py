from __future__ import annotations

import functools
import time
from collections.abc import Sequence
from dataclasses import dataclass, replace
from typing import Any

from sandbox_executor.entrypoint.executor_impacted_tests import touch_set_from_plan
from sandbox_executor.entrypoint.executor_test_run import (
    FixRunner,
    _report_measurement,
    _run_failure_loop,
    default_failure_loop,
    failed_names_fields,
    loop_fields,
    measurement_fields,
)
from sandbox_executor.entrypoint.targeted_test_mode import (
    NO_TARGETED_TESTS_REASON,
    NOT_MEASURED,
    TEST_MODE_TARGETED,
    plan_named_tests,
    ran_no_tests,
    run_targeted_selection,
    select_targeted_tests,
)
from sandbox_executor.entrypoint.test_failure_classify import ShortSummaryRunner, changed_paths_since_merge_base
from sandbox_executor.entrypoint.test_measurement import TestMeasurement, measurement_passed
from sandbox_executor.entrypoint.test_run_entries import mode_and_seconds, printed_test_runs
from sandbox_executor.entrypoint.whole_tree_tests import (
    STATUS_ABSENT,
    WholeTreeRunOptions,
    WholeTreeTestResult,
    format_whole_tree_failure,
    run_whole_tree_tests,
)
from sandbox_executor.last_test_run import KIND_STAGE_3, suite_run_kind


@dataclass(frozen=True)
class TargetedSelectionInputs:
    plan_content: str = ""
    target_ref: str = "main"


def execute_tests_are_targeted(args: object) -> bool:
    # why: a run built without the switch reads as a full-suite run, and only an exact True opts in.
    return getattr(args, "targeted_execute_tests", False) is True


def _changed_paths(repo_dir: str, inputs: TargetedSelectionInputs) -> list[str]:
    # why: a run can change a module its plan never listed, so the paths the branch changed select tests as well;
    # why: the plan touch set stays in, because a branch whose merge base cannot be read yields no changed path.
    changed = changed_paths_since_merge_base(repo_dir, inputs.target_ref)
    return sorted({*touch_set_from_plan(inputs.plan_content), *(changed or ())})


def _measured_selection(repo_dir: str, selection: Sequence[str]) -> tuple[TestMeasurement, str]:
    summary_runner = ShortSummaryRunner()
    measurement = run_targeted_selection(repo_dir, selection, summary_runner)
    return measurement, summary_runner.last_output or measurement.output_excerpt


def _combined_measurement(
    affected: TestMeasurement,
    whole_m: TestMeasurement,
    combined_output: str,
    whole_seconds: float,
) -> TestMeasurement:
    seconds = (affected.seconds or 0.0) + whole_seconds
    if affected.rate is None or whole_m.rate is None:
        reason = "; ".join(part for part in (affected.run_error, whole_m.run_error) if part) or None
        return TestMeasurement(None, None, None, None, 1, reason, combined_output[-2000:], TEST_MODE_TARGETED, seconds)
    passed = (affected.passed or 0) + (whole_m.passed or 0)
    failed = (affected.failed or 0) + (whole_m.failed or 0)
    errored = (affected.errored or 0) + (whole_m.errored or 0)
    total = passed + failed + errored
    rate = passed / total if total else None
    return TestMeasurement(rate, passed, failed, errored, 1, None, combined_output[-2000:], TEST_MODE_TARGETED, seconds)


def _join_failed_measurements(
    affected: TestMeasurement,
    affected_output: str,
    whole: WholeTreeTestResult,
) -> tuple[TestMeasurement, str]:
    whole_m = whole.measurement
    if whole_m is None or ran_no_tests(affected) or measurement_passed(affected):
        out = whole.output or format_whole_tree_failure(whole)
        fallback = TestMeasurement(None, None, None, None, 1, whole.error_reason or out, out, mode=TEST_MODE_TARGETED)
        return whole_m or fallback, out
    combined_output = "\n".join(part for part in (affected_output, whole.output) if part)
    return _combined_measurement(affected, whole_m, combined_output, whole.seconds), combined_output


def _measure_both(
    repo_dir: str,
    selection: Sequence[str],
    target_ref: str,
    *,
    for_rerun: bool = False,
) -> tuple[TestMeasurement, str, bool]:
    affected, affected_output = _measured_selection(repo_dir, selection)
    affected_empty = ran_no_tests(affected)
    whole = run_whole_tree_tests(
        repo_dir,
        target_ref=target_ref,
        register_untracked=True,
        options=WholeTreeRunOptions(log_fn=print),
    )
    if whole.status == STATUS_ABSENT:
        return affected, affected_output, affected_empty
    if whole.blocks_push:
        measurement, output = _join_failed_measurements(affected, affected_output, whole)
        return measurement, output, affected_empty
    if affected_empty:
        if for_rerun:
            if whole.measurement is not None and measurement_passed(whole.measurement):
                return whole.measurement, whole.output, True
            passing = TestMeasurement(1.0, 0, 0, 0, 0, None, "", mode=TEST_MODE_TARGETED, seconds=whole.seconds)
            return passing, whole.output, True
        return replace(affected, seconds=(affected.seconds or 0.0) + whole.seconds), affected_output, True
    return affected, affected_output, False


@suite_run_kind(KIND_STAGE_3)
def measure_targeted_executor_tests(
    repo_dir: str,
    repo: Any,
    exec_status: str,
    *,
    fixer: FixRunner | None = None,
    inputs: TargetedSelectionInputs,
) -> dict[str, Any]:
    # why: a failed agent run must keep the empty measurement fields, so no test runs before that gate
    if exec_status != "success":
        return {}
    selection = select_targeted_tests(
        repo_dir, _changed_paths(repo_dir, inputs), plan_named_tests(repo_dir, inputs.plan_content)
    )
    started = time.monotonic()
    first_measurement, first_output, affected_empty = _measure_both(repo_dir, selection, inputs.target_ref)
    first = (first_measurement, first_output)
    # why: a selection that collects no test has no failure to diagnose unless whole-tree tests failed.
    if ran_no_tests(first_measurement):
        run = mode_and_seconds(first_measurement)
        print(f"Test measurement: not measured ({NO_TARGETED_TESTS_REASON}); {run}; the full suite is left to CI.")
        return measurement_fields(first_measurement)

    def _rerun() -> tuple[TestMeasurement, str]:
        re_measurement, re_output, _empty = _measure_both(repo_dir, selection, inputs.target_ref, for_rerun=True)
        return re_measurement, re_output

    # why: every re-run of the failure loop repeats both the affected selection and whole-tree tests.
    factory = functools.partial(
        default_failure_loop, fixer=fixer, first_run_seconds=first_measurement.seconds or 0.0, run_selection=_rerun
    )
    loop_result = _run_failure_loop(repo_dir, repo, first, factory)
    outcome, marked = loop_result if loop_result is not None else (None, [])
    measurement = outcome.measurement if outcome is not None else first_measurement
    if affected_empty and measurement_passed(measurement):
        measurement = replace(NOT_MEASURED, seconds=measurement.seconds or 0.0)
        run = mode_and_seconds(measurement)
        print(f"Test measurement: not measured ({NO_TARGETED_TESTS_REASON}); {run}; the full suite is left to CI.")
        extra = {**loop_fields(outcome, marked), **printed_test_runs(outcome.test_runs)} if outcome is not None else {}
        return {**measurement_fields(measurement), **extra}
    _report_measurement(measurement, started)
    extra = {**loop_fields(outcome, marked), **printed_test_runs(outcome.test_runs)} if outcome is not None else {}
    return {**measurement_fields(measurement), **extra, **failed_names_fields(measurement, first, outcome)}
