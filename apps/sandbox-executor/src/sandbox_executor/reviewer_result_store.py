from __future__ import annotations

import contextlib
import json
import logging
import os
import re
from collections.abc import Mapping
from typing import Any, NamedTuple

__all__ = ["REVIEWER_RESULTS_DIR", "PassKey", "persist_reviewer_result", "reviewer_result_path", "saved_pass"]

logger = logging.getLogger(__name__)

# why: the worktree's git directory is mounted read-write into the review container and lies outside the tree a
# why: reviewer reads, so files there survive the container without showing up in the reviewed change.
REVIEWER_RESULTS_DIR = "holon-reviewer-results"
_PASS_DIR = re.compile(r"iter-(\d+)")
_REVIEWER_FILE = re.compile(r"reviewer-(\d+)\.json")
_GITDIR_PREFIX = "gitdir:"


class PassKey(NamedTuple):
    head_sha: str
    scope: str = ""


def _worktree_git_dir(repo_dir: str) -> str | None:
    dot_git = os.path.join(repo_dir, ".git")
    if os.path.isdir(dot_git):
        return dot_git
    if not os.path.isfile(dot_git):
        return None
    try:
        with open(dot_git, encoding="utf-8") as handle:
            first_line = handle.readline().strip()
    except (OSError, UnicodeDecodeError):
        return None
    if not first_line.startswith(_GITDIR_PREFIX):
        return None
    git_dir = os.path.join(repo_dir, first_line.removeprefix(_GITDIR_PREFIX).strip())
    return git_dir if os.path.isdir(git_dir) else None


def _results_root(repo_dir: str) -> str | None:
    git_dir = _worktree_git_dir(repo_dir)
    return os.path.join(git_dir, REVIEWER_RESULTS_DIR) if git_dir is not None else None


def reviewer_result_path(repo_dir: str, iteration: int, index: int) -> str | None:
    root = _results_root(repo_dir)
    if root is None:
        return None
    return os.path.join(root, f"iter-{iteration}", f"reviewer-{index}.json")


def persist_reviewer_result(
    repo_dir: str, iteration: int, index: int, key: PassKey, reviewer: Mapping[str, Any]
) -> str | None:
    path = reviewer_result_path(repo_dir, iteration, index)
    if path is None:
        return None
    staging = f"{path}.tmp"
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        content = json.dumps({**key._asdict(), "iteration": iteration, "reviewer": reviewer})
        # why: writing a staging file and replacing the target means a reader never sees a half-written file.
        with open(staging, "w", encoding="utf-8") as handle:
            handle.write(content)
        os.replace(staging, path)
    except (OSError, TypeError, ValueError) as error:
        with contextlib.suppress(OSError):
            os.remove(staging)
        logger.warning("Could not save reviewer %d's result (%s); the ensemble goes on.", index, type(error).__name__)
        return None
    return path


def _latest_pass_dir(root: str, iteration: int) -> tuple[int, str] | None:
    try:
        names = os.listdir(root)
    except OSError:
        return None
    candidates = [
        (int(match.group(1)), name)
        for name in names
        if (match := _PASS_DIR.fullmatch(name)) and int(match.group(1)) <= iteration
    ]
    candidates = [(number, name) for number, name in candidates if os.path.isdir(os.path.join(root, name))]
    if not candidates:
        return None
    number, name = max(candidates)
    return number, os.path.join(root, name)


def _read_saved(path: str) -> dict[str, Any] | None:
    try:
        with open(path, encoding="utf-8") as handle:
            saved = json.load(handle)
    except (OSError, ValueError):
        return None
    if not isinstance(saved, dict) or not isinstance(saved.get("reviewer"), dict):
        return None
    return saved


def saved_pass(repo_dir: str, iteration: int, key: PassKey) -> tuple[int, dict[int, dict[str, Any]]] | None:
    root = _results_root(repo_dir)
    latest = _latest_pass_dir(root, iteration) if root is not None else None
    if latest is None:
        return None
    number, pass_dir = latest
    try:
        names = os.listdir(pass_dir)
    except OSError:
        return None
    reviewers: dict[int, dict[str, Any]] = {}
    for name in sorted(names):
        match = _REVIEWER_FILE.fullmatch(name)
        saved = _read_saved(os.path.join(pass_dir, name)) if match else None
        if match is None or saved is None:
            continue
        if (saved.get("head_sha"), saved.get("scope", "")) != key:
            return None
        reviewers[int(match.group(1))] = saved["reviewer"]
    return number, reviewers
