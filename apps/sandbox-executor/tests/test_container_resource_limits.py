import io
import os
import shutil
import subprocess
import sys
from functools import partial
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor import git_flow
from sandbox_executor.launcher import container_env, containers, run_tracking

_SYNTHETIC_GITHUB_TOKEN = "ghp_" + "A1b2C3d4" * 5
_WORKTREE = "/work/flow-resource-limits"
_ROLE_CONTAINERS = [
    ("planner", "holon/agent-claude", "claude"),
    ("executor", "holon/agent-codex", "codex"),
    ("review-loop", "holon/agent-claude", "claude"),
    ("conflict-resolver", "holon/agent-codex", "codex"),
    ("intent-creator", "holon/orchestrator", "antigravity"),
]
_XDIST_IDENTITY_PREFIXES = ("PYTEST_XDIST_", "PYTEST_ADDOPTS", "PYTEST_CURRENT_TEST")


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
    assert "--memory=3584m" in docker_flags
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
    assert "--memory=3584m" not in docker_flags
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
    assert "--memory=3584m" in docker_argv
    assert "--cpus=2" in docker_argv
    assert "--pids-limit=4096" in docker_argv


_run_executor = partial(
    containers.run_docker_container,
    "executor",
    "holon/agent-codex",
    ["exec-branch"],
    agent_id="codex",
    target_worktree=_WORKTREE,
)


def _launch_executor(recorded_docker_runs: dict[str, Any], **options: Any) -> list[str]:
    assert _run_executor(**options) == 0
    [docker_argv] = recorded_docker_runs["runs"]
    return docker_argv


@pytest.mark.parametrize("configured", ["4g", "4G", "3584m"])
def test_memory_limit_override_from_environment_is_used(
    recorded_docker_runs: dict[str, Any], monkeypatch: pytest.MonkeyPatch, configured: str
) -> None:
    monkeypatch.setenv("HOLON_CONTAINER_MEMORY_LIMIT", configured)

    docker_argv = _launch_executor(recorded_docker_runs)
    assert f"--memory={configured}" in docker_argv


