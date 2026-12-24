from __future__ import annotations

import io
import logging
import os
import shutil
import socket
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_executor import git_flow
from sandbox_executor.env_registry import ENVIRONMENT_VARIABLES
from sandbox_executor.launcher import containers, event_hub_relay, mounts, run_tracking

WORKTREE = "/work/flow-x"
ROLES = ("intent-creator", "planner", "executor", "review-loop", "conflict-resolver")
FORBIDDEN_ROLE_FLAGS = ("--group-add", "--user", "--cap-add", "--privileged")
CONTAINER_SOCKET_ENV = "HOLON_EVENT_HUB_SOCKET=/run/holon/event-hub.sock"
GH_TOKEN_VALUE = "gh-token-value-" + "z" * 20
RELAY_ID = "relay-cid"


@dataclass
class HubEnv:
    home: Path
    monkeypatch: pytest.MonkeyPatch
    calls: list[list[str]] = field(default_factory=list)
    role_runs: list[list[str]] = field(default_factory=list)
    role_env: list[str] = field(default_factory=list)
    script: dict[str, Any] = field(default_factory=dict)
    role_outcome: Any = 0
    clock: float = 0.0

    @property
    def socket_path(self) -> Path:
        return self.home / ".holon" / "event-hub.sock"

    def verbs(self) -> list[str]:
        return [_verb(call) for call in self.calls if call[:1] == ["docker"]]


def _verb(cmd: list[str]) -> str:
    return f"{cmd[1]} {cmd[2]}" if cmd[1] == "volume" else cmd[1]


def _default_result(cmd: list[str]) -> subprocess.CompletedProcess[str]:
    stdout = {"run": f"{RELAY_ID}\n", "inspect": "true\n"}.get(_verb(cmd), "") if cmd[:1] == ["docker"] else ""
    return subprocess.CompletedProcess(cmd, 0, stdout, "")


def _role_env(cmd: list[str]) -> list[str]:
    env_lines: list[str] = []
    if "--env-file" in cmd:
        env_lines = Path(cmd[cmd.index("--env-file") + 1]).read_text(encoding="utf-8").splitlines()
    return env_lines + [cmd[i + 1] for i, arg in enumerate(cmd[:-1]) if arg == "-e"]


@pytest.fixture
def hub(monkeypatch: pytest.MonkeyPatch) -> Iterator[HubEnv]:
    home = Path(tempfile.mkdtemp(prefix="eh-", dir="/tmp"))
    state = HubEnv(home, monkeypatch)
    for name in [variable.name for variable in ENVIRONMENT_VARIABLES] + ["GITHUB_TOKEN", "GH_TOKEN"]:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(sys, "stdin", io.StringIO())
    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}" if name == "docker" else None)
    monkeypatch.setattr(git_flow, "sandbox_worktree_mounts", lambda target, mountpoint, role="": ["-v", f"{target}:x"])
    monkeypatch.setattr(subprocess, "run", lambda cmd, *a, **k: _scripted_run(state, cmd))
    monkeypatch.setattr(run_tracking, "run_tracked", lambda cmd, env=None: _role_run(state, cmd))
    monkeypatch.setattr(event_hub_relay, "time", SimpleNamespace(monotonic=lambda: state.clock, sleep=_sleeper(state)))
    yield state
    shutil.rmtree(home, ignore_errors=True)


def _sleeper(state: HubEnv) -> Any:
    def sleep(seconds: float) -> None:
        state.clock += seconds

    return sleep


def _scripted_run(state: HubEnv, cmd: list[str]) -> subprocess.CompletedProcess[str]:
    state.calls.append(list(cmd))
    outcome = state.script.get(_verb(cmd)) if cmd[:1] == ["docker"] else None
    if isinstance(outcome, BaseException):
        raise outcome
    return subprocess.CompletedProcess(cmd, *outcome) if outcome is not None else _default_result(cmd)


def _role_run(state: HubEnv, cmd: list[str]) -> int:
    state.role_runs.append(list(cmd))
    state.role_env = _role_env(cmd)
    if isinstance(state.role_outcome, BaseException):
        raise state.role_outcome
    return state.role_outcome


