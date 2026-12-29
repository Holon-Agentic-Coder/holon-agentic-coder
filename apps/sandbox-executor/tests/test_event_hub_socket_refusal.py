from __future__ import annotations

import io
import logging
import os
import shutil
import socket
import subprocess
import sys
import tempfile
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace

import pytest
from sandbox_executor import git_flow
from sandbox_executor.env_registry import ENVIRONMENT_VARIABLES
from sandbox_executor.launcher import containers, event_hub_relay, mounts, run_tracking

WORKTREE = "/work/flow-refusal"
CONTAINER_SOCKET_ENV = "HOLON_EVENT_HUB_SOCKET=/run/holon/event-hub.sock"
RELAY_ID = "relay-cid"
PLATFORMS = ("linux", "darwin")


@dataclass
class EngineSpy:
    home: Path
    monkeypatch: pytest.MonkeyPatch
    calls: list[list[str]] = field(default_factory=list)
    role_runs: list[list[str]] = field(default_factory=list)
    role_env: list[str] = field(default_factory=list)
    sockets: list[socket.socket] = field(default_factory=list)
    on_volume_create: Callable[[], None] | None = None
    role_outcome: int = 0
    clock: float = 0.0

    @property
    def holon_dir(self) -> Path:
        return self.home / ".holon"

    @property
    def socket_path(self) -> Path:
        return self.holon_dir / "event-hub.sock"

    def bind_unix_socket(self, path: Path) -> Path:
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        listener.bind(str(path))
        self.sockets.append(listener)
        return path

    def verbs(self) -> list[str]:
        return [_verb(call) for call in self.calls if call[:1] == ["docker"]]

    def all_engine_args(self) -> list[str]:
        docker_args = [arg for call in self.calls for arg in call]
        role_args = [arg for call in self.role_runs for arg in call]
        return docker_args + role_args + list(self.role_env)


def _verb(cmd: list[str]) -> str:
    return f"{cmd[1]} {cmd[2]}" if cmd[1] == "volume" else cmd[1]


def _read_role_env(cmd: list[str]) -> list[str]:
    env_lines: list[str] = []
    if "--env-file" in cmd:
        env_lines = Path(cmd[cmd.index("--env-file") + 1]).read_text(encoding="utf-8").splitlines()
    return env_lines + [cmd[i + 1] for i, arg in enumerate(cmd[:-1]) if arg == "-e"]


def _fake_docker_run(spy: EngineSpy, cmd: list[str]) -> subprocess.CompletedProcess[str]:
    spy.calls.append(list(cmd))
    verb = _verb(cmd) if cmd[:1] == ["docker"] else ""
    if verb == "volume create" and spy.on_volume_create is not None:
        spy.on_volume_create()
    stdout = {"run": f"{RELAY_ID}\n", "inspect": "true\n"}.get(verb, "")
    return subprocess.CompletedProcess(cmd, 0, stdout, "")


def _fake_role_run(spy: EngineSpy, cmd: list[str]) -> int:
    spy.role_runs.append(list(cmd))
    spy.role_env = _read_role_env(cmd)
    return spy.role_outcome


@pytest.fixture
def spy(monkeypatch: pytest.MonkeyPatch) -> Iterator[EngineSpy]:
    home = Path(tempfile.mkdtemp(prefix="eh-", dir="/tmp"))
    state = EngineSpy(home, monkeypatch)
    for name in [variable.name for variable in ENVIRONMENT_VARIABLES] + ["GITHUB_TOKEN", "GH_TOKEN"]:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(sys, "stdin", io.StringIO())
    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}" if name == "docker" else None)
    monkeypatch.setattr(git_flow, "sandbox_worktree_mounts", lambda target, mountpoint, role="": ["-v", f"{target}:x"])
    monkeypatch.setattr(subprocess, "run", lambda cmd, *a, **k: _fake_docker_run(state, cmd))
    monkeypatch.setattr(run_tracking, "run_tracked", lambda cmd, env=None: _fake_role_run(state, cmd))
    monkeypatch.setattr(
        event_hub_relay,
        "time",
        SimpleNamespace(
            monotonic=lambda: state.clock,
            sleep=lambda seconds: setattr(state, "clock", state.clock + seconds),
        ),
    )
    yield state
    for listener in state.sockets:
        listener.close()
    shutil.rmtree(home, ignore_errors=True)


def _launch(spy: EngineSpy, platform: str) -> int:
    spy.monkeypatch.setattr(sys, "platform", platform)
    return containers.run_docker_container(
        "executor", "holon/agent-codex", ["exec-branch"], agent_id="codex", target_worktree=WORKTREE
    )


def _warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [record.getMessage() for record in caplog.records if record.levelno == logging.WARNING]


def _assert_refused_without_hub(spy: EngineSpy, forbidden_substrings: tuple[str, ...] = ()) -> None:
    assert len(spy.role_runs) == 1
    assert "--mount" not in spy.role_runs[0]
    assert not any(line.startswith("HOLON_EVENT_HUB_SOCKET=") for line in spy.role_env)
    assert not {"run", "volume create", "ps", "volume ls"} & set(spy.verbs())
    all_args = spy.all_engine_args()
    for forbidden in forbidden_substrings:
        assert not any(forbidden in arg for arg in all_args)


@pytest.mark.parametrize("platform", PLATFORMS)
def test_symlink_to_another_real_unix_socket_is_refused(
    spy: EngineSpy, caplog: pytest.LogCaptureFixture, platform: str
):
    target = spy.bind_unix_socket(spy.home / "other.sock")
    spy.holon_dir.mkdir()
    spy.socket_path.symlink_to(target)
    spy.role_outcome = 7
    with caplog.at_level(logging.WARNING, logger=event_hub_relay.__name__):
        assert _launch(spy, platform) == 7
    _assert_refused_without_hub(spy, (str(spy.socket_path), str(target), target.name))
    warnings = _warnings(caplog)
    assert len(warnings) == 1
    assert "symbolic link" in warnings[0].lower()


