from __future__ import annotations

import logging
import os
import secrets
import stat
import subprocess
import sys
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

import sandbox_executor.launcher.image_presence as image_presence
import sandbox_executor.launcher.messages as messages
import sandbox_executor.launcher.mounts as mounts
import sandbox_executor.launcher.run_tracking as run_tracking
from sandbox_executor.turn_supervision import build_turn_env

RELAY_LABEL = "holon.event-hub.relay"
RELAY_ROLE = "event-hub-relay"
RELAY_MEMORY = "64m"
RELAY_MODULE = "sandbox_executor.orchestration.event_hub_relay"
# why: launcher may not import orchestration (package import-cycle ratchet); these equal the relay program's and
# why: orchestration.event_hub_sockets' paths, pinned by a drift test.
HOST_HUB_SOCKET = "~/.holon/event-hub.sock"
CONTAINER_SOCKET_DIR = "/run/holon"
RELAY_LISTEN_SOCKET = mounts.CONTAINER_EVENT_HUB_SOCKET
RELAY_UPSTREAM_SOCKET = "/run/holon-host/event-hub.sock"
READY_TIMEOUT_SECONDS = 10.0
READY_POLL_SECONDS = 0.2
DOCKER_TIMEOUT_SECONDS = 10.0

logger = logging.getLogger(__name__)


# why: Docker Desktop for macOS presents a mounted host socket as root:root 0660, so this one hardened, networkless,
# why: credential-free container joins group 0 instead of any role container.
def relay_run_args(image: str, volume: str, host_socket: Path, identity_args: Sequence[str]) -> list[str]:
    return [
        "docker",
        "run",
        "-d",
        "--rm",
        image_presence.NEVER_PULL_OPTION,
        *identity_args,
        "--label",
        f"{RELAY_LABEL}={os.getpid()}",
        "--network",
        "none",
        "--read-only",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        "--group-add",
        "0",
        "--user",
        "1000:1000",
        f"--memory={RELAY_MEMORY}",
        f"--memory-swap={RELAY_MEMORY}",
        "--cpus=0.25",
        "--pids-limit=64",
        "--mount",
        f"type=bind,source={host_socket},target={RELAY_UPSTREAM_SOCKET},readonly",
        "--mount",
        f"type=volume,source={volume},target={CONTAINER_SOCKET_DIR}",
        "--entrypoint",
        "/usr/local/bin/python3",
        image,
        "-m",
        RELAY_MODULE,
    ]


