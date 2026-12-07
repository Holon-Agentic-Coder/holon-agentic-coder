from __future__ import annotations

import contextlib
import logging
import os
import re
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import TypeGuard

logger = logging.getLogger(__name__)

FLOW_RUN_LABEL = "holon.flow.run"
# why: docker allows longer names, but a short one stays readable in docker ps.
MAX_CONTAINER_NAME_LENGTH = 63
CLIENT_STOP_GRACE_SECONDS = 5.0
DOCKER_POLL_INTERVAL_SECONDS = 1.0
REMOVAL_GRACE_SECONDS = 15.0
DOCKER_INSPECT_TIMEOUT_SECONDS = 5.0

_NAME_INVALID = re.compile(r"[^a-zA-Z0-9_.-]+")
_EXITED_CONTAINER_STATUSES = frozenset({"exited", "dead", "removing"})

RemovalHandler = Callable[[str], None]


@dataclass(frozen=True)
class ContainerState:
    running: bool
    status: str
    exit_code: int


@dataclass
class FlowRun:
    run_id: str
    slug: str
    owner_pid: int
    # why: a container stays listed until its client exits normally, because until then it may still be running.
    container_names: list[str] = field(default_factory=list)
    pending_removal_containers: list[str] = field(default_factory=list)
    launched: int = 0
    # why: the reaper must know per client pid whether to signal its own process group or the pid alone.
    clients: dict[int, bool] = field(default_factory=dict)
    stale_run_ids: list[str] = field(default_factory=list)


# why: the reaper reads the registry from a signal handler that may interrupt this thread while it holds the lock.
_lock = threading.RLock()
# why: with no active run (holon review and other direct launches) the docker argv must stay unchanged.
_active: FlowRun | None = None
_removal_handler: RemovalHandler | None = None


def start_run(slug: str, run_id: str, stale_run_ids: Sequence[str] = ()) -> FlowRun:
    global _active
    with _lock:
        if _active is None or _active.owner_pid != os.getpid():
            _active = FlowRun(run_id=run_id, slug=slug, owner_pid=os.getpid())
        _active.stale_run_ids.extend(stale for stale in stale_run_ids if stale not in _active.stale_run_ids)
        return _active


def active_run() -> FlowRun | None:
    # why: a forked child inherits the registry but must not act on the parent's run.
    run = _active
    return run if run is not None and run.owner_pid == os.getpid() else None


def end_run() -> None:
    global _active, _removal_handler
    with _lock:
        _active = None
        _removal_handler = None


def set_removal_handler(handler: RemovalHandler | None) -> None:
    global _removal_handler
    with _lock:
        _removal_handler = handler


def container_identity_args(role: str) -> list[str]:
    run = active_run()
    if run is None:
        return []
    with _lock:
        run.launched += 1
        suffix = _NAME_INVALID.sub("-", f"-{role}-{run.run_id}-{run.launched}")
        prefix = _NAME_INVALID.sub("-", f"holon-{run.slug}")[: MAX_CONTAINER_NAME_LENGTH - len(suffix)]
        name = f"{prefix}{suffix}"
        run.container_names.append(name)
    return ["--name", name, "--label", f"{FLOW_RUN_LABEL}={run.run_id}"]


def _stdin_is_tty() -> bool:
    try:
        return sys.stdin is not None and sys.stdin.isatty()
    except (OSError, ValueError):
        return False


def _container_name(cmd: Sequence[str]) -> str | None:
    if "--name" in cmd:
        position = list(cmd).index("--name") + 1
        return cmd[position] if position < len(cmd) else None
    return None


def _stop_client(proc: subprocess.Popen[bytes], own_group: bool) -> None:
    with contextlib.suppress(ProcessLookupError, PermissionError):
        if own_group:
            os.killpg(proc.pid, signal.SIGTERM)
        else:
            proc.terminate()
    try:
        proc.wait(timeout=CLIENT_STOP_GRACE_SECONDS)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()


def _set_client(pid: int, own_group: bool | None) -> None:
    run = active_run()
    if run is None:
        return
    with _lock:
        if own_group is None:
            run.clients.pop(pid, None)
        else:
            run.clients[pid] = own_group


def forget_containers(names: Sequence[str]) -> None:
    run = active_run()
    if run is None:
        return
    with _lock:
        run.container_names[:] = [name for name in run.container_names if name not in names]


def record_pending_removal(name: str) -> None:
    run = active_run()
    with _lock:
        if run is not None:
            run.container_names[:] = [existing for existing in run.container_names if existing != name]
            if name not in run.pending_removal_containers:
                run.pending_removal_containers.append(name)
        handler = _removal_handler
    if handler is not None:
        try:
            handler(name)
        except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
            logger.warning("Out-of-band removal handler failed for container %s: %s", name, exc)


def forget_pending_removal(names: Sequence[str]) -> None:
    run = active_run()
    if run is None:
        return
    with _lock:
        run.pending_removal_containers[:] = [name for name in run.pending_removal_containers if name not in names]


