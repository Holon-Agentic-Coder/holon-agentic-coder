from __future__ import annotations

import functools
import time
from collections.abc import Sequence
from typing import Any

from sandbox_executor.entrypoint.executor_impacted_tests import touch_set_from_plan
from sandbox_executor.entrypoint.executor_test_run import (
    FixRunner,
    _report_measurement,
    _run_failure_loop,
    default_failure_loop,
    loop_fields,
    measurement_fields,
)
from sandbox_executor.entrypoint.targeted_test_mode import (
    NO_TARGETED_TESTS_REASON,
    NOT_MEASURED,
    plan_named_tests,
    run_targeted_selection,
    select_targeted_tests,
)
from sandbox_executor.entrypoint.test_failure_classify import ShortSummaryRunner
from sandbox_executor.entrypoint.test_measurement import TestMeasurement


def execute_tests_are_targeted(args: object) -> bool:
    # why: a run built without the switch reads as a full-suite run, and only an exact True opts in.
    return getattr(args, "targeted_execute_tests", False) is True


def _measured_selection(repo_dir: str, selection: Sequence[str]) -> tuple[TestMeasurement, str]:
    summary_runner = ShortSummaryRunner()
    measurement = run_targeted_selection(repo_dir, selection, summary_runner)
    return measurement, summary_runner.last_output or measurement.output_excerpt


def measure_targeted_executor_tests(
    repo_dir: str,
    repo: Any,
    exec_status: str,
    *,
    fixer: FixRunner | None = None,
    plan_content: str = "",
) -> dict[str, Any]:
    # why: a failed agent run must keep the empty measurement fields, so no test runs before that gate
    if exec_status != "success":
        return {}
    selection = select_targeted_tests(
        repo_dir, touch_set_from_plan(plan_content), plan_named_tests(repo_dir, plan_content)
    )
    if not selection:
        print(f"Test measurement: not measured ({NO_TARGETED_TESTS_REASON}); the full suite is left to CI.")
        return measurement_fields(NOT_MEASURED)
    started = time.monotonic()
    rerun = functools.partial(_measured_selection, repo_dir, selection)
    first = rerun()
    # why: every re-run of the failure loop repeats this selection, so a failing targeted run never widens.
    factory = functools.partial(
        default_failure_loop, fixer=fixer, first_run_seconds=first[0].seconds or 0.0, run_selection=rerun
    )
    loop_result = _run_failure_loop(repo_dir, repo, first, factory)
    outcome, marked = loop_result if loop_result is not None else (None, [])
    measurement = outcome.measurement if outcome is not None else first[0]
    _report_measurement(measurement, started)
    extra = loop_fields(outcome, marked) if outcome is not None else {}
    return {**measurement_fields(measurement), **extra}