def _docker(args: Sequence[str], timeout: float = DOCKER_TIMEOUT_SECONDS) -> subprocess.CompletedProcess[str] | None:
    try:
        return subprocess.run(
            list(args),
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout,
            env=build_turn_env(),
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        logger.debug("docker %s failed: %s", args[1:2], messages.redact_cli_error(exc))
        return None


def _succeeded(result: subprocess.CompletedProcess[str] | None) -> bool:
    return result is not None and result.returncode == 0


def _failure_reason(result: subprocess.CompletedProcess[str] | None) -> str:
    if result is None:
        return "docker did not answer"
    return messages.redact_cli_error(result.stderr.strip() or f"exit code {result.returncode}")


def _pid_alive(label_value: str) -> bool:
    try:
        pid = int(label_value)
    except ValueError:
        return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _dead_owner_names(listing: subprocess.CompletedProcess[str] | None) -> list[str]:
    if listing is None or listing.returncode != 0:
        return []
    owned = (line.split(maxsplit=1) for line in listing.stdout.splitlines() if line.strip())
    return [parts[0] for parts in owned if len(parts) == 2 and not _pid_alive(parts[1])]


def sweep_stale_relays() -> None:
    label_format = f'{{{{.Label "{RELAY_LABEL}"}}}}'
    containers = _docker(
        ["docker", "ps", "-a", "--filter", f"label={RELAY_LABEL}", "--format", f"{{{{.ID}}}} {label_format}"]
    )
    for container_id in _dead_owner_names(containers):
        _remove("container", ["docker", "rm", "-f", container_id])
    volumes = _docker(
        ["docker", "volume", "ls", "--filter", f"label={RELAY_LABEL}", "--format", f"{{{{.Name}}}} {label_format}"]
    )
    for volume in _dead_owner_names(volumes):
        _remove("volume", ["docker", "volume", "rm", volume])


def _remove(kind: str, args: list[str]) -> None:
    result = _docker(args)
    if not _succeeded(result):
        logger.warning("Could not remove event hub relay %s %s: %s", kind, args[-1], _failure_reason(result))


@dataclass
class EventHubRelay:
    container_id: str
    volume: str

    def mount_args(self) -> list[str]:
        return ["--mount", f"type=volume,source={self.volume},target={CONTAINER_SOCKET_DIR},readonly"]

    def stop(self) -> None:
        if self.container_id:
            _remove("container", ["docker", "rm", "-f", self.container_id])
        _remove("volume", ["docker", "volume", "rm", self.volume])


def _relay_running(container_id: str) -> bool:
    state = _docker(["docker", "inspect", "-f", "{{.State.Running}}", container_id])
    if state is not None and state.returncode != 0 and "no such" in state.stderr.lower():
        return False
    return state is None or state.returncode != 0 or state.stdout.strip() != "false"


def _relay_ready(container_id: str) -> bool:
    deadline = time.monotonic() + READY_TIMEOUT_SECONDS
    while (remaining := deadline - time.monotonic()) > 0:
        if _succeeded(_docker(["docker", "exec", container_id, "test", "-S", RELAY_LISTEN_SOCKET], timeout=remaining)):
            return True
        if not _relay_running(container_id):
            return False
        time.sleep(READY_POLL_SECONDS)
    return False


def _create_volume() -> str | None:
    volume = f"holon-event-hub-{os.getpid()}-{secrets.token_hex(4)}"
    result = _docker(["docker", "volume", "create", "--label", f"{RELAY_LABEL}={os.getpid()}", volume])
    if not _succeeded(result):
        logger.warning("Event hub relay not started: volume create failed: %s", _failure_reason(result))
        return None
    return volume


def start_relay(image: str, host_socket: Path) -> EventHubRelay | None:
    sweep_stale_relays()
    volume = _create_volume()
    if volume is None:
        return None
    relay = EventHubRelay("", volume)
    ready = False
    try:
        if not _is_real_host_socket(host_socket):
            return None
        identity_args = run_tracking.container_identity_args(RELAY_ROLE)
        result = _docker(relay_run_args(image, volume, host_socket, identity_args))
        if result is not None and result.returncode == 0 and result.stdout.strip():
            relay.container_id = result.stdout.strip().splitlines()[-1]
        ready = bool(relay.container_id) and _relay_ready(relay.container_id)
        if not ready:
            logger.warning(
                "Event hub relay did not become ready; the role runs without the event hub: %s",
                _failure_reason(result) if not relay.container_id else "relay socket not created",
            )
    finally:
        if not ready:
            relay.stop()
    return relay if ready else None


@dataclass
class EventHubAccess:
    mount_args: list[str] = field(default_factory=list)
    relay: EventHubRelay | None = None

    @property
    def mounted(self) -> bool:
        return bool(self.mount_args)

    def close(self) -> None:
        relay, self.relay = self.relay, None
        if relay is not None:
            relay.stop()


def _lstat_entry(path: Path) -> os.stat_result | None:
    try:
        return os.lstat(path)
    except OSError:
        return None


# why: a host process cannot rule out a filesystem swap between lstat and the container engine mounting the path,
# why: so checking immediately before building mount or relay arguments narrows the remaining window.
def _is_real_host_socket(path: Path) -> bool:
    parent_stat = _lstat_entry(path.parent)
    if parent_stat is None:
        return False
    if stat.S_ISLNK(parent_stat.st_mode):
        logger.warning("Event hub directory %s is a symbolic link; the role runs without the event hub.", path.parent)
        return False
    if not stat.S_ISDIR(parent_stat.st_mode):
        return False
    socket_stat = _lstat_entry(path)
    if socket_stat is None:
        return False
    if stat.S_ISLNK(socket_stat.st_mode):
        logger.warning("Event hub socket %s is a symbolic link; the role runs without the event hub.", path)
        return False
    return stat.S_ISSOCK(socket_stat.st_mode)


def _linux_access(path: Path) -> EventHubAccess:
    try:
        return EventHubAccess(mounts.event_hub_socket_mount(path))
    except OSError:
        return EventHubAccess()


def open_event_hub_access(image: str) -> EventHubAccess:
    path = Path(HOST_HUB_SOCKET).expanduser()
    if not _is_real_host_socket(path):
        return EventHubAccess()
    if sys.platform != "darwin":
        return _linux_access(path)
    relay = start_relay(image, path)
    return EventHubAccess(relay.mount_args(), relay) if relay is not None else EventHubAccess()
