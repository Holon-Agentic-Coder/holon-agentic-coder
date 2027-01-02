from __future__ import annotations

import itertools
import os
from collections.abc import Callable, Iterator
from dataclasses import dataclass

from sandbox_executor.flow.ledger_interleave import LEDGER_DIR_PREFIX
from sandbox_executor.git import GitCommandError, run_git
from sandbox_executor.redaction import redact_agent_secrets

_MAX_DEPTH = 50
_LISTED_PATHS = 10
_SHORT_SHA_LENGTH = 12
_GIT_FAILURES = (GitCommandError, OSError)
_IN_PROGRESS_MARKERS = (
    "MERGE_HEAD",
    "CHERRY_PICK_HEAD",
    "REVERT_HEAD",
    "sequencer",
    "rebase-merge",
    "rebase-apply",
)


@dataclass(frozen=True)
class _StaleWorktreeVerdict:
    recoverable: bool
    base_sha: str
    paths: tuple[str, ...]
    reason: str
    commits_ahead: int = 0


@dataclass(frozen=True)
class _CandidateChanges:
    commit: str
    commits_ahead: int
    work_paths: frozenset[str]


def _records(worktree: str, *args: str, separator: str = "\0") -> tuple[str, ...]:
    output = run_git(["--literal-pathspecs", *args], cwd=worktree).stdout
    return tuple(record for record in output.split(separator) if record)


def _listed(paths: tuple[str, ...]) -> str:
    shown = ", ".join(paths[:_LISTED_PATHS])
    return shown if len(paths) <= _LISTED_PATHS else f"{shown} and {len(paths) - _LISTED_PATHS} more"


def _is_worktree_root(worktree: str) -> bool:
    if not worktree or not os.path.isdir(worktree):
        return False
    res = run_git(["rev-parse", "--show-toplevel"], cwd=worktree, check=False)
    top = (res.stdout or "").strip() if res.returncode == 0 else ""
    return bool(top) and os.path.realpath(top) == os.path.realpath(worktree)


def _operation_in_progress(worktree: str) -> str | None:
    git_dir = run_git(["rev-parse", "--absolute-git-dir"], cwd=worktree).stdout.strip()
    return next((marker for marker in _IN_PROGRESS_MARKERS if os.path.exists(os.path.join(git_dir, marker))), None)


def _precondition_refusal(worktree: str) -> str | None:
    if run_git(["symbolic-ref", "-q", "HEAD"], cwd=worktree, check=False).returncode != 0:
        return "HEAD is detached"
    marker = _operation_in_progress(worktree)
    if marker:
        return f"an operation is in progress ({marker})"
    edited = _records(worktree, "diff", "--name-only", "--no-renames", "-z", "--")
    if edited:
        return f"paths changed after staging: {_listed(edited)}"
    return None


def _entries(records: tuple[str, ...], blob_field: int) -> dict[str, tuple[str, str]]:
    entries: dict[str, tuple[str, str]] = {}
    for record in records:
        meta, _, path = record.partition("\t")
        fields = meta.split(" ")
        entries[path] = (fields[0], fields[blob_field])
    return entries


def _index_entries(worktree: str, paths: tuple[str, ...]) -> dict[str, tuple[str, str]]:
    entries = _entries(_records(worktree, "ls-files", "-s", "-z", "--", *paths), 1)
    return {path: entry for path, entry in entries.items() if path in paths}


def _tree_entries(worktree: str, commit: str, paths: tuple[str, ...]) -> dict[str, tuple[str, str]]:
    entries = _entries(_records(worktree, "ls-tree", "-r", "-z", commit, "--", *paths), 2)
    return {path: entry for path, entry in entries.items() if path in paths}


# why: ledger-only commits land on the branch while the index is stale, so their paths may or may not be staged
def _candidates(worktree: str, max_depth: int) -> Iterator[_CandidateChanges]:
    walk = _records(worktree, "rev-list", "--first-parent", f"--max-count={max_depth + 1}", "HEAD", separator="\n")
    work_paths: set[str] = set()
    for ahead, (newer, candidate) in enumerate(itertools.pairwise(walk), start=1):
        changed = _records(worktree, "diff-tree", "--name-only", "-r", "--no-renames", "-z", candidate, newer)
        if not all(path.startswith(LEDGER_DIR_PREFIX) for path in changed):
            work_paths.update(changed)
        yield _CandidateChanges(candidate, ahead, frozenset(work_paths))