@pytest.mark.parametrize("platform", PLATFORMS)
def test_dangling_symlink_is_refused_with_one_warning(spy: EngineSpy, caplog: pytest.LogCaptureFixture, platform: str):
    target = spy.home / "missing.sock"
    spy.holon_dir.mkdir()
    spy.socket_path.symlink_to(target)
    spy.role_outcome = 3
    with caplog.at_level(logging.WARNING, logger=event_hub_relay.__name__):
        assert _launch(spy, platform) == 3
    _assert_refused_without_hub(spy, (str(spy.socket_path), str(target), target.name))
    warnings = _warnings(caplog)
    assert len(warnings) == 1
    assert "symbolic link" in warnings[0].lower()


@pytest.mark.parametrize("platform", PLATFORMS)
def test_symlinked_holon_directory_is_refused(spy: EngineSpy, caplog: pytest.LogCaptureFixture, platform: str):
    real_dir = spy.home / "real-holon"
    real_dir.mkdir()
    target_socket = spy.bind_unix_socket(real_dir / "event-hub.sock")
    spy.holon_dir.symlink_to(real_dir)
    spy.role_outcome = 2
    with caplog.at_level(logging.WARNING, logger=event_hub_relay.__name__):
        assert _launch(spy, platform) == 2
    _assert_refused_without_hub(spy, (str(spy.holon_dir), str(real_dir), str(target_socket)))
    warnings = _warnings(caplog)
    assert len(warnings) == 1
    assert "symbolic link" in warnings[0].lower()


@pytest.mark.parametrize("platform", PLATFORMS)
@pytest.mark.parametrize("kind", ["regular-file", "directory", "fifo"])
def test_non_socket_entries_give_no_hub_and_role_runs(
    spy: EngineSpy, caplog: pytest.LogCaptureFixture, platform: str, kind: str
):
    spy.holon_dir.mkdir()
    if kind == "regular-file":
        spy.socket_path.write_text("not a socket", encoding="utf-8")
    elif kind == "directory":
        spy.socket_path.mkdir()
    else:
        os.mkfifo(spy.socket_path)
    with caplog.at_level(logging.WARNING, logger=event_hub_relay.__name__):
        assert _launch(spy, platform) == 0
    _assert_refused_without_hub(spy, (str(spy.socket_path),))
    assert _warnings(caplog) == []


@pytest.mark.parametrize("platform", PLATFORMS)
@pytest.mark.parametrize("create_dir", [False, True])
def test_missing_path_or_holon_dir_stays_silent(
    spy: EngineSpy, caplog: pytest.LogCaptureFixture, platform: str, create_dir: bool
):
    if create_dir:
        spy.holon_dir.mkdir()
    with caplog.at_level(logging.WARNING, logger=event_hub_relay.__name__):
        assert _launch(spy, platform) == 0
    _assert_refused_without_hub(spy)
    assert _warnings(caplog) == []
    assert spy.holon_dir.exists() is create_dir


@pytest.mark.parametrize("platform", PLATFORMS)
def test_real_unix_socket_keeps_existing_behaviour(
    spy: EngineSpy, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, platform: str
):
    spy.holon_dir.mkdir()
    spy.bind_unix_socket(spy.socket_path)
    monkeypatch.setattr(mounts, "ROLE_CONTAINER_UID", os.lstat(spy.socket_path).st_uid)
    with caplog.at_level(logging.WARNING, logger=event_hub_relay.__name__):
        assert _launch(spy, platform) == 0
    assert _warnings(caplog) == []
    assert CONTAINER_SOCKET_ENV in spy.role_env
    if platform == "linux":
        expected = f"type=bind,source={spy.socket_path},target=/run/holon/event-hub.sock,readonly"
        argv = spy.role_runs[0]
        assert argv[argv.index("--mount") : argv.index("--mount") + 2] == ["--mount", expected]
        assert not {"run", "volume create"} & set(spy.verbs())
    else:
        relay_run = next(call for call in spy.calls if call[:3] == ["docker", "run", "-d"])
        volume = next(call for call in spy.calls if call[1:3] == ["volume", "create"])[-1]
        assert f"type=bind,source={spy.socket_path},target=/run/holon-host/event-hub.sock,readonly" in relay_run
        assert f"type=volume,source={volume},target=/run/holon,readonly" in spy.role_runs[0]


def test_darwin_relay_recheck_refuses_symlink_swap_and_removes_volume(spy: EngineSpy, caplog: pytest.LogCaptureFixture):
    spy.holon_dir.mkdir()
    spy.bind_unix_socket(spy.socket_path)
    swapped_target = spy.bind_unix_socket(spy.home / "swapped.sock")

    def swap_to_symlink() -> None:
        spy.socket_path.unlink()
        spy.socket_path.symlink_to(swapped_target)

    spy.on_volume_create = swap_to_symlink
    spy.role_outcome = 5
    with caplog.at_level(logging.WARNING, logger=event_hub_relay.__name__):
        assert _launch(spy, "darwin") == 5
    assert "run" not in spy.verbs()
    assert spy.verbs()[-1] == "volume rm"
    assert "--mount" not in spy.role_runs[0]
    assert not any(line.startswith("HOLON_EVENT_HUB_SOCKET=") for line in spy.role_env)
    all_args = spy.all_engine_args()
    assert not any(str(spy.socket_path) in arg or str(swapped_target) in arg for arg in all_args)
    warnings = _warnings(caplog)
    assert len(warnings) == 1
    assert "symbolic link" in warnings[0].lower()
