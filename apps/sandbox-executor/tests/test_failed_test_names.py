from __future__ import annotations

from collections.abc import Iterator

import pytest
from sandbox_executor.entrypoint.failed_test_names import (
    NO_TEST_NAME_FOUND,
    FailedTests,
    bounded_failed_tests,
    failed_test_names_in,
    failed_tests_of,
    forget_test_runs,
    last_failed_tests,
    note_test_run,
)
from sandbox_executor.entrypoint.review_failure_detail import MAX_NAMED_FAILURES, NAMES_MAX_CHARS
from sandbox_executor.entrypoint.test_measurement import TestMeasurement

SECRET = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"


@pytest.fixture(autouse=True)
def no_earlier_test_run() -> Iterator[None]:
    forget_test_runs()
    yield
    forget_test_runs()


def _measurement(exit_code: int, rate: float | None, run_error: str | None = None) -> TestMeasurement:
    return TestMeasurement(rate, None, None, None, exit_code, run_error, "")


def _failing_output(count: int) -> str:
    failures = [f"FAILED tests/test_a.py::test_{n} - AssertionError" for n in range(count)]
    return "\n".join(["=== short test summary info ===", *failures, f"{count} failed, 3 passed in 0.5s"])


def test_xdist_failed_and_error_lines_are_named() -> None:
    output = "\n".join(
        [
            "[gw0] FAILED tests/test_a.py::test_x - AssertionError",
            "ERROR tests/test_b.py::test_y - RuntimeError",
            "1 failed, 1 error, 3 passed in 0.5s",
        ]
    )

    failed = failed_test_names_in(output)

    assert failed == FailedTests(("tests/test_a.py::test_x", "tests/test_b.py::test_y"), 0)
    assert failed.log_text() == "failed tests: tests/test_a.py::test_x, tests/test_b.py::test_y"


def test_names_beyond_the_count_bound_are_counted_as_more() -> None:
    failed = failed_test_names_in(_failing_output(MAX_NAMED_FAILURES + 2))

    assert len(failed.names) == MAX_NAMED_FAILURES
    assert failed.omitted == 2
    assert failed.log_text().endswith(" (+2 more)")
    assert failed.record() == {"names": list(failed.names), "omitted": 2}


def test_names_beyond_the_character_bound_are_counted_as_more() -> None:
    long_ids = [f"tests/test_a.py::test_{n}_{'x' * 200}" for n in range(5)]

    failed = bounded_failed_tests(long_ids)

    assert sum(len(name) + 2 for name in failed.names) <= NAMES_MAX_CHARS
    assert len(failed.names) + failed.omitted == len(long_ids)
    assert failed.omitted > 0


def test_a_token_in_a_test_id_is_redacted() -> None:
    failed = failed_test_names_in(f"FAILED tests/test_a.py::test_x[{SECRET}] - AssertionError\n1 failed in 0.1s")

    assert failed.names
    assert SECRET not in failed.log_text()
    assert SECRET not in str(failed.record())


def test_a_failing_run_naming_no_test_says_so() -> None:
    failed = failed_tests_of(_measurement(124, None, "timed out"), "Killed\n")

    assert failed is not None
    assert failed.log_text() == NO_TEST_NAME_FOUND
    assert failed.record() == {"names": [], "omitted": 0, "no_test_name_found": True}


def test_a_passing_run_names_nothing_and_clears_an_earlier_failure() -> None:
    note_test_run(_measurement(1, 0.5), _failing_output(1))
    assert last_failed_tests() == FailedTests(("tests/test_a.py::test_0",), 0)

    note_test_run(_measurement(0, 1.0), "4 passed in 0.1s")

    assert failed_tests_of(_measurement(0, 1.0), _failing_output(1)) is None
    assert last_failed_tests() is None


def test_forgetting_test_runs_clears_the_record() -> None:
    note_test_run(_measurement(1, 0.5), _failing_output(3))

    forget_test_runs()

    assert last_failed_tests() is None
