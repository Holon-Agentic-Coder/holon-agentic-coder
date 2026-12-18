import subprocess
from dataclasses import dataclass

import pytest
from sandbox_executor.entrypoint import executor_test_run
from sandbox_executor.entrypoint.executor_test_run import measure_executor_tests, measurement_fields
from sandbox_executor.entrypoint.test_failure_loop import LoopOutcome
from sandbox_executor.entrypoint.test_measurement import TEST_TIMEOUT_ENV, run_test_task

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


@dataclass(frozen=True)
class _RepoResult:
    returncode: int = 0
    stdout: str = ""


class _FakeRepo:
    def run(self, *_args: object, **_kwargs: object) -> _RepoResult:
        return _RepoResult()


class _ScriptedClock:
    def __init__(self, *readings: float) -> None:
        self.readings = list(readings)

    def monotonic(self) -> float:
        return self.readings.pop(0)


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
    fields = measure_executor_tests("/w", _FakeRepo(), "success")
    lines = _measurement_lines(capsys.readouterr().out)
    assert lines == ["Test measurement: rate 1.000 (5 passed, 0 failed, 0 errored); exit code 0; 312.5 s"]
    expected = measurement_fields(executor_test_run.run_test_task("/w"))
    assert fields.keys() == expected.keys() | SUITE_BUDGET_KEYS
    assert {key: fields[key] for key in expected} == expected
    assert fields["test_duration_seconds"] == 300.0
    assert fields["test_timeout_seconds"] == 1680.0
    assert clock.readings == []


def test_unrunnable_run_logs_not_measured_with_its_wall_time(monkeypatch, capsys) -> None:
    _script_test_run(monkeypatch, "", 0, raises=OSError(2, "missing", "uv"))
    _install_clock(monkeypatch, 10.0, 11.0, 12.0)
    measure_executor_tests("/w", _FakeRepo(), "success", failure_loop=lambda *_: None)
    lines = _measurement_lines(capsys.readouterr().out)
    assert len(lines) == 1
    assert lines[0].startswith("Test measurement: not measured (")
    assert lines[0].endswith("; 2.0 s")


def test_failure_loop_time_is_included(monkeypatch, capsys) -> None:
    _script_test_run(monkeypatch, "1 failed, 3 passed in 1s", 1)
    clock = _install_clock(monkeypatch, 0.0, 60.0, 200.0, 245.0)
    measure_executor_tests("/w", _FakeRepo(), "success", failure_loop=lambda *_: _LoopSpendingClockTime(clock))
    lines = _measurement_lines(capsys.readouterr().out)
    assert len(lines) == 1
    assert lines[0].endswith("; exit code 1; 245.0 s")
    assert clock.readings == []


def test_non_success_execution_logs_no_measurement(monkeypatch, capsys) -> None:
    _install_clock(monkeypatch)
    assert measure_executor_tests("/w", _FakeRepo(), "failed") == {}
    assert "Test measurement:" not in capsys.readouterr().out
