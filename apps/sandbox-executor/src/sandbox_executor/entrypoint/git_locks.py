import contextlib
import functools
import os
import subprocess
import sys
import time
from collections.abc import Callable
from datetime import UTC, datetime

from sandbox_executor.env_resolve import env_value
from sandbox_executor.git_paths import worktree_git_dir

_LOCK_AGE_ENV = "HOLON_GIT_LOCK_AGE_SECONDS"
_DEFAULT_LOCK_AGE_SECONDS = 60.0
# why: these lock files may belong to another live git process and must never be removed here
_PROTECTED_LOCK_NAMES = ("config.lock", "packed-refs.lock", "shallow.lock", "HEAD.lock")
_LOCK_SUBTREES = ("refs", "logs")
_MIN_SHA_HEX_LEN = 40
_PACKED_REF_SKIP_PREFIXES = ("#", "^")
_PS_COMMAND = ("ps", "-A", "-o", "comm=")
_PS_TIMEOUT_SECONDS = 5.0
_GIT_PROCESS_NAME = "git"


def _lock_age_limit() -> float:
    raw = env_value(_LOCK_AGE_ENV)
    try:
        limit = float(raw) if raw else _DEFAULT_LOCK_AGE_SECONDS
    except (TypeError, ValueError):
        limit = _DEFAULT_LOCK_AGE_SECONDS
    return limit if limit > 0 else _DEFAULT_LOCK_AGE_SECONDS


def _candidate_lock_paths(git_dir: str) -> list[str]:
    candidates = [os.path.join(git_dir, "index.lock")]
    for subtree in _LOCK_SUBTREES:
        root_dir = os.path.join(git_dir, subtree)
        for root, _, files in os.walk(root_dir):
            candidates.extend(os.path.join(root, name) for name in files if name.endswith(".lock"))
    return candidates


def _git_in_proc_table(proc_root: str) -> bool | None:
    try:
        entries = os.listdir(proc_root)
    except OSError:
        return None
    for pid in entries:
        if not pid.isdigit():
            continue
        with contextlib.suppress(OSError), open(os.path.join(proc_root, pid, "comm")) as comm:
            if comm.read().strip() == _GIT_PROCESS_NAME:
                return True
    return False


def _git_in_ps_listing() -> bool | None:
    try:
        listing = subprocess.run(
            list(_PS_COMMAND), capture_output=True, text=True, timeout=_PS_TIMEOUT_SECONDS, check=False
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if listing.returncode != 0:
        return None
    return any(os.path.basename(line.strip()) == _GIT_PROCESS_NAME for line in listing.stdout.splitlines())


def git_process_running(proc_root: str = "/proc") -> bool | None:
    if os.path.isdir(proc_root):
        return _git_in_proc_table(proc_root)
    return _git_in_ps_listing()


def _removal_reason(
    mtime: float, limit: float, run_started_at: float | None, listing: Callable[[], bool | None]
) -> str | None:
    # why: an unreadable listing or a lock dated at or after the run start may only defer removal to the age rule
    if run_started_at is not None and mtime < run_started_at and listing() is False:
        started = datetime.fromtimestamp(run_started_at, UTC).isoformat(timespec="seconds")
        return f" (modified before this run started at {started} and no git process is running)"
    if time.time() - mtime >= limit:
        return ""
    return None


def _remove_abandoned_locks(
    repo_dir: str,
    *,
    run_started_at: float | None = None,
    git_running: Callable[[], bool | None] | None = None,
) -> tuple[list[str], list[str]]:
    limit = _lock_age_limit()
    git_dir = worktree_git_dir(repo_dir)
    removed: list[str] = []
    still_held: list[str] = []
    if git_dir is None:
        return removed, still_held

    listing = functools.cache(git_running or git_process_running)
    for lock in _candidate_lock_paths(git_dir):
        if not os.path.isfile(lock) or os.path.basename(lock) in _PROTECTED_LOCK_NAMES:
            continue
        try:
            mtime = os.path.getmtime(lock)
        except OSError:
            continue
        reason = _removal_reason(mtime, limit, run_started_at, listing)
        if reason is None:
            still_held.append(lock)
            continue
        with contextlib.suppress(Exception):
            os.remove(lock)
            removed.append(lock)
            print(f"Warning: removed abandoned git lock file {lock}{reason}", file=sys.stderr)
    return removed, still_held


def clear_abandoned_locks(repo_dir: str, *, run_started_at: float | None = None) -> None:
    _, still_held = _remove_abandoned_locks(repo_dir, run_started_at=run_started_at)
    if still_held:
        print(
            "Warning: git lock file(s) too young to be declared abandoned are left in place: "
            f"{', '.join(still_held)}. They may belong to a running git process.",
            file=sys.stderr,
        )


def _resolve_local_ref(git_dir: str, refname: str) -> str | None:
    loose = os.path.join(git_dir, "refs", "heads", *refname.split("/"))
    with contextlib.suppress(Exception):
        with open(loose) as rf:
            sha = rf.read().strip()
        if len(sha) >= _MIN_SHA_HEX_LEN:
            return sha
    packed = os.path.join(git_dir, "packed-refs")
    with contextlib.suppress(Exception), open(packed) as pf:
        for line in pf:
            line = line.strip()
            if not line or line.startswith(_PACKED_REF_SKIP_PREFIXES):
                continue
            parts = line.split(" ", 1)
            if len(parts) == 2 and parts[1] == f"refs/heads/{refname}":
                return parts[0]
    return None
