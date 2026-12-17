from __future__ import annotations

import logging
import os
import select
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.launcher import run_tracking
from sandbox_executor.launcher.run_tracking_wait import CONTAINER_GONE, ContainerState

_HANGING_DOCKER = """#!/bin/sh
echo "$$" > "$FAKE_DOCKER_PID_FIFO"
case "$1" in
  run) exec sleep 300 ;;
esac
exit 0
"""

_NOT_FOUND_DOCKER = """#!/bin/sh
echo "Error: No such object: $4" >&2
exit 1
"""

_DELAYED_EXIT_DOCKER = """#!/bin/sh
echo "$$" > "$FAKE_DOCKER_PID_FIFO"
case "$1" in
  run) sleep "${FAKE_DOCKER_RUN_DELAY_SECONDS}"; exit "${FAKE_DOCKER_RUN_EXIT_CODE}" ;;
esac
exit 0
"""


# why: the select ceiling only fails a client that never starts; it is never a retry interval
PID_REPORT_CEILING_SECONDS = 60.0


@dataclass
class ClientPidPipe:
    path: Path
    fd: int
    pid: int | None = None

    def wait_for_pid(self) -> int:
        if self.pid is not None:
            return self.pid
        readable, _, _ = select.select([self.fd], [], [], PID_REPORT_CEILING_SECONDS)
        if not readable:
            raise AssertionError(f"fake docker client never reported its pid through {self.path}")
        text = os.read(self.fd, 64).decode("utf-8")
        if not text.endswith("\n"):
            raise AssertionError(f"fake docker client reported a partial pid {text!r} through {self.path}")
        self.pid = int(text.strip())
        return self.pid


@pytest.fixture
def client_pid_pipe(tmp_path: Path) -> Iterator[ClientPidPipe]:
    path = tmp_path / "client.pid"
    os.mkfifo(path)
    # why: holding both ends means the client's open for writing never blocks and a stray second write cannot block
    fd = os.open(path, os.O_RDWR)
    yield ClientPidPipe(path, fd)
    os.close(fd)


def _install_fake_docker(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    script: str,
    pid_pipe: ClientPidPipe | None = None,
    **script_env: str,
) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    docker = bin_dir / "docker"
    docker.write_text(script, encoding="utf-8")
    docker.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    if pid_pipe is not None:
        monkeypatch.setenv("FAKE_DOCKER_PID_FIFO", str(pid_pipe.path))
    for name, value in script_env.items():
        monkeypatch.setenv(name, value)


def _scripted_inspect(states: list[Any], pid_pipe: ClientPidPipe) -> Any:
    responses = list(states)

    def inspect(_docker_bin: str, _name: str, _env: Any) -> Any:
        pid_pipe.wait_for_pid()
        return responses.pop(0) if len(responses) > 1 else responses[0]

    return inspect


def _wait_until_pid_gone(pid: int, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.02)
    return False


@pytest.fixture
def tracked_run() -> Iterator[None]:
    run_tracking.start_run("alpha", "removal-hang")
    yield
    run_tracking.end_run()


def _tracked_identity() -> tuple[list[str], str]:
    identity_args = run_tracking.container_identity_args("executor")
    return identity_args, identity_args[1]


def _caplog_records(caplog: pytest.LogCaptureFixture, level: int) -> list[str]:
    return [record.getMessage() for record in caplog.records if record.levelno == level]


def test_removing_state_returns_promptly_with_true_exit_code(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    tracked_run: None,
    client_pid_pipe: ClientPidPipe,
) -> None:
    _install_fake_docker(
        tmp_path,
        monkeypatch,
        _DELAYED_EXIT_DOCKER,
        client_pid_pipe,
        FAKE_DOCKER_RUN_DELAY_SECONDS="0.25",
        FAKE_DOCKER_RUN_EXIT_CODE="0",
    )
    monkeypatch.setattr(run_tracking, "DOCKER_POLL_INTERVAL_SECONDS", 0.05)
    monkeypatch.setattr(run_tracking, "POST_EXIT_POLL_INTERVAL_SECONDS", 0.02)
    # why: the 5.0s patched grace only proves the client's own prompt exit ends the wait, not a grace-window timeout.
    monkeypatch.setattr(run_tracking, "REMOVAL_GRACE_SECONDS", 5.0)
    monkeypatch.setattr(run_tracking, "POST_EXIT_REMOVAL_GRACE_SECONDS", 5.0)
    monkeypatch.setattr(
        run_tracking, "_inspect_container", _scripted_inspect([ContainerState(False, "removing", 0)], client_pid_pipe)
    )
    identity_args, name = _tracked_identity()
    with caplog.at_level(logging.INFO, logger=run_tracking.__name__):
        started = time.monotonic()
        code = run_tracking.run_tracked(["docker", "run", "--rm", *identity_args, "img"])
        elapsed = time.monotonic() - started
    assert code == 0
    assert elapsed < 2.0
    run = run_tracking.active_run()
    assert run is not None
    assert run.pending_removal_containers == []
    assert run.container_names == []
    assert _caplog_records(caplog, logging.WARNING) == []
    assert any(name in message and "removing" in message for message in _caplog_records(caplog, logging.INFO))
    assert _wait_until_pid_gone(client_pid_pipe.wait_for_pid())


