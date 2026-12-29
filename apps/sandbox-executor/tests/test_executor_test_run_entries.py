import os
import subprocess
from collections.abc import Callable, Iterator
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_executor.entrypoint import (
    executor_impacted_tests,
    executor_targeted_run,
    executor_test_run,
    test_failure_classify,
    test_measurement,
)
from sandbox_executor.entrypoint.executor import seams as executor_seams
from sandbox_executor.entrypoint.executor_impacted_tests import ImpactedTestSelection
from sandbox_executor.entrypoint.executor_targeted_run import TargetedSelectionInputs, measure_targeted_executor_tests
from sandbox_executor.entrypoint.executor_test_run import measure_executor_tests
from sandbox_executor.entrypoint.targeted_test_mode import NOT_MEASURED
from sandbox_executor.entrypoint.test_failure_classify import ShortSummaryRunner, run_failing_ids
from sandbox_executor.entrypoint.test_failure_loop import LoopPorts, TestFailureLoop
from sandbox_executor.entrypoint.test_failure_record import STAGE_3
from sandbox_executor.entrypoint.test_measurement import TEST_TIMEOUT_ENV, TestMeasurement, run_test_task
from sandbox_executor.last_test_run import (
    KIND_LOCAL,
    KIND_STAGE_3,
    FailedTests,
    SuiteRun,
    declared_suite_run_kind,
    forget_test_runs,
    last_failed_tests,
    ran_tests,
    record_suite_run,
)

from tests.process_helpers import ProcessResult

ALPHA = "tests/test_a.py::test_alpha"
FAILING_OUTPUT = f"E       assert 1 == 2\nFAILED {ALPHA} - assert 1 == 2\n1 failed, 2 passed in 0.1s"
PASSING_OUTPUT = "3 passed in 0.1s"
CLEAN_REPO = SimpleNamespace(run=lambda *_args, **_kwargs: ProcessResult())


class _ScriptedClock:
    def __init__(self, *readings: float) -> None:
        self.readings = list(readings)
        self.monotonic = partial(self.readings.pop, 0)


class _ScriptedSession:
    def __init__(self, *results: str | BaseException) -> None:
        self.results = list(results)

    def __call__(self, argv: list[str], *_args: object) -> subprocess.CompletedProcess[str]:
        result = self.results.pop(0)
        if isinstance(result, BaseException):
            raise result
        return subprocess.CompletedProcess(argv, 0 if result == PASSING_OUTPUT else 1, result, "")


