from __future__ import annotations

import logging
import subprocess
from collections.abc import Iterator

import pytest
from sandbox_executor.flow import process_reaper
from sandbox_executor.flow.process_reaper import ReapSeams
from sandbox_executor.launcher import run_tracking

_NAME = "holon-role-alpha"
_IN_PROGRESS = f"Error response from daemon: removal of container {_NAME} is already in progress\n"
_DAEMON_DOWN = "Cannot connect to the Docker daemon at unix:///var/run/docker.sock. Is the docker daemon running?\n"


def _completed(returncode: int, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(["docker"], returncode, stdout, stderr)


_REMOVING = _completed(0, stdout="removing\n")
_GONE = _completed(1, stderr=f"Error: No such object: {_NAME}\n")


class _ScriptedDocker:
    def __init__(
        self, rm: subprocess.CompletedProcess[str] | None, inspects: list[subprocess.CompletedProcess[str]]
    ) -> None:
        self.rm = rm
        self.inspects = inspects
        self.calls: list[list[str]] = []

    def __call__(self, args: list[str]) -> subprocess.CompletedProcess[str] | None:
        self.calls.append(args)
        if args[0] == "rm":
            return self.rm
        return self.inspects.pop(0) if len(self.inspects) > 1 else self.inspects[0]

    def inspect_count(self) -> int:
        return sum(1 for call in self.calls if call[0] == "inspect")


@pytest.fixture(autouse=True)
def _queued_container() -> Iterator[None]:
    run_tracking.start_run("alpha", "run1")
    assert run_tracking.active_run() is not None
    run_tracking.record_pending_removal(_NAME)
    yield
    run_tracking.end_run()


@pytest.fixture
def logs(caplog: pytest.LogCaptureFixture) -> pytest.LogCaptureFixture:
    caplog.set_level(logging.INFO, logger=process_reaper.logger.name)
    return caplog


def _remove(docker: _ScriptedDocker, sleeps: list[float], wait_seconds: float = 300.0) -> None:
    seams = ReapSeams(docker=docker, sleep=sleeps.append, removal_wait_seconds=wait_seconds)
    process_reaper._remove_detached_container(_NAME, seams)


def _pending() -> list[str]:
    run = run_tracking.active_run()
    assert run is not None
    return list(run.pending_removal_containers)


def test_removal_finished_by_daemon_clears_pending_entry(logs: pytest.LogCaptureFixture) -> None:
    docker = _ScriptedDocker(_completed(1, stderr=_IN_PROGRESS), [_REMOVING, _GONE])
    sleeps: list[float] = []

    _remove(docker, sleeps)

    assert _pending() == []
    assert f"Docker daemon finished removing detached container {_NAME} after 4s." in logs.messages
    assert not any("Out-of-band removal failed" in message for message in logs.messages)
    assert sleeps == [2.0, 2.0]
    assert docker.inspect_count() == 2


def test_removal_outlasting_wait_stays_queued(logs: pytest.LogCaptureFixture) -> None:
    docker = _ScriptedDocker(_completed(1, stderr=_IN_PROGRESS), [_REMOVING])
    sleeps: list[float] = []

    _remove(docker, sleeps, wait_seconds=6.0)

    assert _pending() == [_NAME]
    assert docker.inspect_count() == 3
    assert sleeps == [2.0, 2.0, 2.0]
    [warning] = [record.getMessage() for record in logs.records if record.levelno == logging.WARNING]
    assert "docker rm exit=1" in warning
    assert "is already in progress" in warning


def test_other_docker_failure_logs_exit_code_and_stderr_without_waiting(logs: pytest.LogCaptureFixture) -> None:
    docker = _ScriptedDocker(_completed(125, stderr=_DAEMON_DOWN), [_GONE])
    sleeps: list[float] = []

    _remove(docker, sleeps)

    assert _pending() == [_NAME]
    assert docker.inspect_count() == 0
    assert sleeps == []
    expected = f"docker rm exit=125, stderr={_DAEMON_DOWN.strip()}); leaving queued for reaper sweep."
    assert any(message.endswith(expected) for message in logs.messages)


def test_missing_docker_logs_docker_unavailable(logs: pytest.LogCaptureFixture) -> None:
    docker = _ScriptedDocker(None, [_GONE])
    sleeps: list[float] = []

    _remove(docker, sleeps)

    assert _pending() == [_NAME]
    assert sleeps == []
    assert any("docker rm exit=none, stderr=docker unavailable" in message for message in logs.messages)


def test_successful_removal_clears_pending_entry_at_once(logs: pytest.LogCaptureFixture) -> None:
    docker = _ScriptedDocker(_completed(0), [_GONE])
    sleeps: list[float] = []

    _remove(docker, sleeps)

    assert _pending() == []
    assert f"Removed detached container {_NAME} out-of-band." in logs.messages
    assert docker.inspect_count() == 0
    assert sleeps == []