def test_explicit_memory_limit_wins_over_environment(
    recorded_docker_runs: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOLON_CONTAINER_MEMORY_LIMIT", "4g")

    docker_argv = _launch_executor(recorded_docker_runs, memory_limit="2g")
    assert "--memory=2g" in docker_argv
    assert "--memory=4g" not in docker_argv


@pytest.mark.parametrize("configured", ["4", "8", "0.5", "2.5", " 4 "])
def test_cpu_limit_override_from_environment_is_used(
    recorded_docker_runs: dict[str, Any], monkeypatch: pytest.MonkeyPatch, configured: str
) -> None:
    monkeypatch.setenv("HOLON_CONTAINER_CPU_LIMIT", configured)

    docker_argv = _launch_executor(recorded_docker_runs)
    assert f"--cpus={configured.strip()}" in docker_argv


def test_blank_cpu_limit_falls_back_to_default(
    recorded_docker_runs: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOLON_CONTAINER_CPU_LIMIT", "   ")

    docker_argv = _launch_executor(recorded_docker_runs)
    assert "--cpus=2" in docker_argv


def test_explicit_cpu_limit_wins_over_environment(
    recorded_docker_runs: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOLON_CONTAINER_CPU_LIMIT", "8")

    docker_argv = _launch_executor(recorded_docker_runs, cpu_limit="4")
    assert "--cpus=4" in docker_argv
    assert "--cpus=8" not in docker_argv


@pytest.mark.parametrize("configured", ["lots", "0", "0.0", "-1", "nan", "inf", "1e3", "0x2", "4 g", "+2"])
def test_invalid_cpu_limit_refuses_launch_before_docker_run(
    recorded_docker_runs: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    configured: str,
) -> None:
    monkeypatch.setenv("HOLON_CONTAINER_CPU_LIMIT", configured)

    assert _run_executor() == 1
    assert recorded_docker_runs["runs"] == []
    stderr = capsys.readouterr().err
    assert "HOLON_CONTAINER_CPU_LIMIT" in stderr
    assert repr(configured) in stderr


@pytest.mark.parametrize("configured", ["lots", "0", "-1g", "1.5g", "4t"])
def test_invalid_memory_limit_refuses_launch_before_docker_run(
    recorded_docker_runs: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    configured: str,
) -> None:
    monkeypatch.setenv("HOLON_CONTAINER_MEMORY_LIMIT", configured)

    assert _run_executor() == 1
    assert recorded_docker_runs["runs"] == []
    stderr = capsys.readouterr().err
    assert "HOLON_CONTAINER_MEMORY_LIMIT" in stderr
    assert repr(configured) in stderr


@pytest.mark.parametrize(("role", "image_name", "agent_id"), _ROLE_CONTAINERS)
def test_every_role_container_env_caps_xdist_workers(
    recorded_docker_runs: dict[str, Any], tmp_path: Path, role: str, image_name: str, agent_id: str
) -> None:
    intent_path = tmp_path / "intent.json"
    intent_path.write_text("{}", encoding="utf-8")

    exit_code = containers.run_docker_container(
        role, image_name, ["--example"], agent_id=agent_id, target_worktree=_WORKTREE, intent_file=str(intent_path)
    )

    assert exit_code == 0
    [docker_argv] = recorded_docker_runs["runs"]
    assert "PYTEST_XDIST_AUTO_NUM_WORKERS=3" in docker_argv
    unpinned_env = container_env.forwarded_env(role, agent_id, pin_workspace=False)
    assert unpinned_env["PYTEST_XDIST_AUTO_NUM_WORKERS"] == "3"
    assert "UV_FROZEN" not in unpinned_env


def test_xdist_workers_override_is_forwarded(
    recorded_docker_runs: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOLON_CONTAINER_XDIST_WORKERS", "2")

    docker_argv = _launch_executor(recorded_docker_runs)
    assert "PYTEST_XDIST_AUTO_NUM_WORKERS=2" in docker_argv
    assert "PYTEST_XDIST_AUTO_NUM_WORKERS=3" not in docker_argv


@pytest.mark.parametrize(("memory_limit", "workers"), [("6g", "4"), ("2g", "1")])
def test_unset_xdist_workers_follow_the_memory_limit(
    recorded_docker_runs: dict[str, Any], monkeypatch: pytest.MonkeyPatch, memory_limit: str, workers: str
) -> None:
    monkeypatch.setenv("HOLON_CONTAINER_MEMORY_LIMIT", memory_limit)

    docker_argv = _launch_executor(recorded_docker_runs)
    assert f"--memory={memory_limit}" in docker_argv
    assert f"PYTEST_XDIST_AUTO_NUM_WORKERS={workers}" in docker_argv


@pytest.mark.parametrize("configured", ["0", "-3", "two", "2.5"])
def test_invalid_xdist_workers_refuses_launch_before_docker_run(
    recorded_docker_runs: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    configured: str,
) -> None:
    monkeypatch.setenv("HOLON_CONTAINER_XDIST_WORKERS", configured)

    assert _run_executor() == 1
    assert recorded_docker_runs["runs"] == []
    stderr = capsys.readouterr().err
    assert "HOLON_CONTAINER_XDIST_WORKERS" in stderr
    assert repr(configured) in stderr


@pytest.mark.parametrize(("configured_workers", "workers"), [("2", 2), ("", 3)])
def test_forwarded_xdist_cap_limits_a_real_pytest_auto_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, configured_workers: str, workers: int
) -> None:
    monkeypatch.setenv("HOLON_CONTAINER_XDIST_WORKERS", configured_workers)
    monkeypatch.delenv("HOLON_CONTAINER_MEMORY_LIMIT", raising=False)
    monkeypatch.setattr(container_env.mounts, "resolve_github_token", lambda: (None, "none"))
    forwarded = container_env.forwarded_env("executor", "codex", pin_workspace=False)
    test_module = tmp_path / "test_three.py"
    test_bodies = (f"def test_{name}():\n    pass\n" for name in ("one", "two", "three"))
    test_module.write_text("\n\n".join(test_bodies), encoding="utf-8")
    child_env = {key: value for key, value in os.environ.items() if not key.startswith(_XDIST_IDENTITY_PREFIXES)}
    child_env["PYTEST_XDIST_AUTO_NUM_WORKERS"] = forwarded["PYTEST_XDIST_AUTO_NUM_WORKERS"]

    completed = subprocess.run(
        [sys.executable, "-m", "pytest", "-n", "auto", "-p", "no:cacheprovider", "--rootdir", str(tmp_path)],
        cwd=tmp_path,
        env=child_env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )

    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert f"{workers} workers" in completed.stdout
    assert "3 passed" in completed.stdout
