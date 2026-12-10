from __future__ import annotations

import os

_BINARY_DIFF_COUNT = -1
_GITDIR_PREFIX = "gitdir:"

EMPTY_DIFF_EXCLUDES: tuple[str, ...] = ("holon-knowledge/ledger/", "plans/", "executions/")
EMPTY_DIFF_STATUS: str = "failed"
EMPTY_DIFF_FAILURE_REASON: str = "empty_diff"

METADATA_PATH_PREFIXES: tuple[str, ...] = (
    *EMPTY_DIFF_EXCLUDES,  # why: metadata never counts as code in the guard, review diff summary or calibration
    "holon-knowledge/",
    ".holon/",
)

GENERATED_PATHS: tuple[str, ...] = ("apps/sandbox-executor/src/sandbox_executor/flow/lazy_exports.json",)


def _parse_numstat_counts(raw_insertions: str, raw_deletions: str) -> tuple[int, int]:
    try:
        return int(raw_insertions), int(raw_deletions)
    except ValueError:
        return _BINARY_DIFF_COUNT, _BINARY_DIFF_COUNT


def parse_numstat(text: str) -> list[tuple[int, int, str]]:
    entries: list[tuple[int, int, str]] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        parts = line.split("\t", 2)
        if len(parts) != 3:
            continue
        raw_ins, raw_del, file_path = parts
        ins, dels = _parse_numstat_counts(raw_ins, raw_del)
        entries.append((ins, dels, file_path.strip()))
    return entries


def _clean_diff_path(path: str) -> str:
    clean = path.strip()
    if clean.startswith("./"):
        clean = clean[2:]
    clean = clean.lstrip("/")
    if " => " in clean:
        clean = clean.split(" => ")[-1].strip().rstrip("}").strip()
    return clean


def is_metadata_path(path: str) -> bool:
    clean = _clean_diff_path(path)
    return any(clean.startswith(prefix) for prefix in METADATA_PATH_PREFIXES)


def is_generated_path(path: str) -> bool:
    return _clean_diff_path(path) in GENERATED_PATHS


def empty_diff_summary(base: str) -> str:
    *head, last = EMPTY_DIFF_EXCLUDES
    excluded = f"{', '.join(head)} and {last}" if head else last
    return f"Execution produced no changes outside {excluded} relative to {base}"


def _is_excluded(path: str, exclude: tuple[str, ...]) -> bool:
    clean = path.removeprefix("./")
    return any(clean == prefix.rstrip("/") or clean.startswith(prefix) for prefix in exclude)


def worktree_git_dir(repo_dir: str) -> str | None:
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


def index_lock_path(repo_dir: str) -> str:
    git_dir = worktree_git_dir(repo_dir)
    return os.path.join(git_dir or os.path.join(repo_dir, ".git"), "index.lock")
