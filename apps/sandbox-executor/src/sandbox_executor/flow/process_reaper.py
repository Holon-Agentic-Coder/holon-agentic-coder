from __future__ import annotations

import logging
import os
import shutil
import signal
import subprocess
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from types import FrameType
from typing import Any

from sandbox_executor import turn_process_table
from sandbox_executor.launcher import run_tracking
from sandbox_executor.launcher.run_tracking import FLOW_RUN_LABEL

logger = logging.getLogger(__name__)

REAP_GRACE_SECONDS = 5.0
CONTAINER_STOP_SECONDS = 10
DOCKER_TIMEOUT_SECONDS = 60
_POLL_SECONDS = 0.05
_DETACHED_REMOVAL_WAIT_SECONDS = 300.0
_REMOVAL_POLL_SECONDS = 2.0
_REMOVAL_IN_PROGRESS = "is already in progress"
_CONTAINER_GONE = "No such"
_HANDLED_SIGNALS = (signal.SIGTERM, signal.SIGINT)

DockerRunner = Callable[[list[str]], "subprocess.CompletedProcess[str] | None"]


def _host_docker(args: list[str]) -> subprocess.CompletedProcess[str] | None:
    if not shutil.which("docker"):
        return None
    try:
        return subprocess.run(
            ["docker", *args], capture_output=True, text=True, timeout=DOCKER_TIMEOUT_SECONDS, check=False
        )
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("docker %s failed while reaping the flow run: %s", args[0], exc)
        return None


def _zombie(pid: int) -> bool:
    if os.path.isdir("/proc"):
        return _proc_state_is_zombie(pid)
    return _ps_state_is_zombie(pid)


def _proc_state_is_zombie(pid: int) -> bool:
    # why: read from /proc instead of waiting, so the process's Popen keeps its exit status.
    try:
        with open(f"/proc/{pid}/stat", encoding="utf-8", errors="replace") as handle:
            return handle.read().rpartition(")")[2].split()[:1] == ["Z"]
    except OSError:
        return False


