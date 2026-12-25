from __future__ import annotations

import threading
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from sandbox_executor.entrypoint.review_failure_detail import MAX_NAMED_FAILURES, NAMES_MAX_CHARS, failed_test_ids
from sandbox_executor.entrypoint.test_measurement import TestMeasurement
from sandbox_executor.knowledge import CredentialRedactor

NO_TEST_NAME_FOUND = "no test name was found in the failing run's output"
NAME_SEPARATOR = ", "


@dataclass(frozen=True)
class FailedTests:
    names: tuple[str, ...]
    omitted: int = 0

    def log_text(self) -> str:
        if not self.names:
            return NO_TEST_NAME_FOUND
        more = f" (+{self.omitted} more)" if self.omitted else ""
        return "failed tests: " + NAME_SEPARATOR.join(self.names) + more

    def record(self) -> dict[str, Any]:
        record: dict[str, Any] = {"names": list(self.names), "omitted": self.omitted}
        if not self.names:
            record["no_test_name_found"] = True
        return record


NO_FAILED_TEST_NAMED = FailedTests(())


def bounded_failed_tests(ids: Sequence[str]) -> FailedTests:
    shown: list[str] = []
    used = 0
    for test_id in ids[:MAX_NAMED_FAILURES]:
        used += len(test_id) + len(NAME_SEPARATOR)
        if shown and used > NAMES_MAX_CHARS:
            break
        shown.append(test_id)
    return FailedTests(tuple(shown), len(ids) - len(shown))


def failed_test_names_in(output: str) -> FailedTests:
    return bounded_failed_tests(failed_test_ids(CredentialRedactor.redact_text(output)))


def run_passed(measurement: TestMeasurement) -> bool:
    return measurement.run_error is None and measurement.exit_code == 0 and measurement.rate == 1.0


def failed_tests_of(measurement: TestMeasurement, output: str) -> FailedTests | None:
    return None if run_passed(measurement) else failed_test_names_in(output)


# why: the host seam that runs the suite has no flow context, so the halt reads the latest run of this process.
_last_run_lock = threading.Lock()
_last_failed_tests: list[FailedTests | None] = [None]


def note_test_run(measurement: TestMeasurement, output: str) -> None:
    failed = failed_tests_of(measurement, output)
    with _last_run_lock:
        _last_failed_tests[0] = failed


def last_failed_tests() -> FailedTests | None:
    with _last_run_lock:
        return _last_failed_tests[0]


def forget_test_runs() -> None:
    with _last_run_lock:
        _last_failed_tests[0] = None
