from __future__ import annotations

import subprocess
import time
from collections.abc import Callable

from sandbox_executor.flow_limits import current_flow_limits
from sandbox_executor.git import run_git

# why: docker run exits 125 when the engine cannot create or start the container, so the role never ran.
_CONTAINER_START_FAILURE_EXIT = 125
_TRANSIENT_DISPATCH_BACKOFF_SECONDS = (5.0, 30.0)
_ENGINE_POLL_SECONDS = 5
_ENGINE_WAIT_LIMIT_SECONDS = 300
_ENGINE_PROBE_TIMEOUT_SECONDS = 30
# why: docker info answers with a server version only once the engine can start containers again after a restart.
_ENGINE_PROBE_ARGV = ("docker", "info", "--format", "{{.ServerVersion}}")


def _result_bytes(result_file: str) -> bytes | None:
    try:
        with open(result_file, "rb") as handle:
            return handle.read()
    except OSError:
        return None


def _head_commit_time(target_worktree: str) -> int | None:
    log = run_git(["log", "-1", "--format=%ct", "HEAD"], cwd=target_worktree, check=False)
    if log.returncode != 0:
        return None
    try:
        return int(log.stdout.strip())
    except ValueError:
        return None


def _worktree_untouched_since(target_worktree: str, started_at: float) -> bool:
    status = run_git(["status", "--porcelain", "--untracked-files=no"], cwd=target_worktree, check=False)
    if status.returncode != 0 or status.stdout.strip():
        return False
    commit_time = _head_commit_time(target_worktree)
    if commit_time is None:
        return False
    # why: %ct has whole-second resolution, so a commit made in the second the try started must count as new.
    return commit_time < int(started_at)


def _changed_nothing(
    exit_code: int, result_file: str, before: bytes | None, target_worktree: str, started_at: float
) -> bool:
    return (
        exit_code == _CONTAINER_START_FAILURE_EXIT
        and _result_bytes(result_file) == before
        and _worktree_untouched_since(target_worktree, started_at)
    )


def _transient_tries() -> int:
    return current_flow_limits().max_transient_retries + 1


def _backoff_seconds(retry_number: int) -> float:
    schedule = _TRANSIENT_DISPATCH_BACKOFF_SECONDS
    return schedule[min(retry_number, len(schedule)) - 1]


def _dispatch_with_transient_retry(
    dispatch: Callable[[], int],
    role: str,
    result_file: str,
    target_worktree: str,
    log: Callable[[str], None],
) -> int:
    before = _result_bytes(result_file)
    tries = _transient_tries()
    for try_number in range(1, tries + 1):
        started_at = time.time()
        exit_code = dispatch()
        if not _changed_nothing(exit_code, result_file, before, target_worktree, started_at):
            return exit_code
        if try_number == tries:
            break
        delay = _backoff_seconds(try_number)
        log(
            f"transient infrastructure: {role} container exited with code {exit_code} and changed nothing "
            f"(try {try_number} of {tries}); retrying in {delay:g}s."
        )
        time.sleep(delay)
    log(
        f"transient infrastructure: {role} container exited with code {exit_code} and changed nothing "
        f"on all {tries} tries; giving up. Halting the stage at the --max-transient-retries cap of {tries - 1}."
    )
    return exit_code


def _docker_engine_ready() -> bool:
    try:
        probe = subprocess.run(
            list(_ENGINE_PROBE_ARGV),
            capture_output=True,
            text=True,
            check=False,
            stdin=subprocess.DEVNULL,
            timeout=_ENGINE_PROBE_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return probe.returncode == 0 and bool(probe.stdout.strip())


def _wait_for_engine(engine_ready: Callable[[], bool], log: Callable[[str], None]) -> None:
    if engine_ready():
        return
    log("transient infrastructure: the container engine is not ready; waiting for it before the next try.")
    waited = 0
    while waited < _ENGINE_WAIT_LIMIT_SECONDS:
        time.sleep(_ENGINE_POLL_SECONDS)
        waited += _ENGINE_POLL_SECONDS
        if engine_ready():
            log(f"transient infrastructure: the container engine is ready again after {waited}s.")
            return
    log(
        "transient infrastructure: the container engine is still not ready after "
        f"{_ENGINE_WAIT_LIMIT_SECONDS}s; trying the container anyway."
    )


def _after_engine_ready(
    dispatch: Callable[[], int],
    log: Callable[[str], None],
    engine_ready: Callable[[], bool] | None = None,
) -> Callable[[], int]:
    tries_made = 0

    def dispatch_when_engine_ready() -> int:
        nonlocal tries_made
        if tries_made > 0:
            _wait_for_engine(engine_ready or _docker_engine_ready, log)
        tries_made += 1
        return dispatch()

    return dispatch_when_engine_ready
