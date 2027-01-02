from __future__ import annotations

import contextlib
import dataclasses
import os
import subprocess
from datetime import UTC, datetime

from sandbox_executor.failure_mode_leftovers import is_untracked_failure_mode_leftover
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.review.resolver import ResolverOutcome
from sandbox_executor.git import run_git
from sandbox_executor.git_object_retry import is_unreadable_object_text
from sandbox_executor.ledger.fragments import select_ledger_commit_paths

_PARTIAL_DIR_NAME = "holon-resolver-partial"
_SAVED_FIX_KEY = "saved_resolver_fix"


class _PartialEditsError(Exception):
    pass


@dataclasses.dataclass(frozen=True)
class _SavedPartialEdits:
    patch_path: str
    tracked: list[str]
    new: list[str]


def _git_failure_line(res: subprocess.CompletedProcess[str]) -> str:
    lines = [line.strip() for line in (res.stderr or res.stdout or "").splitlines() if line.strip()]
    if not lines:
        return f"exit {res.returncode}"
    for line in lines:
        if is_unreadable_object_text(line):
            return line
    return lines[-1]


def _git_or_raise(args: list[str], repo: str, env: dict[str, str] | None = None) -> str:
    res = run_git(args, cwd=repo, check=False, env=env)
    if res.returncode != 0:
        raise _PartialEditsError(f"git {args[0]} failed: {_git_failure_line(res)}")
    return res.stdout or ""


def _uncommitted_resolver_paths(repo: str, *, skip_failure_mode_leftovers: bool = False) -> list[str]:
    status = _git_or_raise(["status", "--porcelain", "-z", "--untracked-files=all", "--no-renames"], repo)
    records = [record for record in status.split("\0") if len(record) >= 4]
    if skip_failure_mode_leftovers:
        records = [record for record in records if not is_untracked_failure_mode_leftover(record)]
    paths = [record[3:] for record in records]
    ledger_paths = select_ledger_commit_paths(paths)
    return [path for path in paths if path not in ledger_paths]


def _partial_patch_dir(repo: str) -> str:
    git_dir = _git_or_raise(["rev-parse", "--absolute-git-dir"], repo).strip()
    if not git_dir:
        raise _PartialEditsError("git rev-parse --absolute-git-dir printed nothing")
    # why: inside the git dir the patch is never part of the working tree, so it is neither committed nor restored.
    partial_dir = os.path.join(git_dir, _PARTIAL_DIR_NAME)
    os.makedirs(partial_dir, exist_ok=True)
    return partial_dir


def _write_scratch_index_patch(repo: str, paths: list[str], patch_path: str) -> None:
    scratch_index = f"{patch_path}.index"
    # why: a scratch index leaves the resolver's staged state in the real index unchanged if saving fails.
    env = {**os.environ, "GIT_INDEX_FILE": scratch_index}
    try:
        _git_or_raise(["read-tree", "HEAD"], repo, env)
        _git_or_raise(["update-index", "--add", "--remove", "--", *paths], repo, env)
        _git_or_raise(
            [
                "diff",
                "--cached",
                "--binary",
                "--no-renames",
                "--no-ext-diff",
                "--no-color",
                "--src-prefix=a/",
                "--dst-prefix=b/",
                f"--output={patch_path}",
                "HEAD",
            ],
            repo,
            env,
        )
    finally:
        _discard_file(scratch_index)
    if not os.path.getsize(patch_path):
        raise _PartialEditsError("the uncommitted paths hold no change against HEAD")


def _paths_in_head(repo: str, paths: list[str]) -> set[str]:
    listed = _git_or_raise(["--literal-pathspecs", "ls-tree", "-z", "--name-only", "HEAD", "--", *paths], repo)
    return set(listed.split("\0")) - {""}