def take_pending_removal_containers() -> list[str]:
    run = active_run()
    if run is None:
        return []
    with _lock:
        pending, run.pending_removal_containers[:] = list(run.pending_removal_containers), []
    return pending


def take_stale_run_ids() -> list[str]:
    run = active_run()
    if run is None:
        return []
    with _lock:
        # why: the ids are handed out once so a later sweep does not repeat the earlier one.
        stale, run.stale_run_ids[:] = list(run.stale_run_ids), []
    return stale


def _is_docker_run(cmd: Sequence[str]) -> bool:
    return len(cmd) >= 2 and os.path.basename(cmd[0]) == "docker" and cmd[1] == "run"


def _parse_inspect_output(stdout: str) -> ContainerState | None:
    line = next((entry.strip() for entry in stdout.splitlines() if entry.strip()), "")
    parts = line.split("|")
    if len(parts) != 3:
        return None
    running_raw, status_raw, exit_raw = (part.strip() for part in parts)
    running_lower = running_raw.lower()
    if running_lower not in {"true", "false"}:
        return None
    try:
        exit_code = int(exit_raw)
    except ValueError:
        return None
    return ContainerState(running=running_lower == "true", status=status_raw.lower(), exit_code=exit_code)


def _inspect_container(docker_bin: str, name: str, env: Mapping[str, str] | None) -> ContainerState | None:
    try:
        result = subprocess.run(
            [docker_bin, "inspect", "--format", "{{.State.Running}}|{{.State.Status}}|{{.State.ExitCode}}", name],
            capture_output=True,
            text=True,
            timeout=DOCKER_INSPECT_TIMEOUT_SECONDS,
            check=False,
            env=env,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    return _parse_inspect_output(result.stdout)


def _is_exited_state(state: ContainerState | None) -> TypeGuard[ContainerState]:
    return state is not None and not state.running and state.status in _EXITED_CONTAINER_STATUSES


def _next_wait_timeout(exited_since: float | None) -> float | None:
    if exited_since is None:
        return DOCKER_POLL_INTERVAL_SECONDS
    remaining = exited_since + REMOVAL_GRACE_SECONDS - time.monotonic()
    if remaining <= 0.0:
        return None
    return min(DOCKER_POLL_INTERVAL_SECONDS, remaining)


def _detach_hung_client(
    proc: subprocess.Popen[bytes],
    name: str,
    own_group: bool,
    state: ContainerState,
) -> tuple[int, bool]:
    logger.warning(
        "Detaching hung docker run client pid=%d for container %s in state=%s (exit_code=%d) "
        "after %.2fs removal grace window; handing off out-of-band removal.",
        proc.pid,
        name,
        state.status,
        state.exit_code,
        REMOVAL_GRACE_SECONDS,
    )
    _stop_client(proc, own_group)
    record_pending_removal(name)
    return state.exit_code, True


def _wait_for_docker_run(
    proc: subprocess.Popen[bytes],
    cmd: Sequence[str],
    name: str,
    own_group: bool,
    env: Mapping[str, str] | None,
) -> tuple[int, bool]:
    docker_bin = cmd[0]
    exited_since: float | None = None
    recorded_state: ContainerState | None = None
    while True:
        timeout = _next_wait_timeout(exited_since)
        if timeout is None and recorded_state is not None:
            exited_code = proc.poll()
            if exited_code is not None:
                return exited_code, False
            return _detach_hung_client(proc, name, own_group, recorded_state)
        with contextlib.suppress(subprocess.TimeoutExpired):
            return proc.wait(timeout=timeout), False
        state = _inspect_container(docker_bin, name, env)
        if state is not None and state.running:
            exited_since = None
            recorded_state = None
        elif _is_exited_state(state):
            recorded_state = state
            if exited_since is None:
                exited_since = time.monotonic()
                logger.info(
                    "Container %s entered state=%s (exit_code=%d) while docker run client pid=%d "
                    "is still waiting; allowing up to %.2fs for removal.",
                    name,
                    state.status,
                    state.exit_code,
                    proc.pid,
                    REMOVAL_GRACE_SECONDS,
                )


def run_tracked(cmd: Sequence[str], env: Mapping[str, str] | None = None) -> int:
    if active_run() is None:
        return subprocess.run(list(cmd), env=env).returncode
    # why: a background group reading a TTY gets SIGTTIN; with no TTY a group lets the reaper stop all children.
    own_group = not _stdin_is_tty()
    name = _container_name(cmd)
    proc = subprocess.Popen(list(cmd), env=env, process_group=0 if own_group else None)
    _set_client(proc.pid, own_group)
    detached = False
    try:
        if name is not None and _is_docker_run(cmd):
            code, detached = _wait_for_docker_run(proc, cmd, name, own_group, env)
        else:
            code = proc.wait()
    except BaseException:
        # why: a signal or KeyboardInterrupt while waiting must not leave the client running.
        _stop_client(proc, own_group)
        raise
    finally:
        _set_client(proc.pid, None)
    if not detached and name:
        # why: the client exited by itself, so its --rm container is already gone.
        forget_containers([name])
    return code