def _matches(worktree: str, candidate: _CandidateChanges, staged: tuple[str, ...]) -> bool:
    branch_changes = frozenset(
        _records(worktree, "diff", "--name-only", "--no-renames", "-z", candidate.commit, "HEAD")
    )
    required = branch_changes & candidate.work_paths
    if not required or not required <= set(staged) <= branch_changes:
        return False
    return _tree_entries(worktree, candidate.commit, staged) == _index_entries(worktree, staged)


def _parent_prefixes(path: str) -> tuple[str, ...]:
    parts = path.split("/")
    return tuple("/".join(parts[:index]) for index in range(1, len(parts)))


def _blocking_path(worktree: str, path: str, index: dict[str, tuple[str, str]]) -> str | None:
    for parent in _parent_prefixes(path):
        full = os.path.join(worktree, parent)
        if not os.path.lexists(full):
            return None
        if os.path.islink(full) or not os.path.isdir(full):
            return None if parent in index else parent
    return path if path not in index and os.path.lexists(os.path.join(worktree, path)) else None


def _paths_in_the_way(worktree: str, staged: tuple[str, ...]) -> tuple[str, ...]:
    candidates = tuple(dict.fromkeys(p for path in staged for p in (*_parent_prefixes(path), path)))
    index = _index_entries(worktree, candidates)
    blocked = (_blocking_path(worktree, path, index) for path in staged)
    return tuple(dict.fromkeys(path for path in blocked if path is not None))


def _inspect_stale_worktree(worktree: str, max_depth: int = _MAX_DEPTH) -> _StaleWorktreeVerdict | None:
    if not _is_worktree_root(worktree):
        return None
    staged = _records(worktree, "diff", "--cached", "--name-only", "--no-renames", "-z", "HEAD", "--")
    if not staged:
        return None
    refusal = _precondition_refusal(worktree)
    if refusal:
        return _StaleWorktreeVerdict(False, "", staged, refusal)
    match = next((c for c in _candidates(worktree, max_depth) if _matches(worktree, c, staged)), None)
    if match is None:
        reason = f"staged changes are not the content of one of the last {max_depth} commits: {_listed(staged)}"
        return _StaleWorktreeVerdict(False, "", staged, reason)
    blocked = _paths_in_the_way(worktree, staged)
    if blocked:
        reason = f"untracked files are in the way of the branch head: {_listed(blocked)}"
        return _StaleWorktreeVerdict(False, "", staged, reason)
    return _StaleWorktreeVerdict(True, match.commit, staged, "", match.commits_ahead)


# why: a path-scoped restore touches only content proven equal to an earlier commit of the branch; a hard reset or a
# why: clean on a flow worktree could discard operator work
def _bring_to_head(worktree: str, log: Callable[[str], None]) -> bool:
    verdict = _inspect_stale_worktree(worktree)
    if verdict is None or not verdict.recoverable:
        log(f"Resume: the flow worktree {worktree} changed while it was inspected; it was left untouched.")
        return False
    run_git(
        ["--literal-pathspecs", "restore", "--source=HEAD", "--staged", "--worktree", "--", *verdict.paths],
        cwd=worktree,
    )
    if _records(worktree, "status", "--porcelain", "-z", "--", *verdict.paths):
        log(f"Resume: the recovered paths in {worktree} still differ from HEAD: {_listed(verdict.paths)}.")
        return False
    log(
        f"Resume: the flow worktree {worktree} was stale at {verdict.base_sha[:_SHORT_SHA_LENGTH]}; brought "
        f"{len(verdict.paths)} path(s) to HEAD, which is {verdict.commits_ahead} commit(s) ahead of it: "
        f"{_listed(verdict.paths)}."
    )
    return True


def _recover_stale_worktree(worktree: str, dry_run: bool, log: Callable[[str], None]) -> bool:
    try:
        verdict = _inspect_stale_worktree(worktree)
        if verdict is None:
            return False
        if not verdict.recoverable:
            log(
                f"Resume: the staged changes in {worktree} are not a stale earlier commit; left untouched: "
                f"{verdict.reason}."
            )
            return False
        if dry_run:
            log(
                f"Dry run: the flow worktree {worktree} is stale at {verdict.base_sha[:_SHORT_SHA_LENGTH]} and "
                f"would be brought to HEAD: {_listed(verdict.paths)}."
            )
            return False
        return _bring_to_head(worktree, log)
    except _GIT_FAILURES as exc:
        log(
            f"Resume: could not inspect the flow worktree {worktree} for a stale index: "
            f"{redact_agent_secrets(str(exc))}"
        )
        return False