@pytest.fixture(autouse=True)
def scripted_suite(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(executor_test_run, "peak_memory_fraction", lambda: None)
    monkeypatch.delenv(TEST_TIMEOUT_ENV, raising=False)


@pytest.fixture
def no_earlier_test_run() -> Iterator[None]:
    forget_test_runs()
    yield
    forget_test_runs()


def _full_suite(monkeypatch: pytest.MonkeyPatch, stdout: str, *clock: float) -> None:
    def scripted(workspace: str, runner: object = None, timeout: float | None = None) -> TestMeasurement:
        session = _ScriptedSession(stdout)
        return run_test_task(workspace, lambda argv, _cwd, _limit: session(argv), timeout=1)

    monkeypatch.setattr(executor_test_run, "run_test_task", scripted)
    monkeypatch.setattr(test_measurement, "time", _ScriptedClock(*clock))


def _precheck(monkeypatch: pytest.MonkeyPatch, stdout: str) -> None:
    selection = ImpactedTestSelection(("tests/test_a.py",), ("uv", "run", "pytest", "tests/test_a.py"))
    monkeypatch.setattr(executor_impacted_tests, "resolve_impacted_tests", lambda *_a: selection)
    session = _ScriptedSession(stdout)
    monkeypatch.setattr(
        executor_seams,
        "run_impacted_precheck",
        partial(executor_test_run.run_impacted_precheck, session=lambda argv, _cwd, _limit: session(argv), timeout=5),
    )


def _test_run_lines(captured: str) -> list[str]:
    return [line for line in captured.splitlines() if line.startswith("Test run:")]


def _unexpected_selection_rerun() -> tuple[TestMeasurement, str]:
    raise AssertionError("the selection must not be re-run")


def _loop_measuring(
    monkeypatch: pytest.MonkeyPatch,
    session: _ScriptedSession,
    *rerun_clock: float,
    run_selection: Callable[[], tuple[TestMeasurement, str]] = _unexpected_selection_rerun,
) -> Callable[..., dict[str, Any]]:
    monkeypatch.setattr(test_failure_classify, "time", _ScriptedClock(*rerun_clock))
    rerun = partial(run_failing_ids, cwd="/w", session=session)
    loop = TestFailureLoop(
        LoopPorts(
            run_selection=run_selection,
            rerun_ids=rerun,
            base_rerun=lambda ids: rerun(ids, {}),
            record=lambda _evidence: None,
            stage=STAGE_3,
            environment=dict,
        )
    )
    return partial(measure_executor_tests, failure_loop=lambda *_: loop)


def test_x2_a_passing_precheck_is_its_own_targeted_entry_and_the_full_pair_holds_the_suite_only(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _precheck(monkeypatch, PASSING_OUTPUT)
    _full_suite(monkeypatch, PASSING_OUTPUT, 0.0, 5.0, 100.0, 110.0)
    monkeypatch.setattr(executor_seams, "measure_executor_tests", measure_executor_tests)

    fields = executor_seams.measure_executor_tests_with_precheck(
        "/w", CLEAN_REPO, "success", fixer=None, touched_paths=["src/app.py"]
    )

    assert (fields["test_mode"], fields["test_seconds"]) == ("full", 10.0)
    assert fields["test_runs"] == [{"source": "impacted_precheck", "test_mode": "targeted", "test_seconds": 5.0}]
    out = capsys.readouterr().out
    assert [line for line in out.splitlines() if "test_seconds=5.000" in line] == [
        "Impacted-test pre-check: test_mode=targeted; test_seconds=5.000; exit code 0"
    ]
    assert _test_run_lines(out) == []


def test_c6_a_failing_precheck_is_a_targeted_row_and_starts_no_full_run(monkeypatch: pytest.MonkeyPatch) -> None:
    _precheck(monkeypatch, "1 failed in 1s")
    monkeypatch.setattr(test_measurement, "time", _ScriptedClock(0.0, 5.0))
    monkeypatch.setattr(executor_seams, "measure_executor_tests", lambda *_a, **_kw: pytest.fail("full suite ran"))

    fields = executor_seams.measure_executor_tests_with_precheck(
        "/w", CLEAN_REPO, "success", fixer=None, touched_paths=["src/app.py"]
    )

    assert (fields["test_mode"], fields["test_seconds"], fields["test_exit_code"]) == ("targeted", 5.0, 1)
    assert "test_runs" not in fields


def test_c7_a_full_first_measurement_carries_the_pair(monkeypatch: pytest.MonkeyPatch) -> None:
    _full_suite(monkeypatch, PASSING_OUTPUT, 100.0, 112.5)

    fields = measure_executor_tests("/w", CLEAN_REPO, "success")

    assert (fields["test_mode"], fields["test_seconds"]) == ("full", 12.5)
    assert "test_runs" not in fields


@pytest.mark.parametrize(
    ("measurement", "expected"),
    [
        (TestMeasurement(1.0, 3, 0, 0, 0, None, "", mode="targeted", seconds=1.25), ("targeted", 1.25)),
        (NOT_MEASURED, ("targeted", 0.0)),
    ],
)
def test_c7_a_targeted_and_a_not_measured_first_measurement_carry_the_pair(
    monkeypatch: pytest.MonkeyPatch, measurement: TestMeasurement, expected: tuple[str, float]
) -> None:
    monkeypatch.setattr(executor_targeted_run, "changed_paths_since_merge_base", lambda *_a: frozenset())
    monkeypatch.setattr(executor_targeted_run, "plan_named_tests", lambda *_a: [])
    monkeypatch.setattr(executor_targeted_run, "select_targeted_tests", lambda *_a: ["tests/test_a.py"])
    monkeypatch.setattr(executor_targeted_run, "run_targeted_selection", lambda *_a: measurement)

    fields = measure_targeted_executor_tests("/w", CLEAN_REPO, "success", inputs=TargetedSelectionInputs())

    assert (fields["test_mode"], fields["test_seconds"]) == expected


def test_c8_flaky_and_selection_reruns_are_entries_never_summed_into_the_first_run(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _full_suite(monkeypatch, FAILING_OUTPUT, 100.0, 110.0)
    passing_rerun = TestMeasurement(1.0, 3, 0, 0, 0, None, PASSING_OUTPUT, seconds=7.0)
    session = _ScriptedSession(PASSING_OUTPUT, PASSING_OUTPUT, PASSING_OUTPUT)
    measure = _loop_measuring(
        monkeypatch, session, 0.0, 1.0, 10.0, 12.0, 20.0, 22.0, run_selection=lambda: (passing_rerun, PASSING_OUTPUT)
    )

    fields = measure("/w", CLEAN_REPO, "success")

    assert fields["test_failure_status"] == "flaky_passed"
    assert (fields["test_mode"], fields["test_seconds"]) == ("full", 10.0)
    assert [(entry["source"], entry["test_mode"], entry["test_seconds"]) for entry in fields["test_runs"]] == [
        ("rerun_same_env", "targeted", 1.0),
        ("flaky_rerun", "targeted", 2.0),
        ("flaky_rerun", "targeted", 2.0),
        ("selection_rerun", "full", 7.0),
    ]
    assert len(_test_run_lines(capsys.readouterr().out)) == 4


def test_c9_c10_x3_failing_id_reruns_are_targeted_entries_outside_the_full_pair(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _full_suite(monkeypatch, FAILING_OUTPUT, 100.0, 110.0)
    session = _ScriptedSession(FAILING_OUTPUT, FAILING_OUTPUT, PASSING_OUTPUT)
    measure = _loop_measuring(monkeypatch, session, 0.0, 1.0, 10.0, 12.0, 20.0, 24.0)

    fields = measure("/w", CLEAN_REPO, "success")

    assert (fields["test_mode"], fields["test_seconds"]) == ("full", 10.0)
    assert fields["test_runs"] == [
        {"source": "rerun_same_env", "test_mode": "targeted", "test_seconds": 1.0},
        {"source": "rerun_scrubbed_env", "test_mode": "targeted", "test_seconds": 2.0},
        {"source": "rerun_base_snapshot", "test_mode": "targeted", "test_seconds": 4.0},
    ]
    assert _test_run_lines(capsys.readouterr().out) == [
        "Test run: source rerun_same_env, test_mode=targeted, test_seconds=1.000",
        "Test run: source rerun_scrubbed_env, test_mode=targeted, test_seconds=2.000",
        "Test run: source rerun_base_snapshot, test_mode=targeted, test_seconds=4.000",
    ]


def test_a_rerun_that_could_not_start_is_an_entry_with_the_seconds_of_its_attempt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _full_suite(monkeypatch, FAILING_OUTPUT, 100.0, 110.0)
    session = _ScriptedSession(OSError("uv"), OSError("uv"), OSError("uv"))
    measure = _loop_measuring(monkeypatch, session, 0.0, 0.5, 1.0, 1.5, 2.0, 2.5)

    fields = measure("/w", CLEAN_REPO, "success")

    assert [(entry["source"], entry["test_seconds"]) for entry in fields["test_runs"]] == [
        ("rerun_same_env", 0.5),
        ("rerun_scrubbed_env", 0.5),
        ("rerun_base_snapshot", 0.5),
    ]


BETA = "tests/test_b.py::test_beta"
FAILED_AND_ERRORED_OUTPUT = (
    f"FAILED {ALPHA} - assert 1 == 2\nERROR {BETA} - OSError: no disk\n1 failed, 1 error in 0.1s"
)
STAGE_3_RUN = partial(SuiteRun, KIND_STAGE_3, "no commit", "no commit")


@pytest.mark.usefixtures("no_earlier_test_run")
def test_a_failing_precheck_names_its_failed_tests_on_the_row_and_in_the_record(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _precheck(monkeypatch, FAILED_AND_ERRORED_OUTPUT)
    monkeypatch.setattr(executor_seams, "measure_executor_tests", lambda *_a, **_kw: pytest.fail("full suite ran"))

    fields = executor_seams.measure_executor_tests_with_precheck(
        str(tmp_path), CLEAN_REPO, "success", fixer=None, touched_paths=["src/app.py"]
    )

    assert fields["test_failed_names"] == {"names": [ALPHA, BETA], "omitted": 0}
    assert last_failed_tests() == FailedTests((ALPHA, BETA))
    record_suite_run(STAGE_3_RUN(True, selected_tests=("tests/test_a.py", "tests/test_b.py")))
    assert last_failed_tests() is None


@pytest.mark.usefixtures("no_earlier_test_run")
def test_a_passing_precheck_names_nothing_and_keeps_a_failure_it_did_not_run(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _precheck(monkeypatch, PASSING_OUTPUT)
    record_suite_run(STAGE_3_RUN(False, (BETA,)))

    measurement = executor_seams.run_impacted_precheck(str(tmp_path), ["src/app.py"])

    assert measurement.failed_names is None
    assert last_failed_tests() == FailedTests((BETA,))


def _targeted_run(monkeypatch: pytest.MonkeyPatch, output: str, returncode: int) -> list[str | None]:
    declared: list[str | None] = []

    def session(argv: list[str], *_args: object) -> subprocess.CompletedProcess[str]:
        declared.append(declared_suite_run_kind())
        return subprocess.CompletedProcess(argv, returncode, output, "")

    monkeypatch.setattr(executor_targeted_run, "changed_paths_since_merge_base", lambda *_a: frozenset())
    monkeypatch.setattr(executor_targeted_run, "plan_named_tests", lambda *_a: [])
    monkeypatch.setattr(executor_targeted_run, "select_targeted_tests", lambda *_a: ["tests/test_a.py"])
    monkeypatch.setattr(executor_targeted_run, "ShortSummaryRunner", partial(ShortSummaryRunner, session))
    monkeypatch.setattr(executor_targeted_run, "default_failure_loop", lambda *_a, **_kw: None)
    return declared


@pytest.mark.usefixtures("no_earlier_test_run")
def test_a_targeted_run_with_a_failed_and_an_errored_test_names_both(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    declared = _targeted_run(monkeypatch, FAILED_AND_ERRORED_OUTPUT, 1)

    fields = measure_targeted_executor_tests(str(tmp_path), CLEAN_REPO, "success", inputs=TargetedSelectionInputs())

    assert fields["test_failed_names"] == {"names": [ALPHA, BETA], "omitted": 0}
    assert (last_failed_tests(), declared) == (FailedTests((ALPHA, BETA)), [KIND_STAGE_3])


@pytest.mark.usefixtures("no_earlier_test_run")
def test_a_targeted_selection_without_a_test_is_neither_a_named_failure_nor_a_recorded_run(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _targeted_run(monkeypatch, "no tests ran in 0.1s", 5)

    fields = measure_targeted_executor_tests(str(tmp_path), CLEAN_REPO, "success", inputs=TargetedSelectionInputs())

    assert "test_failed_names" not in fields
    assert not ran_tests()


@pytest.mark.usefixtures("no_earlier_test_run")
def test_a_rerun_of_the_default_failure_loop_is_recorded_with_its_own_selection(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    session = _ScriptedSession(FAILING_OUTPUT, PASSING_OUTPUT, PASSING_OUTPUT)
    monkeypatch.setattr(test_failure_classify, "run_in_process_group", session)
    rerun_ids = executor_test_run.default_failure_loop(str(tmp_path), CLEAN_REPO).ports.rerun_ids

    assert rerun_ids((ALPHA,), os.environ).failing_ids == (ALPHA,)
    assert last_failed_tests() == FailedTests((ALPHA,))
    assert rerun_ids((ALPHA,), os.environ).passed
    assert last_failed_tests() is None

    record_suite_run(SuiteRun(KIND_LOCAL, "no commit", "no commit", False, (ALPHA, BETA)))
    assert rerun_ids((ALPHA,), os.environ).passed
    assert last_failed_tests() == FailedTests((ALPHA, BETA))
