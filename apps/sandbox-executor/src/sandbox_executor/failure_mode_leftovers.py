from __future__ import annotations

import os
import re
import stat
from collections.abc import Callable
from typing import Any

FAILURE_MODES_DIR = "holon-knowledge/kb/failure_modes"
_LEFTOVER_PATH = re.compile(rf"{re.escape(FAILURE_MODES_DIR)}/KB-failure-[A-Za-z0-9][A-Za-z0-9_-]*\.json")
_UNTRACKED_PREFIX = "?? "


def _unquote_path(path: str) -> str:
    return path[1:-1] if len(path) >= 2 and path.startswith('"') and path.endswith('"') else path


def is_failure_mode_leftover(path: str) -> bool:
    return _LEFTOVER_PATH.fullmatch(_unquote_path(path)) is not None


def is_untracked_failure_mode_leftover(status_entry: str) -> bool:
    if not status_entry.startswith(_UNTRACKED_PREFIX):
        return False
    return is_failure_mode_leftover(status_entry[len(_UNTRACKED_PREFIX) :])


def untracked_leftover_excludes(porcelain: str | None) -> list[str]:
    entries = (porcelain or "").splitlines()
    return [f":(exclude,literal){entry[3:]}" for entry in entries if is_untracked_failure_mode_leftover(entry)]


def has_changes_besides_leftovers(porcelain: str | None) -> bool:
    entries = (porcelain or "").splitlines()
    return any(entry.strip() and not is_untracked_failure_mode_leftover(entry) for entry in entries)


def remove_untracked_failure_mode_leftovers(repo_dir: str, porcelain: str | None) -> list[str]:
    failure_modes_root = os.path.realpath(os.path.join(repo_dir, FAILURE_MODES_DIR))
    removed: list[str] = []
    for entry in (porcelain or "").splitlines():
        if not is_untracked_failure_mode_leftover(entry):
            continue
        rel_path = _unquote_path(entry[len(_UNTRACKED_PREFIX) :])
        target = os.path.join(repo_dir, rel_path)
        if os.path.realpath(os.path.dirname(target)) != failure_modes_root:
            continue
        try:
            st = os.lstat(target)
        except OSError:
            continue
        if not stat.S_ISREG(st.st_mode):
            continue
        try:
            os.unlink(target)
        except FileNotFoundError:
            continue
        removed.append(rel_path)
    return removed


def unstage_added_failure_mode_leftovers(repo_dir: str, run_cmd: Callable[..., Any]) -> list[str]:
    # why: rename detection would report a leftover beside a deleted similar failure mode file as R, not A
    staged = run_cmd(
        ["git", "diff", "--cached", "--name-only", "--no-renames", "--diff-filter=A", "-z", "--", FAILURE_MODES_DIR],
        cwd=repo_dir,
        check=False,
    )
    if staged.returncode != 0:
        detail = (staged.stderr or staged.stdout or "").strip() or f"exit code {staged.returncode}"
        raise RuntimeError(f"could not inspect staged failure mode files: {detail}")
    listing = staged.stdout if isinstance(staged.stdout, str) else ""
    leftovers = [path for path in listing.split("\0") if path and is_failure_mode_leftover(path)]
    if leftovers:
        reset = run_cmd(["git", "reset", "--", *leftovers], cwd=repo_dir, check=False)
        if reset.returncode != 0:
            detail = (reset.stderr or reset.stdout or "").strip() or f"exit code {reset.returncode}"
            raise RuntimeError(f"could not unstage failure mode files: {detail}")
    return leftovers
