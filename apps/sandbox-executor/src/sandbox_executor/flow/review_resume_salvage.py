from __future__ import annotations

from dataclasses import dataclass

from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.host_remote import HostRemoteError, push_commit
from sandbox_executor.flow.stages.touch_set_guard import _resolve_effective_touch_set, touch_set_violation
from sandbox_executor.git import GitCommandError, is_generated_path, is_metadata_path, run_git

_SALVAGE_MESSAGE = "fix(review): salvage uncommitted resolver edits of the halted iteration"
_UNTRACKED_CODE = "??"
_BOTH_SIDES_UNMERGED_CODES = ("AA", "DD")
_RENAME_OR_COPY = ("R", "C")
_GIT_FAILURES = (GitCommandError, TimeoutError, OSError)
_PUSH_FAILURES = (HostRemoteError, TimeoutError, OSError)


@dataclass(frozen=True)
class _StatusEntry:
    code: str
    path: str
    origin: str | None = None

    @property
    def is_untracked(self) -> bool:
        return self.code == _UNTRACKED_CODE

    @property
    def is_unmerged(self) -> bool:
        return "U" in self.code or self.code in _BOTH_SIDES_UNMERGED_CODES

    @property
    def has_unstaged_content(self) -> bool:
        return self.is_untracked or self.code[1] != " "

    @property
    def paths(self) -> tuple[str, ...]:
        return (self.path,) if self.origin is None else (self.path, self.origin)


def _git_output(worktree: str, args: list[str]) -> str:
    try:
        res = run_git(args, cwd=worktree, check=False)
    except (TimeoutError, OSError):
        return ""
    return res.stdout if res.returncode == 0 and isinstance(res.stdout, str) else ""


def _uncommitted_entries(worktree: str) -> list[_StatusEntry]:
    fields = iter(_git_output(worktree, ["status", "--porcelain", "-z", "--untracked-files=all"]).split("\0"))
    entries: list[_StatusEntry] = []
    for status_field in fields:
        if len(status_field) < 4:
            continue
        code, path = status_field[:2], status_field[3:]
        has_origin = any(column in _RENAME_OR_COPY for column in code)
        entries.append(_StatusEntry(code, path, next(fields, None) if has_origin else None))
    return entries


def _is_renamed_by_touch_set_matcher(path: str) -> bool:
    return "\\" in path or "=>" in path or path != path.strip() or path.startswith("`") or path.endswith("`")


def _unnamed_engine_owned_paths(named_exactly: set[str], paths: list[str]) -> set[str]:
    return {path for path in paths if (is_metadata_path(path) or is_generated_path(path)) and path not in named_exactly}


def _is_untracked_directory(entry: _StatusEntry) -> bool:
    return entry.is_untracked and entry.path.endswith("/")


def _listed_paths(entries: list[_StatusEntry]) -> list[str]:
    return [path for entry in entries for path in entry.paths]


def _has_unstageable_entry(entries: list[_StatusEntry]) -> bool:
    # why: staging an unmerged path would mark its conflict as resolved
    if any(entry.is_unmerged for entry in entries):
        return True
    # why: the touch-set matcher would judge a different name than the one staged
    return any(_is_renamed_by_touch_set_matcher(path) for path in _listed_paths(entries))


def _paths_outside_touch_set(context: FlowContext, listed: list[str]) -> set[str] | None:
    declared = _resolve_effective_touch_set(context)
    if declared is None:
        return None
    named_exactly = {entry.path for entry in declared.entries}
    # why: the matcher drops engine-owned paths before matching, so they would otherwise pass unseen
    return set(touch_set_violation(context, listed)) | _unnamed_engine_owned_paths(named_exactly, listed)


def _in_scope_entries(context: FlowContext, entries: list[_StatusEntry]) -> list[_StatusEntry]:
    if _has_unstageable_entry(entries):
        return []
    outside = _paths_outside_touch_set(context, _listed_paths(entries))
    tracked = _listed_paths([entry for entry in entries if not entry.is_untracked])
    if outside is None or not outside.isdisjoint(tracked):
        return []
    return [entry for entry in entries if entry.path not in outside and not _is_untracked_directory(entry)]


def _unstage(worktree: str, staged: list[str]) -> None:
    if not staged:
        return
    try:
        run_git(["reset", "-q", "--", *staged], cwd=worktree, check=False)
    except _GIT_FAILURES:
        return


def _commit_in_scope(context: FlowContext, worktree: str, in_scope: list[_StatusEntry]) -> str | None:
    staging = sorted(entry.path for entry in in_scope if entry.has_unstaged_content)
    pathspec = sorted({path for entry in in_scope for path in entry.paths})
    try:
        if staging:
            run_git(["add", "--", *staging], cwd=worktree)
        # why: the pathspec is never empty here, so the commit never sweeps other index content
        run_git(["commit", "-q", "-m", _SALVAGE_MESSAGE, "--", *pathspec], cwd=worktree)
        return run_git(["rev-parse", "HEAD"], cwd=worktree).stdout.strip()
    except _GIT_FAILURES as exc:
        _unstage(worktree, staging)
        context.log(f"Resume: could not commit the resolver's uncommitted edits: {exc}")
        return None


def _is_pushed(context: FlowContext, worktree: str, sha: str, branch: str) -> bool:
    try:
        push_commit(worktree, sha, branch)
    except _PUSH_FAILURES as exc:
        # why: the push may have reached the remote, and the flow-start sync pushes the branch head again and blocks
        # why: with the push error when the remote still refuses, so the local commit is not undone
        context.log(f"Resume: could not push salvage commit {sha[:12]}, which stays local: {exc}")
        return False
    return True


def _is_checked_out_execution_branch(context: FlowContext, worktree: str, branch: str) -> bool:
    if not branch or branch != context.execution_branch:
        return False
    return _git_output(worktree, ["rev-parse", "--abbrev-ref", "HEAD"]).strip() == branch


def _salvage_resolver_leftovers(context: FlowContext, worktree: str, branch: str) -> str | None:
    if context.dry_run or not _is_checked_out_execution_branch(context, worktree, branch):
        return None
    entries = _uncommitted_entries(worktree)
    in_scope = _in_scope_entries(context, entries) if entries else []
    if not in_scope:
        return None
    sha = _commit_in_scope(context, worktree, in_scope)
    if sha is None or not (context.skip_push or _is_pushed(context, worktree, sha, branch)):
        return None
    paths = ", ".join(sorted(entry.path for entry in in_scope))
    context.log(
        f"Resume: committed {len(in_scope)} uncommitted in-scope file(s) left by the halted resolver "
        f"as {sha[:12]}: {paths}"
    )
    return sha