@pytest.fixture
def hub_socket(hub: HubEnv) -> Iterator[HubEnv]:
    hub.socket_path.parent.mkdir()
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(str(hub.socket_path))
    yield hub
    listener.close()


def _launch(hub: HubEnv, platform: str, role: str = "executor", **options: Any) -> int:
    hub.monkeypatch.setattr(sys, "platform", platform)
    if role == "intent-creator" and "intent_file" not in options:
        intent = hub.home / "intent.json"
        intent.write_text("{}", encoding="utf-8")
        options["intent_file"] = str(intent)
    return containers.run_docker_container(
        role, "holon/agent-codex", ["exec-branch"], agent_id="codex", target_worktree=WORKTREE, **options
    )


def _warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [record.getMessage() for record in caplog.records if record.levelno == logging.WARNING]


def _assert_no_hub(hub: HubEnv) -> None:
    argv = hub.role_runs[-1]
    assert "--mount" not in argv
    assert not any(line.startswith("HOLON_EVENT_HUB_SOCKET=") for line in hub.role_env)


def test_linux_socket_owned_by_the_role_uid_is_bound_read_only(hub_socket, monkeypatch):
    monkeypatch.setattr(mounts, "ROLE_CONTAINER_UID", os.stat(hub_socket.socket_path).st_uid)
    assert _launch(hub_socket, "linux") == 0
    target = f"type=bind,source={hub_socket.socket_path},target=/run/holon/event-hub.sock,readonly"
    argv = hub_socket.role_runs[0]
    assert argv[argv.index("--mount") : argv.index("--mount") + 2] == ["--mount", target]
    assert CONTAINER_SOCKET_ENV in hub_socket.role_env
    assert not {"run", "volume create", "exec"} & set(hub_socket.verbs())


def test_linux_socket_owned_by_another_uid_warns_once_and_the_role_runs(hub_socket, monkeypatch, caplog):
    owner = os.stat(hub_socket.socket_path).st_uid
    monkeypatch.setattr(mounts, "ROLE_CONTAINER_UID", owner + 1)
    hub_socket.role_outcome = 3
    with caplog.at_level(logging.WARNING):
        assert _launch(hub_socket, "linux") == 3
    _assert_no_hub(hub_socket)
    hub_warnings = [message for message in _warnings(caplog) if "event hub" in message.lower()]
    assert len(hub_warnings) == 1
    assert f"uid {owner}" in hub_warnings[0] and f"uid {owner + 1}" in hub_warnings[0]


@pytest.mark.parametrize("owner_uid", [0, 501])
def test_owner_uid_rule_refuses_other_owners_with_one_warning(owner_uid, caplog):
    fake_socket = SimpleNamespace(stat=lambda: SimpleNamespace(st_uid=owner_uid), __str__=lambda: "/s.sock")
    with caplog.at_level(logging.WARNING, logger=mounts.__name__):
        assert mounts.event_hub_socket_mount(fake_socket) == []  # type: ignore[arg-type]
    assert len(_warnings(caplog)) == 1
    assert f"uid {owner_uid}" in _warnings(caplog)[0] and "uid 1000" in _warnings(caplog)[0]


def test_owner_uid_rule_binds_a_uid_1000_socket():
    fake_socket = SimpleNamespace(stat=lambda: SimpleNamespace(st_uid=1000))
    args = mounts.event_hub_socket_mount(fake_socket)  # type: ignore[arg-type]
    assert args[0] == "--mount" and args[1].endswith(",target=/run/holon/event-hub.sock,readonly")


@pytest.mark.parametrize("platform", ["linux", "darwin"])
@pytest.mark.parametrize("kind", ["absent", "directory", "regular-file"])
def test_no_socket_means_no_mount_relay_volume_or_variable(hub, platform, kind):
    hub.socket_path.parent.mkdir()
    if kind == "directory":
        hub.socket_path.mkdir()
    elif kind == "regular-file":
        hub.socket_path.write_text("", encoding="utf-8")
    before = sorted(os.listdir(hub.socket_path.parent))
    assert _launch(hub, platform) == 0
    _assert_no_hub(hub)
    assert not {"run", "volume create", "ps", "volume ls"} & set(hub.verbs())
    assert sorted(os.listdir(hub.socket_path.parent)) == before


