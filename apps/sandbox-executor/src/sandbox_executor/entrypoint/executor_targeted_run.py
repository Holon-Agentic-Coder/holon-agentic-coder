from __future__ import annotations

import functools
import time
from collections.abc import Sequence
from dataclasses import dataclass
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
    plan_named_tests,
    ran_no_tests,
    run_targeted_selection,
    select_targeted_tests,
)
from sandbox_executor.entrypoint.test_failure_classify import ShortSummaryRunner, changed_paths_since_merge_base
from sandbox_executor.entrypoint.test_measurement import TestMeasurement
from sandbox_executor.entrypoint.test_run_entries import mode_and_seconds, printed_test_runs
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
    rerun = functools.partial(_measured_selection, repo_dir, selection)
    first = rerun()
    # why: a selection that collects no test has no failure to diagnose, so it never enters the failure loop.
    if ran_no_tests(first[0]):
        run = mode_and_seconds(first[0])
        print(f"Test measurement: not measured ({NO_TARGETED_TESTS_REASON}); {run}; the full suite is left to CI.")
        return measurement_fields(first[0])
    # why: every re-run of the failure loop repeats this selection, so a failing targeted run never widens.
    factory = functools.partial(
        default_failure_loop, fixer=fixer, first_run_seconds=first[0].seconds or 0.0, run_selection=rerun
    )
    loop_result = _run_failure_loop(repo_dir, repo, first, factory)
    outcome, marked = loop_result if loop_result is not None else (None, [])
    measurement = outcome.measurement if outcome is not None else first[0]
    _report_measurement(measurement, started)
    extra = {**loop_fields(outcome, marked), **printed_test_runs(outcome.test_runs)} if outcome is not None else {}
    return {**measurement_fields(measurement), **extra, **failed_names_fields(measurement, first, outcome)}
