from __future__ import annotations

import io
import logging
import os
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from sandbox_executor import cli, git_flow
from sandbox_executor.launcher import run_tracking
from sandbox_executor.launcher.antigravity_mounts import ANTIGRAVITY_WRITABLE_TMPFS

from tests.env_file_capture import DockerEnvFileRecorder

_ANTIGRAVITY_CLI_CONTAINER_DIR = "/home/holon/.gemini/antigravity-cli"
_MISSING_SESSION_REFUSAL = "Missing Antigravity sandbox session directory on macOS"
_SYNTHETIC_WORKTREE = "/work/flow-demo"


def _docker_run_argv(runs: list[list[str]]) -> list[str]:
    (argv,) = [run for run in runs if run[:2] == ["docker", "run"]]
    return argv


def _flag_values(argv: list[str], flag: str) -> list[str]:
    return [argv[index + 1] for index in range(len(argv) - 1) if argv[index] == flag]


def _volume_targets(argv: list[str]) -> list[str]:
    return [value.split(":", 1)[1].split(":", 1)[0] for value in _flag_values(argv, "-v")]


def _fake_worktree_mounts(target: str | None, mountpoint: str, role: str = "review-loop") -> list[str]:
    if target is None:
        raise RuntimeError("needs an explicit target worktree")
    return ["-v", f"{target}:{mountpoint}"]


@pytest.fixture
def launch_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    home = tmp_path / "home"
    home.mkdir()
    for key in list(os.environ):
        if key.startswith("HOLON_"):
            monkeypatch.delenv(key)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(sys, "stdin", io.StringIO())
    monkeypatch.setattr(logging.getLogger("sandbox_executor"), "handlers", [])
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/docker" if name == "docker" else None)
    monkeypatch.setattr(subprocess, "run", DockerEnvFileRecorder())
    monkeypatch.setattr(git_flow, "sandbox_worktree_mounts", _fake_worktree_mounts)
    recorded: list[list[str]] = []

    def _record_run_tracked(cmd, env=None, stdin_payload=None) -> int:
        recorded.append(list(cmd))
        return 0

    monkeypatch.setattr(run_tracking, "run_tracked", _record_run_tracked)
    return SimpleNamespace(recorded=recorded)


def _launch_intent_creator(launch_env: SimpleNamespace, tmp_path: Path) -> int:
    intent_file = tmp_path / "intent.json"
    intent_file.write_text("{}", encoding="utf-8")
    return cli.run_docker_container(
        "intent-creator",
        "holon/agent-antigravity",
        ["agy"],
        agent_id="antigravity",
        target_worktree=_SYNTHETIC_WORKTREE,
        intent_file=str(intent_file),
    )


def test_intent_creator_darwin_with_a_session_dir_launches_without_session_mounts(
    launch_env: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_dir = tmp_path / "antigravity-session"
    session_dir.mkdir()
    monkeypatch.setenv("HOLON_ANTIGRAVITY_SESSION_DIR", str(session_dir))

    assert _launch_intent_creator(launch_env, tmp_path) == 0

    argv = _docker_run_argv(launch_env.recorded)
    assert "--tmpfs" not in argv
    assert _ANTIGRAVITY_CLI_CONTAINER_DIR not in _volume_targets(argv)
    assert f"{session_dir}:{_ANTIGRAVITY_CLI_CONTAINER_DIR}:ro" not in argv


def test_intent_creator_darwin_without_a_session_dir_never_refuses(
    launch_env: SimpleNamespace, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    missing_session = str(tmp_path / "home" / ".holon" / "sessions" / "antigravity")

    assert _launch_intent_creator(launch_env, tmp_path) == 0

    argv = _docker_run_argv(launch_env.recorded)
    assert "--tmpfs" not in argv
    captured = capsys.readouterr()
    assert _MISSING_SESSION_REFUSAL not in captured.out + captured.err
    assert missing_session not in captured.out + captured.err


def test_planner_darwin_keeps_the_antigravity_session_mounts(
    launch_env: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_dir = tmp_path / "antigravity-session"
    session_dir.mkdir()
    monkeypatch.setenv("HOLON_ANTIGRAVITY_SESSION_DIR", str(session_dir))

    code = cli.run_docker_container(
        "planner",
        "holon/agent-antigravity",
        ["agy"],
        agent_id="antigravity",
        target_worktree=_SYNTHETIC_WORKTREE,
    )

    assert code == 0
    argv = _docker_run_argv(launch_env.recorded)
    assert f"{session_dir}:{_ANTIGRAVITY_CLI_CONTAINER_DIR}:ro" in argv
    assert _flag_values(argv, "--tmpfs") == list(ANTIGRAVITY_WRITABLE_TMPFS)