def test_absent_holon_directory_is_never_created(hub):
    assert _launch(hub, "darwin") == 0
    assert not (hub.home / ".holon").exists()


@pytest.mark.parametrize("platform", ["linux", "darwin"])
@pytest.mark.parametrize("role", ROLES)
def test_role_containers_gain_no_permission_and_no_host_socket(hub_socket, monkeypatch, platform, role):
    monkeypatch.setattr(mounts, "ROLE_CONTAINER_UID", os.stat(hub_socket.socket_path).st_uid)
    assert _launch(hub_socket, platform, role) == 0
    argv = hub_socket.role_runs[0]
    assert not set(FORBIDDEN_ROLE_FLAGS) & set(argv)
    assert [arg for arg in argv if arg.startswith("--security-opt")] == ["--security-opt=no-new-privileges"]
    assert not any("event-hub-ctl.sock" in arg for arg in argv)
    holon_dir_args = [arg for arg in argv if str(hub_socket.home / ".holon") in arg]
    assert holon_dir_args == ([] if platform == "darwin" else [argv[argv.index("--mount") + 1]])
    assert CONTAINER_SOCKET_ENV in hub_socket.role_env


@pytest.mark.parametrize("with_socket", [False, True])
def test_gh_token_and_a_host_socket_variable_are_never_forwarded(request, monkeypatch, with_socket):
    hub = request.getfixturevalue("hub_socket" if with_socket else "hub")
    monkeypatch.setenv("GH_TOKEN", GH_TOKEN_VALUE)
    monkeypatch.setenv("HOLON_EVENT_HUB_SOCKET", "/evil")
    assert _launch(hub, "darwin") == 0
    assert not any(item.split("=", 1)[0] == "GH_TOKEN" for item in hub.role_runs[0] + hub.role_env)
    assert not any(GH_TOKEN_VALUE in item for item in hub.role_runs[0])
    assert [line for line in hub.role_env if GH_TOKEN_VALUE in line] == [f"GITHUB_TOKEN={GH_TOKEN_VALUE}"]
    assert not any("/evil" in item for item in hub.role_runs[0] + hub.role_env)
    assert (CONTAINER_SOCKET_ENV in hub.role_env) is with_socket


def test_darwin_relay_runs_with_exactly_the_hardened_arguments(hub_socket):
    run_tracking.start_run("x", "abc123")
    try:
        assert _launch(hub_socket, "darwin") == 0
    finally:
        run_tracking.end_run()
    relay_run = next(call for call in hub_socket.calls if call[:3] == ["docker", "run", "-d"])
    volume = next(call for call in hub_socket.calls if call[1:3] == ["volume", "create"])[-1]
    assert relay_run == [
        *("docker", "run", "-d", "--rm", "--pull=never"),
        *("--name", "holon-x-event-hub-relay-abc123-2", "--label", "holon.flow.run=abc123"),
        *("--label", f"holon.event-hub.relay={os.getpid()}"),
        *("--network", "none", "--read-only", "--cap-drop=ALL", "--security-opt=no-new-privileges"),
        *("--group-add", "0", "--user", "1000:1000"),
        *("--memory=64m", "--memory-swap=64m", "--cpus=0.25", "--pids-limit=64"),
        *("--mount", f"type=bind,source={hub_socket.socket_path},target=/run/holon-host/event-hub.sock,readonly"),
        *("--mount", f"type=volume,source={volume},target=/run/holon"),
        *("--entrypoint", "/usr/local/bin/python3", "holon/agent-codex"),
        *("-m", "sandbox_executor.orchestration.event_hub_relay"),
    ]
    role_argv = hub_socket.role_runs[0]
    assert f"type=volume,source={volume},target=/run/holon,readonly" in role_argv


def _assert_relay_removed_last(hub: HubEnv) -> None:
    volume = next(call for call in hub.calls if call[1:3] == ["volume", "create"])[-1]
    assert hub.calls[-2:] == [["docker", "rm", "-f", RELAY_ID], ["docker", "volume", "rm", volume]]


