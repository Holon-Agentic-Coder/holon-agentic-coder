from __future__ import annotations

import contextlib
import logging
import os
import re
import signal
import subprocess
import sys
import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field

from sandbox_executor.launcher.run_tracking_client import start_client
from sandbox_executor.launcher.run_tracking_wait import (
    CONTAINER_GONE,
    ContainerState,
    DockerRunWaitSeams,
    InspectResult,
    WaitTarget,
    wait_for_docker_run,
)

logger = logging.getLogger(__name__)

FLOW_RUN_LABEL = "holon.flow.run"
# why: docker allows longer names, but a short one stays readable in docker ps.
MAX_CONTAINER_NAME_LENGTH = 63
CLIENT_STOP_GRACE_SECONDS = 5.0
DOCKER_POLL_INTERVAL_SECONDS = 1.0
REMOVAL_GRACE_SECONDS = 15.0
POST_EXIT_POLL_INTERVAL_SECONDS = 0.2
# why: docker --rm often removes the container before the run client exits, so the legacy 15.0s grace is clamped
# why: to this short bounded post-exit window once the exit_code is known.
POST_EXIT_REMOVAL_GRACE_SECONDS = 2.0
DOCKER_INSPECT_TIMEOUT_SECONDS = 5.0
# why: distinct from docker's own 125/126/127 launch errors and from 137 (SIGKILL), so a refusal never reads as either.
ADMISSION_REFUSED_EXIT_CODE = 75
_INSPECT_FORMAT = "{{.State.Running}}|{{.State.Status}}|{{.State.ExitCode}}|{{.State.OOMKilled}}|{{.HostConfig.Memory}}"

_NAME_INVALID = re.compile(r"[^a-zA-Z0-9_.-]+")

RemovalHandler = Callable[[str], None]
AdmissionCheck = Callable[[str, Sequence[str], Mapping[str, str] | None], str | None]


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
    oom_kills: dict[str, int] = field(default_factory=dict)
    admission_refusal: str | None = None


# why: the reaper reads the registry from a signal handler that may interrupt this thread while it holds the lock.
_lock = threading.RLock()
# why: with no active run (holon review and other direct launches) the docker argv must stay unchanged.
_active: FlowRun | None = None
_removal_handler: RemovalHandler | None = None
_admission_check: AdmissionCheck | None = None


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
    global _active, _removal_handler, _admission_check
    with _lock:
        _active = None
        _removal_handler = None
        _admission_check = None


def set_removal_handler(handler: RemovalHandler | None) -> None:
    global _removal_handler
    with _lock:
        _removal_handler = handler


def set_admission_check(check: AdmissionCheck | None) -> None:
    global _admission_check
    with _lock:
        _admission_check = check


def take_admission_refusal() -> str | None:
    run = active_run()
    if run is None:
        return None
    with _lock:
        refusal, run.admission_refusal = run.admission_refusal, None
    return refusal


def record_oom_kill(name: str, memory_limit_bytes: int) -> None:
    run = active_run()
    if run is None:
        return
    with _lock:
        run.oom_kills.setdefault(name, memory_limit_bytes)


def take_oom_kills() -> dict[str, int]:
    run = active_run()
    if run is None:
        return {}
    with _lock:
        oom_kills, run.oom_kills = run.oom_kills, {}
    return oom_kills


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


def _parse_oom_fields(extra_parts: Sequence[str]) -> tuple[bool, int]:
    if len(extra_parts) != 2:
        return False, 0
    oom_raw, memory_raw = (part.strip() for part in extra_parts)
    memory_limit_bytes = int(memory_raw) if memory_raw.isdigit() else 0
    return oom_raw.lower() == "true", memory_limit_bytes


def _parse_inspect_output(stdout: str) -> ContainerState | None:
    line = next((entry.strip() for entry in stdout.splitlines() if entry.strip()), "")
    parts = line.split("|")
    if len(parts) not in {3, 5}:
        return None
    running_raw, status_raw, exit_raw = (part.strip() for part in parts[:3])
    running_lower = running_raw.lower()
    if running_lower not in {"true", "false"}:
        return None
    try:
        exit_code = int(exit_raw)
    except ValueError:
        return None
    oom_killed, memory_limit_bytes = _parse_oom_fields(parts[3:])
    return ContainerState(
        running=running_lower == "true",
        status=status_raw.lower(),
        exit_code=exit_code,
        oom_killed=oom_killed,
        memory_limit_bytes=memory_limit_bytes,
    )


def _inspect_container(docker_bin: str, name: str, env: Mapping[str, str] | None) -> InspectResult:
    try:
        result = subprocess.run(
            [docker_bin, "inspect", "--format", _INSPECT_FORMAT, name],
            capture_output=True,
            text=True,
            timeout=DOCKER_INSPECT_TIMEOUT_SECONDS,
            check=False,
            env=env,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        if "no such" in result.stderr.lower():
            return CONTAINER_GONE
        return None
    return _parse_inspect_output(result.stdout)


def _docker_run_wait_seams() -> DockerRunWaitSeams:
    return DockerRunWaitSeams(
        logger=logger,
        inspect_container=_inspect_container,
        stop_client=_stop_client,
        record_pending_removal=record_pending_removal,
        record_oom_kill=record_oom_kill,
        # why: the wait loop re-reads these through the run_tracking namespace so monkeypatched test values stay live.
        poll_interval_seconds=lambda: DOCKER_POLL_INTERVAL_SECONDS,
        removal_grace_seconds=lambda: REMOVAL_GRACE_SECONDS,
        post_exit_poll_interval_seconds=lambda: POST_EXIT_POLL_INTERVAL_SECONDS,
        post_exit_removal_grace_seconds=lambda: POST_EXIT_REMOVAL_GRACE_SECONDS,
    )


def _refused_by_admission(cmd: Sequence[str], name: str | None, env: Mapping[str, str] | None) -> bool:
    global _admission_check
    if name is None or not _is_docker_run(cmd):
        return False
    with _lock:
        check, _admission_check = _admission_check, None
    refusal = check(cmd[0], cmd, env) if check is not None else None
    run = active_run()
    if refusal is None or run is None:
        return False
    with _lock:
        run.admission_refusal = refusal
    # why: container_identity_args registered the name, but the container was never started.
    forget_containers([name])
    logger.warning("%s", refusal)
    return True


def run_tracked(cmd: Sequence[str], env: Mapping[str, str] | None = None, stdin_payload: bytes | None = None) -> int:
    if active_run() is None:
        return subprocess.run(list(cmd), env=env).returncode
    # why: a background group reading a TTY gets SIGTTIN; with no TTY a group lets the reaper stop all children.
    own_group = not _stdin_is_tty()
    name = _container_name(cmd)
    if _refused_by_admission(cmd, name, env):
        return ADMISSION_REFUSED_EXIT_CODE
    proc = start_client(cmd, env, own_group, stdin_payload)
    _set_client(proc.pid, own_group)
    detached = False
    try:
        if name is not None and _is_docker_run(cmd):
            target = WaitTarget(proc=proc, docker_bin=cmd[0], name=name, own_group=own_group)
            code, detached = wait_for_docker_run(target, env, _docker_run_wait_seams())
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
