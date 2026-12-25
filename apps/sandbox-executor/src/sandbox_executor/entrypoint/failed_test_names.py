from __future__ import annotations

from collections.abc import Sequence

from sandbox_executor.entrypoint.review_failure_detail import MAX_NAMED_FAILURES, NAMES_MAX_CHARS, failed_test_ids
from sandbox_executor.entrypoint.test_measurement import TestMeasurement
from sandbox_executor.knowledge import CredentialRedactor
from sandbox_executor.last_test_run import NAME_SEPARATOR, FailedTests, remember_failed_tests


def bounded_failed_tests(ids: Sequence[str]) -> FailedTests:
    shown: list[str] = []
    used = 0
    for test_id in ids[:MAX_NAMED_FAILURES]:
        used += len(test_id) + len(NAME_SEPARATOR)
        if shown and used > NAMES_MAX_CHARS:
            break
        shown.append(test_id)
    return FailedTests(tuple(shown), len(ids) - len(shown))


def redacted_failed_tests(ids: Sequence[str]) -> FailedTests:
    return bounded_failed_tests([CredentialRedactor.redact_text(test_id) for test_id in ids])


def failed_test_names_in(output: str) -> FailedTests:
    return bounded_failed_tests(failed_test_ids(CredentialRedactor.redact_text(output)))


def measurement_passed(measurement: TestMeasurement) -> bool:
    return measurement.run_error is None and measurement.exit_code == 0 and (measurement.rate or 0.0) >= 1.0


def failed_tests_of(measurement: TestMeasurement, output: str) -> FailedTests | None:
    return None if measurement_passed(measurement) else failed_test_names_in(output)


def note_test_run(measurement: TestMeasurement, output: str) -> None:
    remember_failed_tests(failed_tests_of(measurement, output))