@pytest.mark.parametrize("outcome", [0, 1, run_tracking.ADMISSION_REFUSED_EXIT_CODE])
def test_relay_is_removed_after_every_role_exit_code(hub_socket, outcome):
    hub_socket.role_outcome = outcome
    assert _launch(hub_socket, "darwin") == outcome
    _assert_relay_removed_last(hub_socket)


@pytest.mark.parametrize("error", [RuntimeError("boom"), KeyboardInterrupt()])
def test_relay_is_removed_when_the_launch_raises(hub_socket, error):
    hub_socket.role_outcome = error
    with pytest.raises(type(error)):
        _launch(hub_socket, "darwin")
    _assert_relay_removed_last(hub_socket)


def test_relay_is_removed_when_the_launch_aborts(hub_socket):
    assert _launch(hub_socket, "darwin", "intent-creator", intent_file=str(hub_socket.home / "missing.json")) == 1
    assert hub_socket.role_runs == []
    _assert_relay_removed_last(hub_socket)


RELAY_FAILURES = {
    "volume-create-fails": {"volume create": (1, "", "no space")},
    "relay-run-fails": {"run": (125, "", "no such image")},
    "never-ready": {"exec": (1, "", "")},
    "old-image-exits": {"exec": (1, "", ""), "inspect": (0, "false\n", "")},
    "old-image-removed": {"exec": (1, "", ""), "inspect": (1, "", "Error: No such object: relay")},
}


@pytest.mark.parametrize("failure", sorted(RELAY_FAILURES))
def test_relay_failure_warns_once_and_the_role_runs_without_the_hub(hub_socket, caplog, failure):
    hub_socket.script.update(RELAY_FAILURES[failure])
    with caplog.at_level(logging.WARNING, logger=event_hub_relay.__name__):
        assert _launch(hub_socket, "darwin") == 0
    _assert_no_hub(hub_socket)
    assert len(_warnings(caplog)) == 1
    assert hub_socket.clock <= event_hub_relay.READY_TIMEOUT_SECONDS + event_hub_relay.READY_POLL_SECONDS
    if failure != "volume-create-fails":
        assert hub_socket.verbs()[-1] == "volume rm"


@pytest.mark.parametrize("failure", ["old-image-exits", "old-image-removed"])
def test_old_image_stops_the_readiness_wait_at_once(hub_socket, failure):
    hub_socket.script.update(RELAY_FAILURES[failure])
    _launch(hub_socket, "darwin")
    assert hub_socket.verbs().count("exec") == 1


def test_removal_timeout_never_changes_the_launch_result(hub_socket):
    hub_socket.role_outcome = 4
    hub_socket.script["rm"] = subprocess.TimeoutExpired(["docker", "rm"], 10)
    hub_socket.script["volume rm"] = subprocess.TimeoutExpired(["docker", "volume", "rm"], 10)
    assert _launch(hub_socket, "darwin") == 4


def test_sweep_removes_only_relays_of_dead_processes(hub):
    child = subprocess.Popen([sys.executable, "-c", ""])
    child.wait()
    label_rows = f"dead {child.pid}\nlive {os.getpid()}\nodd not-a-pid\n"
    hub.script.update({"ps": (0, label_rows, ""), "volume ls": (0, label_rows, "")})
    event_hub_relay.sweep_stale_relays()
    removals = [call for call in hub.calls if _verb(call) in ("rm", "volume rm")]
    assert removals == [["docker", "rm", "-f", "dead"], ["docker", "volume", "rm", "dead"]]


def test_a_pid_owned_by_another_user_counts_as_alive(monkeypatch):
    def refuse(pid: int, signal_number: int) -> None:
        raise PermissionError(pid, signal_number)

    monkeypatch.setattr(os, "kill", refuse)
    assert event_hub_relay._pid_alive("1")


def test_closing_access_twice_stops_the_relay_once(hub):
    access = event_hub_relay.EventHubAccess(["--mount", "x"], event_hub_relay.EventHubRelay(RELAY_ID, "vol"))
    access.close()
    access.close()
    assert hub.verbs() == ["rm", "volume rm"]
    assert access.mounted
