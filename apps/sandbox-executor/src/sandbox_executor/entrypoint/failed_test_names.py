from __future__ import annotations

from collections.abc import Iterable, Mapping

from sandbox_executor.entrypoint import test_failure_classify
from sandbox_executor.entrypoint.base_snapshot import RerunResult
from sandbox_executor.entrypoint.failure_records import RecordRequest, SessionRun, extract_failing_ids
from sandbox_executor.entrypoint.targeted_test_mode import ran_no_tests
from sandbox_executor.entrypoint.test_measurement import (
    TestMeasurement,
    checkout_identity,
    measurement_passed,
    record_finished_run,
)
from sandbox_executor.entrypoint.uv_lock import frozen_env
from sandbox_executor.last_test_run import FailedTests, bounded_failed_tests

_MARKER_OPTION = "-m"
_MEASURED_NOTHING_EXIT_CODES = frozenset({4, 5})


def failed_tests_of(measurement: TestMeasurement, output: str) -> FailedTests | None:
    if measurement_passed(measurement) or (measurement.mode == "targeted" and ran_no_tests(measurement)):
        return None
    return bounded_failed_tests(extract_failing_ids(output))


def _selected_ids(arguments: Iterable[str]) -> tuple[str, ...]:
    kept: list[str] = []
    marker_follows = False
    for argument in arguments:
        if not marker_follows and argument != _MARKER_OPTION:
            kept.append(argument)
        marker_follows = argument == _MARKER_OPTION
    return tuple(kept)


def run_failing_ids(
    failing_ids: tuple[str, ...],
    env: Mapping[str, str],
    cwd: str,
    session: SessionRun | None = None,
    *,
    records: RecordRequest | None = None,
) -> RerunResult:
    checkout = checkout_identity(cwd)
    rerun = test_failure_classify.run_failing_ids(
        failing_ids, env, cwd, session or test_failure_classify.run_in_process_group, records=records
    )
    measured_nothing = not rerun.ran or (not rerun.failing_ids and rerun.exit_code in _MEASURED_NOTHING_EXIT_CODES)
    # why: a pass in a cleaned environment still blocks as an environment failure, so it must not clear the names.
    passed_elsewhere = rerun.passed and env.get("HOME") != frozen_env(cwd=cwd).get("HOME")
    if not measured_nothing and not passed_elsewhere:
        record_finished_run(checkout, rerun.passed, rerun.output, _selected_ids(failing_ids), rerun.records)
    return rerun
