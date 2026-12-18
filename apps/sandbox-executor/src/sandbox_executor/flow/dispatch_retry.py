from __future__ import annotations

import subprocess
import time
from collections.abc import Callable

from sandbox_executor.flow_limits import active_flow_limits
from sandbox_executor.git import run_git

# why: docker run exits 125 when the engine cannot create or start the container, so the role never ran.
_CONTAINER_START_FAILURE_EXIT = 125
_FIRST_RETRY_BACKOFF_SECONDS = 5.0
_LATER_RETRY_BACKOFF_SECONDS = 30.0
_ENGINE_POLL_SECONDS = 5
_ENGINE_WAIT_LIMIT_SECONDS = 300
_ENGINE_PROBE_TIMEOUT_SECONDS = 30
# why: docker info answers with a server version only once the engine can start containers again after a restart.
_ENGINE_PROBE_ARGV = ("docker", "info", "--format", "{{.ServerVersion}}")
# why: PLR0913 caps the retry wrapper at five arguments, so the testable clock is a module seam like the resolver side's
_clock = time.monotonic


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


def _transient_backoff_seconds(retry_number: int) -> float:
    return _FIRST_RETRY_BACKOFF_SECONDS if retry_number == 1 else _LATER_RETRY_BACKOFF_SECONDS


def _transient_halt_report(role: str, exit_code: int, tries: int, max_retries: int) -> str:
    tries_made = "its only try" if tries == 1 else f"all {tries} tries"
    return (
        f"transient infrastructure: {role} container failed to start (exit code {exit_code}) and changed nothing "
        f"on {tries_made} (--max-transient-retries {max_retries}); halting this stage. Check the container "
        "engine (docker info) and resume with holon flow --checkpoint <the flow checkpoint>."
    )


def _dispatch_with_transient_retry(
    dispatch: Callable[[], int],
    role: str,
    result_file: str,
    target_worktree: str,
    log: Callable[[str], None],
) -> int:
    before = _result_bytes(result_file)
    cap = active_flow_limits().max_transient_retries
    tries = max(cap, 0) + 1
    for try_number in range(1, tries + 1):
        started_at = time.time()
        began = _clock()
        exit_code = dispatch()
        finished = _clock()
        log(
            f"{role} container exited with code {exit_code} "
            f"after {max(0.0, finished - began):.1f}s; checking its result file."
        )
        if not _changed_nothing(exit_code, result_file, before, target_worktree, started_at):
            return exit_code
        if try_number == tries:
            break
        delay = _transient_backoff_seconds(try_number)
        log(
            f"transient infrastructure: {role} container exited with code {exit_code} and changed nothing "
            f"(try {try_number} of {tries}); retrying in {delay:g}s."
        )
        time.sleep(delay)
    log(_transient_halt_report(role, exit_code, tries, cap))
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
