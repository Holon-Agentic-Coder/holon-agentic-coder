from __future__ import annotations

import ast
import logging
from pathlib import Path

import pytest
from sandbox_executor.launcher import containers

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
