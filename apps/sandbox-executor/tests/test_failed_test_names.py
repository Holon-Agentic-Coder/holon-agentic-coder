from __future__ import annotations

import subprocess
from collections.abc import Iterator
from types import SimpleNamespace

import pytest
from sandbox_executor.entrypoint import executor_test_run
from sandbox_executor.entrypoint.executor_test_run import measure_executor_tests
from sandbox_executor.entrypoint.failed_test_names import bounded_failed_tests, failed_tests_of
from sandbox_executor.entrypoint.review_failure_detail import MAX_NAMED_FAILURES, NAMES_MAX_CHARS
from sandbox_executor.entrypoint.test_failure_classify import ShortSummaryRunner
from sandbox_executor.entrypoint.test_failure_loop import LoopOutcome, measure_selection
from sandbox_executor.entrypoint.test_measurement import TestMeasurement, run_test_task
from sandbox_executor.last_test_run import (
    NO_TEST_NAME_FOUND,
    FailedTests,
    forget_test_runs,
    last_failed_tests,
)

from tests.process_helpers import ProcessResult

SECRET = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"


@pytest.fixture(autouse=True)
def no_earlier_test_run() -> Iterator[None]:
    forget_test_runs()
    yield
    forget_test_runs()


def _measurement(exit_code: int, rate: float | None, run_error: str | None = None) -> TestMeasurement:
    return TestMeasurement(rate, None, None, None, exit_code, run_error, "")


def failed_test_names_in(output: str) -> FailedTests:
    failed = failed_tests_of(_measurement(1, 0.5), output)
    assert failed is not None
    return failed


def _measured_by_the_seam(workspace: str, returncode: int, stdout: str) -> None:
    def test_process(argv, cwd, timeout, env=None) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(argv, returncode, stdout=stdout, stderr="")

    measure_selection(workspace, ShortSummaryRunner(test_process))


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


def test_a_passing_run_names_nothing() -> None:
    assert failed_tests_of(_measurement(0, 1.0), _failing_output(1)) is None


def test_the_measurement_seam_records_a_failing_run_and_a_later_passing_run_clears_it(tmp_path) -> None:
    _measured_by_the_seam(str(tmp_path), 1, _failing_output(1))
    assert last_failed_tests() == FailedTests(("tests/test_a.py::test_0",), 0)

    _measured_by_the_seam(str(tmp_path), 0, "4 passed in 0.1s")

    assert last_failed_tests() is None


def test_forgetting_test_runs_clears_the_record(tmp_path) -> None:
    _measured_by_the_seam(str(tmp_path), 1, _failing_output(3))

    forget_test_runs()

    assert last_failed_tests() is None


class _CleanRepo:
    def run(self, *_args: object, **_kwargs: object) -> ProcessResult:
        return ProcessResult(stdout="")


def _executor_run(monkeypatch: pytest.MonkeyPatch, stdout: str, returncode: int) -> None:
    def fake_test_task(workspace: str, runner: object = None, timeout: float | None = None) -> TestMeasurement:
        def test_process(argv: list[str], cwd: str, limit: float) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(argv, returncode, stdout=stdout, stderr="")

        return run_test_task(workspace, test_process, timeout=1)

    monkeypatch.setattr(executor_test_run, "run_test_task", fake_test_task)
    monkeypatch.setattr(executor_test_run, "peak_memory_fraction", lambda: None)


def _loop_naming(*failing_ids: str) -> SimpleNamespace:
    return SimpleNamespace(
        run=lambda measurement, output: LoopOutcome("blocked", measurement, failing_ids=tuple(failing_ids))
    )


def test_the_executor_row_names_the_failed_tests_of_a_run_the_loop_did_not_take(monkeypatch) -> None:
    _executor_run(monkeypatch, _failing_output(MAX_NAMED_FAILURES + 1), 1)

    row = measure_executor_tests("/w", _CleanRepo(), "success", failure_loop=lambda *_: None)

    assert row["test_failed_names"]["omitted"] == 1
    assert row["test_failed_names"]["names"][0] == "tests/test_a.py::test_0"


def test_the_executor_row_names_the_failing_ids_of_the_failure_loop_redacted(monkeypatch) -> None:
    _executor_run(monkeypatch, _failing_output(1), 1)

    row = measure_executor_tests(
        "/w", _CleanRepo(), "success", failure_loop=lambda *_: _loop_naming(f"t.py::x[{SECRET}]")
    )

    assert len(row["test_failed_names"]["names"]) == 1
    assert SECRET not in str(row)


def test_the_executor_row_of_a_timed_out_run_says_no_test_name_was_found(monkeypatch) -> None:
    _executor_run(monkeypatch, "Killed", 124)

    row = measure_executor_tests("/w", _CleanRepo(), "success", failure_loop=lambda *_: None)

    assert row["test_failed_names"] == {"names": [], "omitted": 0, "no_test_name_found": True}


def test_the_executor_row_of_a_passing_run_names_no_test(monkeypatch) -> None:
    _executor_run(monkeypatch, "5 passed in 1s", 0)

    assert "test_failed_names" not in measure_executor_tests("/w", _CleanRepo(), "success")
