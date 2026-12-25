import dataclasses
import subprocess
from functools import partial
from types import SimpleNamespace

import pytest
from sandbox_executor.entrypoint import (
    executor_impacted_tests,
    executor_targeted_run,
    executor_test_run,
    test_measurement,
)
from sandbox_executor.entrypoint.executor import seams as executor_seams
from sandbox_executor.entrypoint.executor_impacted_tests import ImpactedTestSelection
from sandbox_executor.entrypoint.executor_targeted_run import TargetedSelectionInputs, measure_targeted_executor_tests
from sandbox_executor.entrypoint.executor_test_run import (
    measure_executor_tests,
    measurement_fields,
    run_impacted_precheck,
)
from sandbox_executor.entrypoint.targeted_test_mode import NO_TARGETED_TESTS_REASON, NOT_MEASURED
from sandbox_executor.entrypoint.test_failure_classify import RerunResult
from sandbox_executor.entrypoint.test_failure_loop import LoopOutcome, LoopPorts, TestFailureLoop
from sandbox_executor.entrypoint.test_failure_record import STAGE_3
from sandbox_executor.entrypoint.test_measurement import TEST_TIMEOUT_ENV, TestMeasurement, run_test_task

from tests.process_helpers import ProcessResult

SUITE_BUDGET_KEYS = {
    "test_duration_seconds",
    "test_timeout_seconds",
    "test_duration_fraction_of_timeout",
    "test_duration_over_budget",
}


