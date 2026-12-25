from __future__ import annotations

import threading
from dataclasses import dataclass
from typing import Any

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


def failed_tests_from_record(record: dict[str, Any]) -> FailedTests:
    return FailedTests(tuple(record["names"]), record["omitted"])


# why: the host seam that runs the suite has no flow context, so the halt reads the latest run of this process.
_last_run_lock = threading.Lock()
_last_failed_tests: list[FailedTests | None] = [None]


def remember_failed_tests(failed: FailedTests | None) -> None:
    with _last_run_lock:
        _last_failed_tests[0] = failed


def last_failed_tests() -> FailedTests | None:
    with _last_run_lock:
        return _last_failed_tests[0]


def forget_test_runs() -> None:
    remember_failed_tests(None)
