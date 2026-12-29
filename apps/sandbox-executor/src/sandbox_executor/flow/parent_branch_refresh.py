from __future__ import annotations

import functools

from sandbox_executor.flow.conflict_classes import classify_merge_conflicts
from sandbox_executor.flow.conflict_classes_resolve import resolve_mechanical
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.git_refs import _has_origin_remote, _is_ancestor_commit, fast_forward_local_branch
from sandbox_executor.flow.host_remote import HostRemoteError, fetch_base
from sandbox_executor.flow.merge_git import git_out
from sandbox_executor.flow.target_sync_branch import _checkout_active_branch, _restore_checked_out_branch, _rev_sha
from sandbox_executor.flow.target_sync_merge import merge_verification_error, unmerged_paths
from sandbox_executor.git import run_git
from sandbox_executor.ledger.promoted_fragment import PromotedFragmentRefused
from sandbox_executor.merge_commit_guard import (
    MergeGuardError,
    end_failed_merge,
    record_merge,
    settle_leftover_merge,
    start_merge,
    verify_merge_commit,
)

_ABSENT_REMOTE_REF = "couldn't find remote ref"
_SHORT_SHA = 12


def _fetched_remote_sha(worktree: str, branch: str) -> tuple[str, str | None]:
    try:
        fetch_base(worktree, branch)
    except HostRemoteError as exc:
        if _ABSENT_REMOTE_REF in exc.detail.lower():
            return "", None
        return "", f"could not fetch plan branch '{branch}' from origin before the target sync: {exc.detail}"
    return _rev_sha(worktree, f"refs/remotes/origin/{branch}"), None


def _fast_forward_error(context: FlowContext, branch: str, remote_sha: str) -> str | None:
    if not fast_forward_local_branch(context, branch, remote_sha):
        return f"could not fast-forward plan branch '{branch}' to origin/{branch} at {remote_sha[:_SHORT_SHA]}"
    context.log(f"[Target Sync] fast-forwarded plan branch '{branch}' to origin/{branch} at {remote_sha[:_SHORT_SHA]}")
    return None


def _unsettled_conflict_error(worktree: str, branch: str) -> str | None:
    conflicted = unmerged_paths(worktree)
    try:
        outcome = resolve_mechanical(worktree, classify_merge_conflicts(worktree, conflicted))
    except PromotedFragmentRefused as exc:
        return f"merge of origin/{branch} into plan branch '{branch}' was aborted: {exc}"
    if outcome.code_paths:
        return (
            f"plan branch '{branch}' conflicts with origin/{branch} in {', '.join(outcome.code_paths)}; "
            "the merge was aborted and both branches are unchanged"
        )
    if verification := merge_verification_error(worktree, conflicted):
        return f"merge of origin/{branch} into plan branch '{branch}' was aborted: {verification}"
    return None


def _commit_error(worktree: str, branch: str, message: str) -> str | None:
    commit = run_git(["commit", "--no-edit", "-m", message], cwd=worktree, check=False)
    if commit.returncode == 0:
        return None
    detail = (commit.stderr or "").strip() if isinstance(commit.stderr, str) else ""
    return f"merge commit of origin/{branch} into plan branch '{branch}' failed and was aborted: {detail}"


def _is_held_once_settled(worktree: str, remote_sha: str) -> tuple[bool, str | None]:
    git = functools.partial(run_git, cwd=worktree, check=False)
    try:
        settle_leftover_merge(git)
    except MergeGuardError as exc:
        return False, str(exc)
    return git(["merge-base", "--is-ancestor", remote_sha, "HEAD"]).returncode == 0, None


def _merge_remote_tip(worktree: str, branch: str, remote_sha: str) -> str | None:
    message = f"sync: take in origin/{branch} at {remote_sha[:_SHORT_SHA]}"
    git = functools.partial(run_git, cwd=worktree, check=False)
    try:
        record = record_merge(git, remote_sha)
        # why: a merge commit keeps unpushed local commits such as ledger rows, which a rebase or reset would drop
        start = start_merge(git, record, ["merge", "--no-ff", "--no-commit", "-m", message, remote_sha])
        if not start.in_progress:
            end_failed_merge(git, record)
            return f"merge of origin/{branch} into plan branch '{branch}' did not start: {start.git_text}"
        error = None
        try:
            error = _unsettled_conflict_error(worktree, branch) or _commit_error(worktree, branch, message)
        finally:
            # why: a merge left in progress would block the target sync and every later checkout of the flow worktree
            ending = verify_merge_commit(git, record)
    except MergeGuardError as exc:
        return str(exc)
    if ending.landed:
        return None
    if error is None:
        return f"merge commit of origin/{branch} into plan branch '{branch}' failed: {ending.message}"
    return error if ending.unchanged else f"{error} {ending.message}"


def _merge_diverged_remote(context: FlowContext, branch: str, remote_sha: str) -> str | None:
    worktree = context.target_worktree
    # why: uncommitted tracked changes such as a running stage's ledger rows must never be swept into the merge commit
    if git_out(worktree, "status", "--porcelain", "--untracked-files=no").strip():
        return (
            f"plan branch '{branch}' diverged from origin/{branch} and the worktree has uncommitted tracked changes; "
            "commit them before the target sync"
        )
    prev, detached, checkout_error = _checkout_active_branch(context, branch, f"refs/heads/{branch}")
    if checkout_error is not None:
        return f"could not check out plan branch '{branch}' to take in origin/{branch}: {checkout_error}"
    try:
        # why: a branch that was put back may hold the origin tip already, and then there is no merge to start
        is_held, error = _is_held_once_settled(worktree, remote_sha)
        if error is None and not is_held:
            error = _merge_remote_tip(worktree, branch, remote_sha)
    finally:
        _restore_checked_out_branch(worktree, prev, detached, branch)
    origin_tip = f"origin/{branch} at {remote_sha[:_SHORT_SHA]}"
    if is_held:
        context.log(f"[Target Sync] settled plan branch '{branch}' already holds {origin_tip}; no merge was made")
    elif error is None:
        context.log(f"[Target Sync] merged {origin_tip} into plan branch '{branch}'")
    return error


def take_in_remote_plan_branch(context: FlowContext, branch: str) -> str | None:
    worktree = context.target_worktree
    if not _has_origin_remote(worktree):
        return None
    remote_sha, fetch_error = _fetched_remote_sha(worktree, branch)
    if fetch_error is not None:
        return fetch_error
    local_sha = _rev_sha(worktree, f"refs/heads/{branch}")
    if not remote_sha or not local_sha or _is_ancestor_commit(worktree, remote_sha, local_sha):
        return None
    if _is_ancestor_commit(worktree, local_sha, remote_sha):
        return _fast_forward_error(context, branch, remote_sha)
    return _merge_diverged_remote(context, branch, remote_sha)