@pytest.fixture(autouse=True)
def unread_cgroup_peak(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(executor_test_run, "peak_memory_fraction", lambda: None)
    monkeypatch.delenv(TEST_TIMEOUT_ENV, raising=False)
    # why: a steady clock makes the recorded test seconds of two scripted runs equal.
    monkeypatch.setattr(test_measurement, "time", SimpleNamespace(monotonic=lambda: 0.0))


CLEAN_REPO = SimpleNamespace(run=lambda *_args, **_kwargs: ProcessResult())


class _ScriptedClock:
    def __init__(self, *readings: float) -> None:
        self.readings = list(readings)
        self.monotonic = partial(self.readings.pop, 0)


def _install_clock(monkeypatch, *readings: float) -> _ScriptedClock:
    clock = _ScriptedClock(*readings)
    monkeypatch.setattr(executor_test_run, "time", clock)
    return clock


def _script_test_run(monkeypatch, stdout: str, returncode: int, raises: BaseException | None = None) -> None:
    def scripted(workspace, runner=None, timeout=None):
        def run(argv, cwd, limit):
            if raises:
                raise raises
            return subprocess.CompletedProcess(argv, returncode, stdout=stdout, stderr="")

        return run_test_task(workspace, run, timeout=1)

    monkeypatch.setattr(executor_test_run, "run_test_task", scripted)


class _LoopSpendingClockTime:
    def __init__(self, clock: _ScriptedClock) -> None:
        self.clock = clock

    def run(self, measurement, output):
        self.clock.monotonic()
        return LoopOutcome("blocked", measurement)


def _measurement_lines(captured: str) -> list[str]:
    return [line for line in captured.splitlines() if line.startswith("Test measurement:")]


def test_passing_run_logs_its_wall_time(monkeypatch, capsys) -> None:
    _script_test_run(monkeypatch, "5 passed in 1s", 0)
    clock = _install_clock(monkeypatch, 100.0, 400.0, 412.5)
    monkeypatch.setattr(test_measurement, "time", _ScriptedClock(100.0, 400.0, 100.0, 400.0))
    fields = measure_executor_tests("/w", CLEAN_REPO, "success")
    lines = _measurement_lines(capsys.readouterr().out)
    assert lines == [
        "Test measurement: rate 1.000 (5 passed, 0 failed, 0 errored); "
        "test_mode=full; test_seconds=300.000; exit code 0; 312.5 s"
    ]
    expected = measurement_fields(executor_test_run.run_test_task("/w"))
    assert fields.keys() == expected.keys() | SUITE_BUDGET_KEYS
    assert {key: fields[key] for key in expected} == expected
    assert fields["test_duration_seconds"] == 300.0
    assert fields["test_timeout_seconds"] == 1680.0
    assert clock.readings == []


def test_unrunnable_run_logs_not_measured_with_its_wall_time(monkeypatch, capsys) -> None:
    _script_test_run(monkeypatch, "", 0, raises=OSError(2, "missing", "uv"))
    _install_clock(monkeypatch, 10.0, 11.0, 12.0)
    measure_executor_tests("/w", CLEAN_REPO, "success", failure_loop=lambda *_: None)
    lines = _measurement_lines(capsys.readouterr().out)
    assert len(lines) == 1
    assert lines[0].startswith("Test measurement: not measured (")
    assert lines[0].endswith("; test_mode=full; test_seconds=0.000; exit code 127; 2.0 s")


def test_failure_loop_time_is_included(monkeypatch, capsys) -> None:
    _script_test_run(monkeypatch, "1 failed, 3 passed in 1s", 1)
    clock = _install_clock(monkeypatch, 0.0, 60.0, 200.0, 245.0)
    measure_executor_tests("/w", CLEAN_REPO, "success", failure_loop=lambda *_: _LoopSpendingClockTime(clock))
    lines = _measurement_lines(capsys.readouterr().out)
    assert len(lines) == 1
    assert lines[0].endswith("; exit code 1; 245.0 s")
    assert clock.readings == []


def test_non_success_execution_logs_no_measurement(monkeypatch, capsys) -> None:
    _install_clock(monkeypatch)
    assert measure_executor_tests("/w", CLEAN_REPO, "failed") == {}
    assert "Test measurement:" not in capsys.readouterr().out


def _script_targeted_run(monkeypatch, measurement: TestMeasurement) -> None:
    monkeypatch.setattr(executor_targeted_run, "changed_paths_since_merge_base", lambda *_a: frozenset())
    monkeypatch.setattr(executor_targeted_run, "plan_named_tests", lambda *_a: [])
    monkeypatch.setattr(executor_targeted_run, "select_targeted_tests", lambda *_a: ["tests/test_a.py"])
    monkeypatch.setattr(executor_targeted_run, "run_targeted_selection", lambda *_a: measurement)
    monkeypatch.setattr(executor_targeted_run, "time", SimpleNamespace(monotonic=lambda: 100.0))


def test_a_targeted_run_names_the_targeted_mode_and_its_test_seconds(monkeypatch, capsys) -> None:
    _script_targeted_run(monkeypatch, TestMeasurement(1.0, 3, 0, 0, 0, None, "", mode="targeted", seconds=1.25))
    clock = _install_clock(monkeypatch, 107.5)
    fields = measure_targeted_executor_tests("/w", CLEAN_REPO, "success", inputs=TargetedSelectionInputs())
    assert _measurement_lines(capsys.readouterr().out) == [
        "Test measurement: rate 1.000 (3 passed, 0 failed, 0 errored); "
        "test_mode=targeted; test_seconds=1.250; exit code 0; 7.5 s"
    ]
    assert (fields["test_mode"], fields["test_seconds"]) == ("targeted", 1.25)
    assert clock.readings == []


def test_a_targeted_selection_without_tests_still_names_its_mode_and_seconds(monkeypatch, capsys) -> None:
    _script_targeted_run(monkeypatch, NOT_MEASURED)
    _install_clock(monkeypatch)
    fields = measure_targeted_executor_tests("/w", CLEAN_REPO, "success", inputs=TargetedSelectionInputs())
    assert _measurement_lines(capsys.readouterr().out) == [
        f"Test measurement: not measured ({NO_TARGETED_TESTS_REASON}); "
        "test_mode=targeted; test_seconds=0.000; the full suite is left to CI."
    ]
    assert (fields["test_mode"], fields["test_seconds"]) == ("targeted", 0.0)


def test_a_measurement_without_seconds_reads_as_not_measured_seconds(monkeypatch, capsys) -> None:
    _script_targeted_run(monkeypatch, TestMeasurement(1.0, 3, 0, 0, 0, None, "", mode="targeted"))
    _install_clock(monkeypatch, 101.0)
    measure_targeted_executor_tests("/w", CLEAN_REPO, "success", inputs=TargetedSelectionInputs())
    assert _measurement_lines(capsys.readouterr().out) == [
        "Test measurement: rate 1.000 (3 passed, 0 failed, 0 errored); "
        "test_mode=targeted; test_seconds=not measured; exit code 0; 1.0 s"
    ]


def _failing_run(test_id: str, seconds: float, mode: str = "full") -> tuple[TestMeasurement, str]:
    output = f"E       assert 1 == 2\nFAILED {test_id} - assert 1 == 2\n1 failed, 2 passed in 0.1s"
    return TestMeasurement(2 / 3, 2, 1, 0, 1, None, output, mode=mode, seconds=seconds), output


def _selection_loop(*reruns: tuple[TestMeasurement, str]) -> TestFailureLoop:
    still_failing = RerunResult(passed=False, failing_ids=("tests/test_a.py::test_alpha",), exit_code=1)
    scripted = list(reruns)
    return TestFailureLoop(
        LoopPorts(
            run_selection=partial(scripted.pop, 0),
            rerun_ids=lambda _ids, _env: still_failing,
            base_rerun=lambda _ids: RerunResult(passed=True),
            record=lambda _evidence: None,
            stage=STAGE_3,
            fix_turn=lambda _request: True,
            ladder=("small", "large"),
            start_tier="small",
        )
    )


def test_loop_outcome_keeps_the_first_run_seconds_and_lists_every_selection_rerun() -> None:
    passing = TestMeasurement(1.0, 3, 0, 0, 0, None, "3 passed in 0.1s", seconds=2.5)
    loop = _selection_loop(_failing_run("tests/test_a.py::test_alpha", 4.0), (passing, "3 passed in 0.1s"))

    outcome = loop.run(*_failing_run("tests/test_a.py::test_alpha", 10.0, mode="targeted"))

    assert outcome.status == "passed"
    assert outcome.measurement.rate == 1.0
    assert outcome.measurement.seconds == 10.0
    assert outcome.measurement.mode == "targeted"
    assert [(entry["source"], entry["test_seconds"]) for entry in outcome.test_runs] == [
        ("selection_rerun", 4.0),
        ("selection_rerun", 2.5),
    ]


def test_loop_outcome_without_a_selection_rerun_returns_the_first_measurement() -> None:
    first, output = _failing_run("tests/test_a.py::test_alpha", 10.0)
    loop = _selection_loop()
    blocked = TestFailureLoop(dataclasses.replace(loop.ports, fix_turn=None))

    outcome = blocked.run(first, output)

    assert outcome.status == "blocked"
    assert outcome.measurement is first


def test_full_mode_seconds_are_the_first_run_only_and_the_precheck_and_reruns_are_entries(monkeypatch) -> None:
    _script_test_run(monkeypatch, "FAILED tests/test_a.py::test_alpha - assert 1 == 2\n1 failed, 2 passed in 1s", 1)
    monkeypatch.setattr(test_measurement, "time", _ScriptedClock(100.0, 110.0))
    passing = TestMeasurement(1.0, 3, 0, 0, 0, None, "3 passed in 0.1s", seconds=2.5)
    loop = _selection_loop(_failing_run("tests/test_a.py::test_alpha", 4.0), (passing, "3 passed in 0.1s"))
    precheck = TestMeasurement(1.0, 1, 0, 0, 0, None, "1 passed in 1s", mode="targeted", seconds=5.0)
    monkeypatch.setattr(executor_seams, "run_impacted_precheck", lambda *_a, **_kw: precheck)
    monkeypatch.setattr(
        executor_seams, "measure_executor_tests", partial(measure_executor_tests, failure_loop=lambda *_: loop)
    )

    fields = executor_seams.measure_executor_tests_with_precheck(
        "/w", CLEAN_REPO, "success", fixer=None, touched_paths=["src/app.py"]
    )

    assert (fields["test_pass_rate"], fields["test_mode"], fields["test_failure_status"]) == (1.0, "full", "passed")
    assert fields["test_seconds"] == 10.0
    assert fields["test_runs"] == [
        {"source": "impacted_precheck", "test_mode": "targeted", "test_seconds": 5.0},
        {"source": "selection_rerun", "test_mode": "full", "test_seconds": 4.0},
        {"source": "selection_rerun", "test_mode": "full", "test_seconds": 2.5},
    ]


def test_a_failing_precheck_records_its_own_seconds_and_the_targeted_mode(monkeypatch) -> None:
    failing = TestMeasurement(0.0, 0, 1, 0, 1, None, "1 failed in 1s", mode="targeted", seconds=5.0)
    monkeypatch.setattr(executor_seams, "run_impacted_precheck", lambda *_a, **_kw: failing)

    fields = executor_seams.measure_executor_tests_with_precheck(
        "/w", CLEAN_REPO, "success", fixer=None, touched_paths=["src/app.py"]
    )

    assert (fields["test_exit_code"], fields["test_mode"], fields["test_seconds"]) == (1, "targeted", 5.0)
    assert "test_runs" not in fields


@pytest.mark.parametrize(("stdout", "returncode"), [("1 failed in 1s", 1), ("2 passed in 1s", 0)])
def test_the_impacted_test_precheck_names_its_mode_and_seconds(monkeypatch, capsys, stdout, returncode) -> None:
    selection = ImpactedTestSelection(("tests/test_reads.py",), ("uv", "run", "pytest", "tests/test_reads.py"))
    monkeypatch.setattr(executor_impacted_tests, "resolve_impacted_tests", lambda *_a: selection)
    monkeypatch.setattr(test_measurement, "time", _ScriptedClock(100.0, 105.25))
    session = partial(subprocess.CompletedProcess, returncode=returncode, stdout=stdout, stderr="")

    measurement = executor_test_run.run_impacted_precheck(
        "/w", ["src/app.py"], session=lambda argv, _cwd, _limit: session(argv), timeout=5
    )

    assert (measurement.mode, measurement.seconds, measurement.exit_code) == ("targeted", 5.25, returncode)
    assert capsys.readouterr().out.splitlines() == [
        f"Impacted-test pre-check: test_mode=targeted; test_seconds=5.250; exit code {returncode}"
    ]


def test_a_precheck_that_times_out_is_an_entry_with_its_seconds_and_the_full_suite_still_runs(monkeypatch) -> None:
    selection = ImpactedTestSelection(("tests/test_reads.py",), ("uv", "run", "pytest", "tests/test_reads.py"))
    monkeypatch.setattr(executor_impacted_tests, "resolve_impacted_tests", lambda *_a: selection)
    monkeypatch.setattr(test_measurement, "time", _ScriptedClock(100.0, 105.0))

    def timing_out(argv: list[str], _cwd: str, limit: float) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(argv, limit)

    monkeypatch.setattr(executor_seams, "run_impacted_precheck", partial(run_impacted_precheck, session=timing_out))
    monkeypatch.setattr(executor_seams, "measure_executor_tests", lambda *_a, **_kw: {"test_mode": "full"})

    fields = executor_seams.measure_executor_tests_with_precheck(
        "/w", CLEAN_REPO, "success", fixer=None, touched_paths=["src/app.py"]
    )

    assert fields == {
        "test_mode": "full",
        "test_runs": [{"source": "impacted_precheck", "test_mode": "targeted", "test_seconds": 5.0}],
    }
