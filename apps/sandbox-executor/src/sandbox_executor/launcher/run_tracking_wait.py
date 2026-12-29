from __future__ import annotations

import contextlib
import logging
import subprocess
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field

_EXITED_CONTAINER_STATUSES = frozenset({"exited", "dead", "removing"})
_REMOVING_STATUS = "removing"


@dataclass(frozen=True)
class ContainerState:
    running: bool
    status: str
    exit_code: int
    oom_killed: bool = False
    memory_limit_bytes: int = 0


class ContainerGone:
    __slots__ = ()


CONTAINER_GONE = ContainerGone()

InspectResult = ContainerState | ContainerGone | None
InspectContainer = Callable[[str, str, Mapping[str, str] | None], InspectResult]
# why: the string keeps this alias importable when a test replaces subprocess.Popen with a plain function.
StopClient = Callable[["subprocess.Popen[bytes]", bool], None]
RecordPendingRemoval = Callable[[str], None]
RecordOomKill = Callable[[str, int], None]


def _ignore_oom_kill(_name: str, _memory_limit_bytes: int) -> None:
    return None


@dataclass(frozen=True)
class WaitTarget:
    proc: subprocess.Popen[bytes]
    docker_bin: str
    name: str
    own_group: bool


@dataclass(frozen=True)
class DockerRunWaitSeams:
    logger: logging.Logger
    inspect_container: InspectContainer
    stop_client: StopClient
    record_pending_removal: RecordPendingRemoval
    poll_interval_seconds: Callable[[], float]
    removal_grace_seconds: Callable[[], float]
    post_exit_poll_interval_seconds: Callable[[], float]
    post_exit_removal_grace_seconds: Callable[[], float]
    record_oom_kill: RecordOomKill = field(default=_ignore_oom_kill)

    @property
    def effective_exit_grace_seconds(self) -> float:
        return min(self.removal_grace_seconds(), self.post_exit_removal_grace_seconds())


def _next_wait_timeout(exited_since: float | None, seams: DockerRunWaitSeams) -> float | None:
    if exited_since is None:
        return seams.poll_interval_seconds()
    remaining = exited_since + seams.effective_exit_grace_seconds - time.monotonic()
    if remaining <= 0.0:
        return None
    return min(seams.post_exit_poll_interval_seconds(), remaining)


def _detach_hung_client(target: WaitTarget, state: ContainerState, seams: DockerRunWaitSeams) -> tuple[int, bool]:
    if state.status == _REMOVING_STATUS:
        seams.logger.info(
            "Docker run client pid=%d for container %s is still waiting while Docker finishes removing the "
            "container in state=%s (exit_code=%d) after the %.2fs post-exit grace window; detaching and "
            "handing off out-of-band removal.",
            target.proc.pid,
            target.name,
            state.status,
            state.exit_code,
            seams.effective_exit_grace_seconds,
        )
    else:
        seams.logger.warning(
            "Detaching hung docker run client pid=%d for container %s in state=%s (exit_code=%d) "
            "after %.2fs removal grace window; handing off out-of-band removal.",
            target.proc.pid,
            target.name,
            state.status,
            state.exit_code,
            seams.effective_exit_grace_seconds,
        )
    seams.stop_client(target.proc, target.own_group)
    seams.record_pending_removal(target.name)
    return state.exit_code, True


def _finish_when_docker_already_removed(
    target: WaitTarget, state: ContainerState, seams: DockerRunWaitSeams
) -> tuple[int, bool]:
    seams.logger.info(
        "Container %s was already removed by Docker after state=%s (exit_code=%d) while docker run client "
        "pid=%d was still waiting; finishing without waiting out the removal grace window.",
        target.name,
        state.status,
        state.exit_code,
        target.proc.pid,
    )
    seams.stop_client(target.proc, target.own_group)
    return state.exit_code, False


def _settle_after_grace_expiry(
    target: WaitTarget, state: ContainerState, seams: DockerRunWaitSeams
) -> tuple[int, bool]:
    exited_code = target.proc.poll()
    if exited_code is not None:
        return exited_code, False
    return _detach_hung_client(target, state, seams)


def _record_container_exit(
    exited_since: float | None, state: ContainerState, target: WaitTarget, seams: DockerRunWaitSeams
) -> float:
    if exited_since is not None:
        return exited_since
    if state.status == _REMOVING_STATUS:
        seams.logger.info(
            "Container %s is already being removed by Docker (state=%s, exit_code=%d) while docker run "
            "client pid=%d is still waiting.",
            target.name,
            state.status,
            state.exit_code,
            target.proc.pid,
        )
    else:
        seams.logger.info(
            "Container %s entered state=%s (exit_code=%d) while docker run client pid=%d "
            "is still waiting; allowing up to %.2fs for removal.",
            target.name,
            state.status,
            state.exit_code,
            target.proc.pid,
            seams.effective_exit_grace_seconds,
        )
    return time.monotonic()


def _note_inspected_state(
    state: ContainerState | None,
    exited_since: float | None,
    recorded_state: ContainerState | None,
    target: WaitTarget,
    seams: DockerRunWaitSeams,
) -> tuple[float | None, ContainerState | None]:
    if state is None:
        return exited_since, recorded_state
    if state.oom_killed:
        # why: the agent child can be OOM-killed while the container keeps running, so the flag is read on every poll.
        seams.record_oom_kill(target.name, state.memory_limit_bytes)
    if state.running:
        return None, None
    if state.status in _EXITED_CONTAINER_STATUSES:
        return _record_container_exit(exited_since, state, target, seams), state
    return exited_since, recorded_state


def wait_for_docker_run(
    target: WaitTarget, env: Mapping[str, str] | None, seams: DockerRunWaitSeams
) -> tuple[int, bool]:
    exited_since: float | None = None
    recorded_state: ContainerState | None = None
    while True:
        timeout = _next_wait_timeout(exited_since, seams)
        if timeout is None and recorded_state is not None:
            return _settle_after_grace_expiry(target, recorded_state, seams)
        with contextlib.suppress(subprocess.TimeoutExpired):
            return target.proc.wait(timeout=timeout), False
        state = seams.inspect_container(target.docker_bin, target.name, env)
        if not isinstance(state, ContainerState):
            if isinstance(state, ContainerGone) and recorded_state is not None:
                return _finish_when_docker_already_removed(target, recorded_state, seams)
            continue
        exited_since, recorded_state = _note_inspected_state(state, exited_since, recorded_state, target, seams)