def _save_partial_edits(repo: str, iteration: int, paths: list[str]) -> _SavedPartialEdits:
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    patch_path = os.path.join(_partial_patch_dir(repo), f"iter-{iteration}-{stamp}.patch")
    try:
        _write_scratch_index_patch(repo, paths, patch_path)
        _git_or_raise(["apply", "--check", "--reverse", patch_path], repo)
        in_head = _paths_in_head(repo, paths)
    except (_PartialEditsError, OSError, UnicodeError):
        _discard_file(patch_path)
        raise
    return _SavedPartialEdits(
        patch_path, [path for path in paths if path in in_head], [path for path in paths if path not in in_head]
    )


def _discard_file(path: str) -> None:
    with contextlib.suppress(FileNotFoundError):
        os.remove(path)


def _remove_empty_parents(repo: str, path: str) -> None:
    root = os.path.realpath(repo)
    parent = os.path.dirname(os.path.join(root, path))
    while parent != root and parent.startswith(root + os.sep) and not os.listdir(parent):
        os.rmdir(parent)
        parent = os.path.dirname(parent)


def _restore_paths_to_head(repo: str, saved: _SavedPartialEdits) -> None:
    if saved.tracked:
        _git_or_raise(["--literal-pathspecs", "checkout", "HEAD", "--", *saved.tracked], repo)
    if not saved.new:
        return
    _git_or_raise(["--literal-pathspecs", "rm", "-q", "--cached", "--ignore-unmatch", "--", *saved.new], repo)
    for path in saved.new:
        _discard_file(os.path.join(repo, path))
        _remove_empty_parents(repo, path)


def _partial_note(count: int, patch_path: str) -> str:
    return f"partial resolver edits to {count} file(s) saved at {patch_path} (git apply restores them)"


def _worktree_edits_note(repo: str, reason: Exception) -> str:
    return f"could not write partial resolver edits patch ({reason}); edits are still in the worktree at {repo}"


def _saved_fix_record(context: FlowContext) -> str:
    recorded = context.review_state.get(_SAVED_FIX_KEY)
    return recorded if isinstance(recorded, str) else ""


def _forget_saved_fix(context: FlowContext) -> None:
    if _SAVED_FIX_KEY in context.review_state:
        del context.review_state[_SAVED_FIX_KEY]


def _record_saved_fix(context: FlowContext, patch_path: str) -> None:
    # why: a caller whose context has no review state still gets its edits saved and its outcome back.
    review_state = getattr(context, "review_state", None)
    if isinstance(review_state, dict):
        review_state[_SAVED_FIX_KEY] = patch_path


def _preserve_partial_resolver_edits(context: FlowContext, iteration: int, outcome: ResolverOutcome) -> ResolverOutcome:
    if not outcome.error:
        return outcome
    repo = context.repo_dir
    try:
        paths = _uncommitted_resolver_paths(repo, skip_failure_mode_leftovers=True)
        saved = _save_partial_edits(repo, iteration, paths) if paths else None
    except (_PartialEditsError, OSError, UnicodeError) as exc:
        context.log(f"[Review Loop] Could not save partial resolver edits: {exc}; worktree left as it was.")
        if isinstance(exc, _PartialEditsError) and os.path.exists(os.path.join(repo, ".git")):
            return dataclasses.replace(outcome, error=f"{_worktree_edits_note(repo, exc)}; {outcome.error}")
        return outcome
    if saved is None:
        return outcome
    try:
        _restore_paths_to_head(repo, saved)
    except (_PartialEditsError, OSError) as exc:
        context.log(
            f"[Review Loop] Saved partial resolver edits at {saved.patch_path} "
            f"but could not restore them to HEAD: {exc}."
        )
        return dataclasses.replace(
            outcome,
            error=(
                f"{_partial_note(len(paths), saved.patch_path)}; "
                f"edits are still in the worktree at {repo}; {outcome.error}"
            ),
        )
    else:
        _record_saved_fix(context, saved.patch_path)
        context.log(
            f"[Review Loop] Saved partial resolver edits to {len(paths)} file(s) at {saved.patch_path}; "
            "restored them to HEAD."
        )
    return dataclasses.replace(outcome, error=f"{_partial_note(len(paths), saved.patch_path)}; {outcome.error}")
