from __future__ import annotations

import re

FAILURE_MODES_DIR = "holon-knowledge/kb/failure_modes"
_LEFTOVER_PATH = re.compile(rf"{re.escape(FAILURE_MODES_DIR)}/KB-failure-[A-Za-z0-9][A-Za-z0-9_-]*\.json")
_UNTRACKED_PREFIX = "?? "


def is_failure_mode_leftover(path: str) -> bool:
    if len(path) >= 2 and path.startswith('"') and path.endswith('"'):
        path = path[1:-1]
    return _LEFTOVER_PATH.fullmatch(path) is not None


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
