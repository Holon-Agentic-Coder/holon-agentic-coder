from __future__ import annotations

import time
from collections.abc import Callable

from sandbox_executor.git import run_git

# why: docker run exits 125 when the engine cannot create or start the container, so the role never ran.
_CONTAINER_START_FAILURE_EXIT = 125
_TRANSIENT_DISPATCH_BACKOFF_SECONDS = (5.0, 30.0)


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


def _dispatch_with_transient_retry(
    dispatch: Callable[[], int],
    role: str,
    result_file: str,
    target_worktree: str,
    log: Callable[[str], None],
) -> int:
    before = _result_bytes(result_file)
    tries = len(_TRANSIENT_DISPATCH_BACKOFF_SECONDS) + 1
    for try_number in range(1, tries + 1):
        started_at = time.time()
        exit_code = dispatch()
        if not _changed_nothing(exit_code, result_file, before, target_worktree, started_at):
            return exit_code
        if try_number == tries:
            break
        delay = _TRANSIENT_DISPATCH_BACKOFF_SECONDS[try_number - 1]
        log(
            f"transient infrastructure: {role} container exited with code {exit_code} and changed nothing "
            f"(try {try_number} of {tries}); retrying in {delay:g}s."
        )
        time.sleep(delay)
    log(
        f"transient infrastructure: {role} container exited with code {exit_code} and changed nothing "
        f"on all {tries} tries; giving up."
    )
    return exit_code
