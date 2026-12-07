from __future__ import annotations

import ast
import logging
import os
import time
from pathlib import Path

import pytest
from sandbox_executor.launcher import containers, run_tracking

TOKEN = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
SANDBOX_EXECUTOR_SRC = Path(__file__).resolve().parents[1] / "src" / "sandbox_executor"


def _make_launch(agent_id: str = "test-agent") -> containers.ContainerLaunch:
    return containers.ContainerLaunch(
        role="executor",
        image_name="holon-test:latest",
        container_args=[],
        agent_id=agent_id,
    )


def _is_silent_broad_except_pass(node: ast.ExceptHandler) -> bool:
    is_broad = node.type is None or (isinstance(node.type, ast.Name) and node.type.id == "Exception")
    return is_broad and len(node.body) == 1 and isinstance(node.body[0], ast.Pass)


@pytest.mark.parametrize("exc_type", [OSError, ValueError, RuntimeError])
def test_release_logs_redacted_warning_when_cleanup_raises(monkeypatch, caplog, exc_type):
    class FailingRunner:
        def cleanup_ephemeral_credentials(self) -> None:
            raise exc_type(f"cleanup failed with {TOKEN}")

    monkeypatch.setattr(containers.sidecar, "teardown_token_reduction_proxy", lambda: None)
    monkeypatch.setattr(containers.agent_runner, "get_runner", lambda _agent_id: FailingRunner())

    with caplog.at_level(logging.WARNING, logger=containers.__name__):
        _make_launch("claude")._release()

    warnings = [record for record in caplog.records if record.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "claude" in warnings[0].getMessage()
    assert "cleanup failed" in warnings[0].getMessage()
    assert TOKEN not in warnings[0].getMessage()


@pytest.mark.parametrize("exc_type", [ValueError, RuntimeError])
def test_release_logs_redacted_warning_when_get_runner_raises(monkeypatch, caplog, exc_type):
    def failing_get_runner(_agent_id: str) -> None:
        raise exc_type(f"runner lookup failed {TOKEN}")

    monkeypatch.setattr(containers.sidecar, "teardown_token_reduction_proxy", lambda: None)
    monkeypatch.setattr(containers.agent_runner, "get_runner", failing_get_runner)

    with caplog.at_level(logging.WARNING, logger=containers.__name__):
        _make_launch("unknown-agent")._release()

    warnings = [record for record in caplog.records if record.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "unknown-agent" in warnings[0].getMessage()
    assert "runner lookup failed" in warnings[0].getMessage()
    assert TOKEN not in warnings[0].getMessage()


def test_no_silent_except_exception_pass_in_sandbox_executor():
    offenders: list[str] = []
    for path in sorted(SANDBOX_EXECUTOR_SRC.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.ExceptHandler) and _is_silent_broad_except_pass(node):
                rel = path.relative_to(SANDBOX_EXECUTOR_SRC)
                offenders.append(f"{rel}:{node.lineno}")
    assert offenders == []


_FAKE_LOGGING_DOCKER = """#!/bin/sh
case "$1" in
  run)
    if [ "${FAKE_DOCKER_RUN_MODE:-hang}" = "delay" ]; then
      sleep "${FAKE_DOCKER_DELAY_SECONDS:-0.15}"
      exit "${FAKE_DOCKER_RUN_EXIT:-0}"
    fi
    exec sleep 300
    ;;
  inspect)
    printf '%s\\n' "${FAKE_DOCKER_INSPECT_OUTPUT:-false|dead|137}"
    exit 0
    ;;
esac
exit 0
"""


def _install_fake_logging_docker(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    inspect_output: str,
    run_mode: str = "hang",
    delay_seconds: str = "0.15",
    run_exit: str = "0",
) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    docker = bin_dir / "docker"
    docker.write_text(_FAKE_LOGGING_DOCKER, encoding="utf-8")
    docker.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_DOCKER_INSPECT_OUTPUT", inspect_output)
    monkeypatch.setenv("FAKE_DOCKER_RUN_MODE", run_mode)
    monkeypatch.setenv("FAKE_DOCKER_DELAY_SECONDS", delay_seconds)
    monkeypatch.setenv("FAKE_DOCKER_RUN_EXIT", run_exit)


def test_run_tracked_logs_docker_state_and_exit_code_when_removal_stalls(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _install_fake_logging_docker(tmp_path, monkeypatch, inspect_output="false|dead|137")
    monkeypatch.setattr(run_tracking, "DOCKER_POLL_INTERVAL_SECONDS", 0.05)
    monkeypatch.setattr(run_tracking, "REMOVAL_GRACE_SECONDS", 0.15)
    run_tracking.start_run("alpha", "log-stall")
    try:
        identity_args = run_tracking.container_identity_args("executor")
        name = identity_args[1]
        with caplog.at_level(logging.INFO, logger=run_tracking.__name__):
            started = time.monotonic()
            code = run_tracking.run_tracked(["docker", "run", "--rm", *identity_args, "img"])
            elapsed = time.monotonic() - started
        assert elapsed < 5.0
        assert code == 137
        infos = [record.getMessage() for record in caplog.records if record.levelno == logging.INFO]
        warnings = [record.getMessage() for record in caplog.records if record.levelno == logging.WARNING]
        assert any(name in message and "dead" in message and "137" in message for message in infos)
        assert any(
            name in message and "dead" in message and "137" in message and "Detaching hung docker run client" in message
            for message in warnings
        )
    finally:
        run_tracking.end_run()


def test_run_tracked_logs_and_completes_when_fake_docker_delays_removal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _install_fake_logging_docker(
        tmp_path,
        monkeypatch,
        inspect_output="false|removing|0",
        run_mode="delay",
        delay_seconds="0.15",
        run_exit="0",
    )
    monkeypatch.setattr(run_tracking, "DOCKER_POLL_INTERVAL_SECONDS", 0.05)
    monkeypatch.setattr(run_tracking, "REMOVAL_GRACE_SECONDS", 1.0)
    run_tracking.start_run("alpha", "log-delay")
    try:
        identity_args = run_tracking.container_identity_args("executor")
        name = identity_args[1]
        with caplog.at_level(logging.INFO, logger=run_tracking.__name__):
            started = time.monotonic()
            code = run_tracking.run_tracked(["docker", "run", "--rm", *identity_args, "img"])
            elapsed = time.monotonic() - started
        assert elapsed < 5.0
        assert code == 0
        infos = [record.getMessage() for record in caplog.records if record.levelno == logging.INFO]
        warnings = [record.getMessage() for record in caplog.records if record.levelno == logging.WARNING]
        assert any(name in message and "removing" in message for message in infos)
        assert warnings == []
    finally:
        run_tracking.end_run()
