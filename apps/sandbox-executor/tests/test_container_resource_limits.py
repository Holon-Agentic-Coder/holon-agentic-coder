import io
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor import git_flow
from sandbox_executor.launcher import containers, run_tracking

_SYNTHETIC_GITHUB_TOKEN = "ghp_" + "A1b2C3d4" * 5
_WORKTREE = "/work/flow-resource-limits"


@pytest.fixture
def recorded_docker_runs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    home = tmp_path / "home"
    home.mkdir()
    for name in list(os.environ):
        if name.startswith("HOLON_"):
            monkeypatch.delenv(name)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(sys, "stdin", io.StringIO())
    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}" if name == "docker" else None)
    state: dict[str, Any] = {"runs": [], "env_file_lines": []}

    def fake_run(cmd: list[str], *args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        del args, kwargs
        state["runs"].append(list(cmd))
        if "--env-file" in cmd:
            env_file = cmd[cmd.index("--env-file") + 1]
            state["env_file_lines"] = Path(env_file).read_text(encoding="utf-8").splitlines()
        return subprocess.CompletedProcess(cmd, 0, "", "")

    def fake_worktree_mounts(target_worktree: str | None, mountpoint: str, role: str = "review-loop") -> list[str]:
        del role
        if target_worktree is None:
            raise RuntimeError("missing worktree")
        return ["-v", f"{target_worktree}:{mountpoint}"]

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(run_tracking, "run_tracked", lambda cmd, env=None: subprocess.run(cmd, env=env).returncode)
    monkeypatch.setattr(git_flow, "sandbox_worktree_mounts", fake_worktree_mounts)
    return state


def _volume_mounts(docker_argv: list[str]) -> list[str]:
    return [docker_argv[index + 1] for index, arg in enumerate(docker_argv[:-1]) if arg == "-v"]


@pytest.mark.parametrize(
    ("role", "image_name", "agent_id"),
    [
        ("planner", "holon/agent-claude", "claude"),
        ("executor", "holon/agent-codex", "codex"),
        ("intent-creator", "holon/orchestrator", "antigravity"),
    ],
)
def test_role_containers_emit_default_resource_limits(
    recorded_docker_runs: dict[str, Any],
    tmp_path: Path,
    role: str,
    image_name: str,
    agent_id: str,
) -> None:
    intent_file: str | None = None
    if role == "intent-creator":
        intent_path = tmp_path / "intent.json"
        intent_path.write_text("{}", encoding="utf-8")
        intent_file = str(intent_path)

    exit_code = containers.run_docker_container(
        role,
        image_name,
        ["--example"],
        agent_id=agent_id,
        target_worktree=_WORKTREE,
        intent_file=intent_file,
    )

    assert exit_code == 0
    [docker_argv] = recorded_docker_runs["runs"]
    image_index = docker_argv.index(image_name)
    docker_flags = docker_argv[:image_index]
    assert f"--memory={containers.DEFAULT_MEMORY_LIMIT}" in docker_flags
    assert f"--cpus={containers.DEFAULT_CPU_LIMIT}" in docker_flags
    assert f"--pids-limit={containers.DEFAULT_PIDS_LIMIT}" in docker_flags
    assert "--memory=12g" in docker_flags
    assert "--cpus=2" in docker_flags
    assert "--pids-limit=4096" in docker_flags

    if role == "intent-creator":
        assert any(mount.endswith(":/tmp/intent.json:ro") for mount in _volume_mounts(docker_argv))


def test_run_docker_container_honours_custom_resource_limit_overrides(recorded_docker_runs: dict[str, Any]) -> None:
    exit_code = containers.run_docker_container(
        "executor",
        "holon/agent-codex",
        ["exec-branch"],
        agent_id="codex",
        target_worktree=_WORKTREE,
        memory_limit="8g",
        cpu_limit="4",
        pids_limit=1024,
    )

    assert exit_code == 0
    [docker_argv] = recorded_docker_runs["runs"]
    image_index = docker_argv.index("holon/agent-codex")
    docker_flags = docker_argv[:image_index]
    assert "--memory=8g" in docker_flags
    assert "--cpus=4" in docker_flags
    assert "--pids-limit=1024" in docker_flags
    assert "--memory=12g" not in docker_flags
    assert "--cpus=2" not in docker_flags
    assert "--pids-limit=4096" not in docker_flags


def test_container_launch_dataclass_honours_custom_resource_limit_overrides(
    recorded_docker_runs: dict[str, Any],
) -> None:
    launch = containers.ContainerLaunch(
        role="planner",
        image_name="holon/agent-claude",
        container_args=["plan-branch"],
        agent_id="claude",
        target_worktree=_WORKTREE,
        memory_limit="2g",
        cpu_limit="1",
        pids_limit=256,
    )

    assert launch.run() == 0
    [docker_argv] = recorded_docker_runs["runs"]
    image_index = docker_argv.index("holon/agent-claude")
    docker_flags = docker_argv[:image_index]
    assert "--memory=2g" in docker_flags
    assert "--cpus=1" in docker_flags
    assert "--pids-limit=256" in docker_flags


def test_secret_env_stays_in_env_file_at_index_two_with_resource_limits(
    recorded_docker_runs: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", _SYNTHETIC_GITHUB_TOKEN)

    exit_code = containers.run_docker_container(
        "executor",
        "holon/agent-codex",
        ["exec-branch"],
        agent_id="codex",
        target_worktree=_WORKTREE,
    )

    assert exit_code == 0
    [docker_argv] = recorded_docker_runs["runs"]
    assert docker_argv[2] == "--env-file"
    assert all(_SYNTHETIC_GITHUB_TOKEN not in arg for arg in docker_argv)
    assert f"GITHUB_TOKEN={_SYNTHETIC_GITHUB_TOKEN}" in recorded_docker_runs["env_file_lines"]
    assert "--memory=12g" in docker_argv
    assert "--cpus=2" in docker_argv
    assert "--pids-limit=4096" in docker_argv
