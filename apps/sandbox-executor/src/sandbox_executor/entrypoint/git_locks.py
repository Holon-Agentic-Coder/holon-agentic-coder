import contextlib
import os
import sys
import time

from sandbox_executor.env_resolve import env_value
from sandbox_executor.git_paths import worktree_git_dir

_LOCK_AGE_ENV = "HOLON_GIT_LOCK_AGE_SECONDS"
_DEFAULT_LOCK_AGE_SECONDS = 60.0
# why: these lock files may belong to another live git process and must never be removed here
_PROTECTED_LOCK_NAMES = ("config.lock", "packed-refs.lock", "shallow.lock", "HEAD.lock")
_LOCK_SUBTREES = ("refs", "logs")
_MIN_SHA_HEX_LEN = 40
_PACKED_REF_SKIP_PREFIXES = ("#", "^")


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


def _remove_abandoned_locks(repo_dir: str) -> tuple[list[str], list[str]]:
    limit = _lock_age_limit()
    git_dir = worktree_git_dir(repo_dir)
    removed: list[str] = []
    still_held: list[str] = []
    if git_dir is None:
        return removed, still_held

    for lock in _candidate_lock_paths(git_dir):
        if not os.path.isfile(lock) or os.path.basename(lock) in _PROTECTED_LOCK_NAMES:
            continue
        try:
            age = time.time() - os.path.getmtime(lock)
        except OSError:
            continue
        if age < limit:
            still_held.append(lock)
            continue
        with contextlib.suppress(Exception):
            os.remove(lock)
            removed.append(lock)
    return removed, still_held


def clear_abandoned_locks(repo_dir: str) -> None:
    removed, still_held = _remove_abandoned_locks(repo_dir)
    for lock in removed:
        print(f"Warning: removed abandoned git lock file {lock}", file=sys.stderr)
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