def test_already_removed_container_finishes_without_grace_wait(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    tracked_run: None,
    client_pid_pipe: ClientPidPipe,
) -> None:
    _install_fake_docker(tmp_path, monkeypatch, _HANGING_DOCKER, client_pid_pipe)
    monkeypatch.setattr(run_tracking, "DOCKER_POLL_INTERVAL_SECONDS", 0.05)
    monkeypatch.setattr(run_tracking, "POST_EXIT_POLL_INTERVAL_SECONDS", 0.02)
    monkeypatch.setattr(run_tracking, "REMOVAL_GRACE_SECONDS", 5.0)
    monkeypatch.setattr(run_tracking, "POST_EXIT_REMOVAL_GRACE_SECONDS", 5.0)
    monkeypatch.setattr(
        run_tracking,
        "_inspect_container",
        _scripted_inspect([ContainerState(False, "exited", 0), CONTAINER_GONE], client_pid_pipe),
    )
    identity_args, name = _tracked_identity()
    with caplog.at_level(logging.INFO, logger=run_tracking.__name__):
        code = run_tracking.run_tracked(["docker", "run", "--rm", *identity_args, "img"])
    assert code == 0
    run = run_tracking.active_run()
    assert run is not None
    assert run.pending_removal_containers == []
    assert run.container_names == []
    assert _caplog_records(caplog, logging.WARNING) == []
    info_messages = _caplog_records(caplog, logging.INFO)
    assert not any("handing off out-of-band removal" in message for message in info_messages)
    assert any(name in message and "already removed" in message for message in info_messages)
    assert _wait_until_pid_gone(client_pid_pipe.wait_for_pid())


def test_inspect_maps_the_docker_not_found_stderr_to_container_gone(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_fake_docker(tmp_path, monkeypatch, _NOT_FOUND_DOCKER)
    # why: the stub echoes its last argv, which is the container name docker inspect puts at the end.
    result = run_tracking._inspect_container(str(tmp_path / "bin" / "docker"), "holon-alpha", None)
    assert result is CONTAINER_GONE


@pytest.mark.parametrize("exit_code", [3, 42, 137])
def test_true_exit_code_survives_grace_expiry_detach(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    exit_code: int,
    tracked_run: None,
    client_pid_pipe: ClientPidPipe,
) -> None:
    _install_fake_docker(tmp_path, monkeypatch, _HANGING_DOCKER, client_pid_pipe)
    monkeypatch.setattr(run_tracking, "DOCKER_POLL_INTERVAL_SECONDS", 0.05)
    monkeypatch.setattr(run_tracking, "POST_EXIT_POLL_INTERVAL_SECONDS", 0.02)
    monkeypatch.setattr(run_tracking, "POST_EXIT_REMOVAL_GRACE_SECONDS", 0.2)
    monkeypatch.setattr(
        run_tracking,
        "_inspect_container",
        _scripted_inspect([ContainerState(False, "dead", exit_code)], client_pid_pipe),
    )
    identity_args, name = _tracked_identity()
    started = time.monotonic()
    code = run_tracking.run_tracked(["docker", "run", "--rm", *identity_args, "img"])
    elapsed = time.monotonic() - started
    assert code == exit_code
    assert elapsed < 5.0
    run = run_tracking.active_run()
    assert run is not None
    assert run.pending_removal_containers == [name]
    assert run.container_names == []
    assert _wait_until_pid_gone(client_pid_pipe.wait_for_pid())


def test_genuinely_hung_client_detaches_cleanly_while_removal_in_progress(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    tracked_run: None,
    client_pid_pipe: ClientPidPipe,
) -> None:
    _install_fake_docker(tmp_path, monkeypatch, _HANGING_DOCKER, client_pid_pipe)
    monkeypatch.setattr(run_tracking, "DOCKER_POLL_INTERVAL_SECONDS", 0.05)
    monkeypatch.setattr(run_tracking, "POST_EXIT_POLL_INTERVAL_SECONDS", 0.02)
    monkeypatch.setattr(run_tracking, "POST_EXIT_REMOVAL_GRACE_SECONDS", 0.2)
    monkeypatch.setattr(
        run_tracking, "_inspect_container", _scripted_inspect([ContainerState(False, "removing", 7)], client_pid_pipe)
    )
    identity_args, name = _tracked_identity()
    with caplog.at_level(logging.INFO, logger=run_tracking.__name__):
        started = time.monotonic()
        code = run_tracking.run_tracked(["docker", "run", "--rm", *identity_args, "img"])
        elapsed = time.monotonic() - started
    assert code == 7
    assert elapsed < 5.0
    run = run_tracking.active_run()
    assert run is not None
    assert run.pending_removal_containers == [name]
    assert run.container_names == []
    assert _caplog_records(caplog, logging.WARNING) == []
    detach_infos = [
        message for message in _caplog_records(caplog, logging.INFO) if "handing off out-of-band removal" in message
    ]
    assert len(detach_infos) == 1
    assert name in detach_infos[0] and "removing" in detach_infos[0]
    assert _wait_until_pid_gone(client_pid_pipe.wait_for_pid())
