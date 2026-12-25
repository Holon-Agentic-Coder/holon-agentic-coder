from __future__ import annotations

from sandbox_executor.entrypoint.test_measurement import TestMeasurement
from sandbox_executor.last_test_run import FailedTests, failed_tests_in


def measurement_passed(measurement: TestMeasurement) -> bool:
    return measurement.run_error is None and measurement.exit_code == 0 and (measurement.rate or 0.0) >= 1.0


def failed_tests_of(measurement: TestMeasurement, output: str) -> FailedTests | None:
    if measurement_passed(measurement):
        return None
    return failed_tests_in(output)
