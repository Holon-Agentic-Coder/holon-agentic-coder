from __future__ import annotations

import itertools
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.agent_runner import (
    CONFLICT_RESOLVER_ROLE,
    EXECUTOR_ROLE,
    INTENT_CREATOR_ROLE,
    PLANNER_ROLE,
    REVIEW_LOOP_ROLE,
)
from sandbox_executor.flow.checkpoint_discovery import get_default_checkpoint_path
from sandbox_executor.flow.trusted_widenings import _TRUSTED_STATE_DIR
from sandbox_executor.launcher.role_dispatch import dispatch_role_agent

from tests.test_host_worktree_sandbox import _host_writable, create_flow_worktree, prepare_sandbox_repo

FLOW_ROLES = (INTENT_CREATOR_ROLE, PLANNER_ROLE, EXECUTOR_ROLE, REVIEW_LOOP_ROLE, CONFLICT_RESOLVER_ROLE)
RESULT_FILE_ROLES = (REVIEW_LOOP_ROLE, CONFLICT_RESOLVER_ROLE)
FLOW_SLUG = "mounted-flow"
BIND_SOURCE_KEYS = ("source", "src")
BIND_TARGET_KEYS = ("target", "destination", "dst")


@pytest.fixture
def flow_worktree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory) -> Path:
    home = tmp_path / "home"
    session_dir = home / ".config" / "claude"
    session_dir.mkdir(parents=True)
    (session_dir / "session.json").write_text("{}", encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    return create_flow_worktree(prepare_sandbox_repo(tmp_path, monkeypatch, tmp_path_factory))


def _launch_options(role: str, worktree: Path, tmp_path: Path) -> dict[str, Any]:
    options: dict[str, Any] = {"target_worktree": str(worktree)}
    if role == INTENT_CREATOR_ROLE:
        intent_file = tmp_path / "intent.json"
        intent_file.write_text("{}", encoding="utf-8")
        options["intent_file"] = str(intent_file)
    if role in RESULT_FILE_ROLES:
        options["result_file"] = str(tmp_path / "result.json")
    return options


def _role_docker_run(role: str, worktree: Path, tmp_path: Path) -> list[str]:
    docker_commands: list[list[str]] = []
    real_run = subprocess.run
    real_which = shutil.which

    def answer_docker(cmd: Any, *args: Any, **kwargs: Any) -> Any:
        if list(cmd[:1]) != ["docker"]:
            return real_run(cmd, *args, **kwargs)
        docker_commands.append(list(cmd))
        return subprocess.CompletedProcess(list(cmd), 0, "", "")

    def docker_is_installed(name: str, *args: Any, **kwargs: Any) -> str | None:
        return "/usr/bin/docker" if name == "docker" else real_which(name, *args, **kwargs)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(subprocess, "run", answer_docker)
        mp.setattr(shutil, "which", docker_is_installed)
        exit_code = dispatch_role_agent(
            role,
            "claude-agent",
            "claude-opus-5-5",
            ["branch", "agent", "model"],
            **_launch_options(role, worktree, tmp_path),
        )
    assert exit_code == 0
    role_runs = [cmd for cmd in docker_commands if cmd[:2] == ["docker", "run"]]
    assert len(role_runs) == 1, docker_commands
    return role_runs[0]


def _bind_mount_pair(mount_option: str) -> str | None:
    fields = dict(part.partition("=")[::2] for part in mount_option.split(","))
    if fields.get("type", "bind") != "bind":
        return None
    source = next(fields[key] for key in BIND_SOURCE_KEYS if key in fields)
    target = next(fields[key] for key in BIND_TARGET_KEYS if key in fields)
    read_only = "readonly" in fields or "ro" in fields
    return f"{source}:{target}:ro" if read_only else f"{source}:{target}"


def _host_mount_args(docker_run: list[str]) -> list[str]:
    pairs: list[str] = []
    for option, value in itertools.pairwise(docker_run):
        if option in ("-v", "--volume"):
            pairs.append(value)
        elif option == "--mount" and (pair := _bind_mount_pair(value)) is not None:
            pairs.append(pair)
    assert not [arg for arg in docker_run if arg.startswith(("--volume=", "--mount=", "--volumes-from"))], docker_run
    return [arg for pair in pairs for arg in ("-v", pair)]


def _mounted_host_paths(mount_args: list[str]) -> list[str]:
    return [os.path.realpath(pair.split(":")[0]) for pair in mount_args[1::2]]


def _covers_or_lies_inside(mounted: str, directory: str) -> bool:
    return mounted == directory or mounted.startswith(directory + os.sep) or directory.startswith(mounted + os.sep)


@pytest.mark.parametrize("role", FLOW_ROLES)
def test_a_role_container_can_write_its_flow_checkpoint_and_reaches_no_host_record(
    role: str, flow_worktree: Path, tmp_path: Path
) -> None:
    checkpoint = get_default_checkpoint_path(str(flow_worktree), FLOW_SLUG)
    common_git_config = flow_worktree.parent / "repo" / ".git" / "config"
    record_dir = os.path.realpath(os.path.expanduser(_TRUSTED_STATE_DIR))

    mount_args = _host_mount_args(_role_docker_run(role, flow_worktree, tmp_path))

    assert _host_writable(mount_args, checkpoint)
    assert common_git_config.is_file()
    assert not _host_writable(mount_args, str(common_git_config))
    reaching = [mounted for mounted in _mounted_host_paths(mount_args) if _covers_or_lies_inside(mounted, record_dir)]
    assert reaching == []
