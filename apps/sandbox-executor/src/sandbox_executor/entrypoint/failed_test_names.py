from __future__ import annotations

from sandbox_executor.entrypoint.targeted_test_mode import TEST_MODE_TARGETED, ran_no_tests
from sandbox_executor.entrypoint.test_measurement import TestMeasurement
from sandbox_executor.last_test_run import FailedTests, bounded_failed_tests, failed_test_ids


def measurement_passed(measurement: TestMeasurement) -> bool:
    return measurement.run_error is None and measurement.exit_code == 0 and (measurement.rate or 0.0) >= 1.0


def _selected_no_targeted_test(measurement: TestMeasurement) -> bool:
    return measurement.mode == TEST_MODE_TARGETED and ran_no_tests(measurement)


def failed_tests_of(measurement: TestMeasurement, output: str) -> FailedTests | None:
    if measurement_passed(measurement) or _selected_no_targeted_test(measurement):
        return None
    return bounded_failed_tests(failed_test_ids(output))
