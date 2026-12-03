"""CLI tests for ``unlimited`` budgets: the ``holon doctor`` report and the docker stage-budget hand-down."""

import io
import os
import shutil
import subprocess

import pytest
from sandbox_executor import cli, local_llm
from sandbox_executor.agent_runner import SANDBOX_WORKSPACE_MOUNT
from sandbox_executor.budgets import StageTimer, active_stage_timer
from sandbox_executor.cli import run_docker_container
from sandbox_executor.launcher import mounts

from tests.env_file_capture import DockerEnvFileRecorder
from tests.test_local_llm import HEALTH_WARM, _fetcher

# What git_flow.sandbox_worktree_mounts returns for a valid worktree, reduced to its bind mount.
_WORKTREE_MOUNTS = ["-v", f"/work/flow-x:{SANDBOX_WORKSPACE_MOUNT}"]


def _replace_env(monkeypatch: pytest.MonkeyPatch, values: dict[str, str]) -> None:
    for key in list(os.environ):
        monkeypatch.delenv(key, raising=False)
    for key, value in values.items():
        monkeypatch.setenv(key, value)


def test_run_docker_container_hands_down_an_unlimited_stage(monkeypatch: pytest.MonkeyPatch) -> None:
    docker = DockerEnvFileRecorder()
    monkeypatch.setattr(cli.git_flow, "sandbox_worktree_mounts", lambda *args, **kwargs: list(_WORKTREE_MOUNTS))
    monkeypatch.setattr(mounts, "get_agent_session_mounts", lambda *args, **kwargs: ["-v", "/mock:/mock"])
    monkeypatch.setattr(shutil, "which", lambda *args, **kwargs: "/usr/bin/docker")
    monkeypatch.setattr(subprocess, "run", docker)
    timer = StageTimer("execute", None, clock=lambda: 1000.0)
    _replace_env(monkeypatch, {"HOLON_STAGE_BUDGET_SECONDS": "9999"})
    with active_stage_timer(timer):
        run_docker_container("planner", "holon/agent-pi", ["branch"], agent_id="pi")
    assert docker.env_files[-1]["HOLON_STAGE_BUDGET_SECONDS"] == "unlimited"
    assert not any("HOLON_STAGE_BUDGET_SECONDS" in arg for arg in docker.argvs[-1])


def _run_doctor(monkeypatch: pytest.MonkeyPatch, env: dict[str, str]) -> str:
    out = io.StringIO()
    _replace_env(monkeypatch, env)
    monkeypatch.setattr(local_llm, "host_models_json", lambda: None)
    cli.report_budgets_and_envelope(fetch=_fetcher(HEALTH_WARM), out=out)
    return out.getvalue()


def test_doctor_shows_unlimited_budgets(monkeypatch: pytest.MonkeyPatch) -> None:
    env = {"HOLON_STAGE_BUDGET_EXECUTE_MINUTES": "unlimited", "HOLON_TURN_TIMEOUT_SECONDS": " Unlimited "}
    output = _run_doctor(monkeypatch, env)
    assert "budgets turn=unlimited stall=90s" in output
    assert "execute=unlimited" in output
    assert "plan=35min" in output
    assert "stage_override" not in output
    assert "hung agent" not in output


def test_doctor_shows_an_unlimited_stage_override(monkeypatch: pytest.MonkeyPatch) -> None:
    output = _run_doctor(monkeypatch, {"HOLON_STAGE_BUDGET_SECONDS": "UNLIMITED"})
    assert "intent=unlimited plan=unlimited execute=unlimited" in output
    assert "stage_override=unlimited" in output


def test_doctor_warns_when_every_limit_is_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    env = {
        "HOLON_STAGE_BUDGET_EXECUTE_MINUTES": "unlimited",
        "HOLON_TURN_TIMEOUT_SECONDS": "unlimited",
        "HOLON_TURN_STALL_SECONDS": "0",
    }
    output = _run_doctor(monkeypatch, env)
    warnings = [line for line in output.splitlines() if line.startswith("WARNING: Unbounded agent supervision")]
    assert len(warnings) == 1
    assert "execute" in warnings[0]
    assert "nothing will stop a hung agent" in warnings[0]