def _ps_state_is_zombie(pid: int) -> bool:
    try:
        result = subprocess.run(
            ["ps", "-o", "stat=", "-p", str(pid)],
            capture_output=True,
            text=True,
            timeout=turn_process_table.PS_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return result.stdout.strip().startswith("Z")


@dataclass(frozen=True)
class ReapSeams:
    docker: DockerRunner = _host_docker
    kill: Callable[[int, int], None] = os.kill
    killpg: Callable[[int, int], None] = os.killpg
    process_table: Callable[[], turn_process_table.ProcessTable | None] = turn_process_table.process_table
    grace_seconds: float = REAP_GRACE_SECONDS
    removal_wait_seconds: float = _DETACHED_REMOVAL_WAIT_SECONDS
    sleep: Callable[[float], None] = time.sleep
    zombie: Callable[[int], bool] = _zombie


_previous_handlers: dict[int, Any] = {}
_reaping = threading.Lock()


def _remove_detached_container(name: str, seams: ReapSeams) -> None:
    result = seams.docker(["rm", "-f", name])
    if result is not None and result.returncode == 0:
        run_tracking.forget_pending_removal([name])
        logger.info("Removed detached container %s out-of-band.", name)
        return
    # why: with docker run --rm the daemon removes the exited container itself, and docker rm -f refuses meanwhile.
    if result is not None and _REMOVAL_IN_PROGRESS in (result.stderr or ""):
        waited_seconds = _wait_for_daemon_removal(name, seams)
        if waited_seconds is not None:
            run_tracking.forget_pending_removal([name])
            logger.info("Docker daemon finished removing detached container %s after %gs.", name, waited_seconds)
            return
    logger.warning(
        "Out-of-band removal failed for container %s (%s); leaving queued for reaper sweep.",
        name,
        _removal_failure_detail(result),
    )


def _wait_for_daemon_removal(name: str, seams: ReapSeams) -> float | None:
    polls = int(seams.removal_wait_seconds // _REMOVAL_POLL_SECONDS)
    for poll in range(1, polls + 1):
        seams.sleep(_REMOVAL_POLL_SECONDS)
        inspected = seams.docker(["inspect", "--format", "{{.State.Status}}", name])
        if inspected is None:
            return None
        if inspected.returncode != 0 and _CONTAINER_GONE in (inspected.stderr or ""):
            return poll * _REMOVAL_POLL_SECONDS
    return None


def _removal_failure_detail(result: subprocess.CompletedProcess[str] | None) -> str:
    if result is None:
        return "docker rm exit=none, stderr=docker unavailable"
    return f"docker rm exit={result.returncode}, stderr={' '.join((result.stderr or '').split())}"


def _schedule_container_removal(name: str, seams: ReapSeams | None = None) -> None:
    active_seams = seams or ReapSeams()
    thread = threading.Thread(
        target=_remove_detached_container,
        args=(name, active_seams),
        name=f"holon-rm-{name}",
        daemon=True,
    )
    thread.start()


def start_reaper_run(slug: str, run_id: str, stale_run_ids: Sequence[str] = (), seams: ReapSeams | None = None) -> None:
    active_seams = seams or ReapSeams()
    run_tracking.start_run(slug, run_id, stale_run_ids)
    run_tracking.set_removal_handler(lambda name: _schedule_container_removal(name, active_seams))
    if threading.current_thread() is threading.main_thread():
        for signum in _HANDLED_SIGNALS:
            if signum not in _previous_handlers:
                _previous_handlers[signum] = signal.signal(signum, _on_signal)
    swept = _sweep_labels(run_tracking.take_stale_run_ids(), active_seams)
    if swept:
        logger.info("Removed %d container(s) left by an earlier holder of the flow run lock of '%s'.", swept, slug)


def reset_reaper() -> None:
    run_tracking.set_removal_handler(None)
    run_tracking.end_run()
    if threading.current_thread() is threading.main_thread():
        for signum, previous in _previous_handlers.items():
            signal.signal(signum, previous if previous is not None else signal.SIG_DFL)
        _previous_handlers.clear()


def _on_signal(signum: int, frame: FrameType | None) -> None:
    del frame
    # why: worker threads block interpreter shutdown until their docker clients exit, so an atexit reap never runs.
    reap_flow_run()
    if signum == signal.SIGINT:
        raise KeyboardInterrupt
    raise SystemExit(128 + signum)


def reap_flow_run(seams: ReapSeams | None = None) -> None:
    run = run_tracking.active_run()
    if run is None or not _reaping.acquire(blocking=False):
        return
    seams = seams or ReapSeams()
    try:
        containers = _stop_containers(run, seams)
        processes = _end_processes(dict(run.clients), run.owner_pid, seams)
        processes += _end_processes(dict.fromkeys(_descendants(run.owner_pid, seams), False), run.owner_pid, seams)
    finally:
        _reaping.release()
    if containers or processes:
        logger.info("Reaped %d process(es) and %d container(s) for flow run %s", processes, containers, run.run_id)


def _remove_pending_containers(seams: ReapSeams) -> int:
    pending = run_tracking.take_pending_removal_containers()
    if not pending:
        return 0
    result = seams.docker(["rm", "-f", *pending])
    return len(pending) if result is not None and result.returncode == 0 else 0


def _stop_containers(run: run_tracking.FlowRun, seams: ReapSeams) -> int:
    names = list(run.container_names)
    stopped = 0
    if names:
        result = seams.docker(["stop", "--time", str(CONTAINER_STOP_SECONDS), *names])
        stopped = len(names) if result is not None and result.returncode == 0 else 0
        run_tracking.forget_containers(names)
    removed_pending = _remove_pending_containers(seams)
    own = [run.run_id] if run.launched else []
    return stopped + removed_pending + _sweep_labels([*own, *run_tracking.take_stale_run_ids()], seams)


def _sweep_labels(run_ids: Sequence[str], seams: ReapSeams) -> int:
    removed = 0
    for run_id in run_ids:
        listed = seams.docker(["ps", "-aq", "--filter", f"label={FLOW_RUN_LABEL}={run_id}"])
        container_ids = (listed.stdout or "").split() if listed is not None and listed.returncode == 0 else []
        if container_ids:
            seams.docker(["rm", "-f", *container_ids])
            removed += len(container_ids)
    return removed


def _descendants(owner_pid: int, seams: ReapSeams) -> list[int]:
    table = seams.process_table() or {}
    children: dict[int, list[int]] = {}
    for pid, (ppid, *_rest) in table.items():
        children.setdefault(ppid, []).append(pid)
    found: list[int] = []
    stack = list(children.get(owner_pid, ()))
    while stack:
        pid = stack.pop()
        if pid not in found and pid != owner_pid:
            found.append(pid)
            stack.extend(children.get(pid, ()))
    return found


def _signal(pid: int, own_group: bool, signum: int, seams: ReapSeams) -> bool:
    try:
        (seams.killpg if own_group else seams.kill)(pid, signum)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _group_has_live_member(leader: int, seams: ReapSeams) -> bool:
    table = seams.process_table()
    if table is None:
        return True
    return any(
        pid != leader and pgid == leader and not seams.zombie(pid) for pid, (_ppid, pgid, *_rest) in table.items()
    )


def _still_running(pid: int, own_group: bool, seams: ReapSeams) -> bool:
    if not _signal(pid, own_group, 0, seams):
        return False
    if not seams.zombie(pid):
        return True
    # why: a zombie leader keeps its process group signalable until its Popen reaps it, so killpg(pid, 0) alone cannot
    # tell an exited group from a live one.
    return own_group and _group_has_live_member(pid, seams)


def _end_processes(targets: dict[int, bool], owner_pid: int, seams: ReapSeams) -> int:
    owner_group = os.getpgid(owner_pid)
    targets = {pid: own for pid, own in targets.items() if pid > 1 and pid not in (owner_pid, owner_group)}
    signalled = {pid: own for pid, own in targets.items() if _signal(pid, own, signal.SIGTERM, seams)}
    deadline = time.monotonic() + seams.grace_seconds
    remaining = dict(signalled)
    while remaining and time.monotonic() < deadline:
        time.sleep(_POLL_SECONDS)
        remaining = {pid: own for pid, own in remaining.items() if _still_running(pid, own, seams)}
    for pid, own in remaining.items():
        _signal(pid, own, signal.SIGKILL, seams)
    return len(signalled)
