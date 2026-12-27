from __future__ import annotations

import contextlib
import dataclasses
import logging
import os
from collections.abc import Callable, Collection, Generator
from dataclasses import dataclass

from sandbox_executor.entrypoint.execution_workspace import ENGINE_OWNED_LEDGER_PATHS, workspace_mounted
from sandbox_executor.flow.context import FlowContext, StageResult, StageStatus
from sandbox_executor.flow.github.merge import PROTECTED_BRANCHES, _bare_branch
from sandbox_executor.flow.host_remote import HostRemoteError, push_commit, remote_error
from sandbox_executor.flow.review.background_stage_lifetime import close_stage_measurement
from sandbox_executor.flow.review.git_identity import REVIEW_GIT_ENV
from sandbox_executor.flow.review.ledger_authorship import _engine_authored_ledger_paths
from sandbox_executor.git import run_git
from sandbox_executor.ledger.fragments import PENDING_DIR_REL, select_ledger_commit_paths
from sandbox_executor.quota_park import PAYLOAD_KEY as QUOTA_PARK_KEY
from sandbox_executor.redaction import redact_agent_secrets
from sandbox_executor.review_target import ReviewTarget

logger = logging.getLogger(__name__)

# why: every row Stage 4 writes lands in one of these append-only ledgers; nothing else may enter the commit.
LEDGER_RELS: tuple[str, ...] = ENGINE_OWNED_LEDGER_PATHS
_SUPPRESS_COMMIT_ATTR = "_suppress_ledger_commit"
_BATCH_PUSH_ATTR = "_review_push_batching"
_APPROVED_HEAD_ATTR = "_approved_unpushed_heads"
_ANSWERS_ATTR = "_review_answers"


def _set_review_push_batching(context: FlowContext, enabled: bool) -> None:
    setattr(context, _BATCH_PUSH_ATTR, bool(enabled))
    setattr(context, _APPROVED_HEAD_ATTR, set())


@contextlib.contextmanager
def _review_push_batching_suspended(context: FlowContext) -> Generator[None]:
    was_batching = bool(getattr(context, _BATCH_PUSH_ATTR, False))
    if was_batching:
        setattr(context, _BATCH_PUSH_ATTR, False)
    try:
        yield
    finally:
        if was_batching:
            setattr(context, _BATCH_PUSH_ATTR, True)


def _can_batch_branch_push(context: FlowContext, branch: str | None) -> bool:
    if not branch or not getattr(context, _BATCH_PUSH_ATTR, False):
        return False
    return _ledger_branch(context) == branch


def _approved_unpushed_heads(context: FlowContext) -> frozenset[str]:
    heads = getattr(context, _APPROVED_HEAD_ATTR, None)
    return frozenset(heads) if heads else frozenset()


def _record_approved_unpushed_head(context: FlowContext, *shas: str) -> None:
    valid = [sha for sha in shas if sha]
    if not valid:
        return
    heads = getattr(context, _APPROVED_HEAD_ATTR, None)
    if not isinstance(heads, set):
        heads = set()
        setattr(context, _APPROVED_HEAD_ATTR, heads)
    heads.update(valid)


def _suppress_if_empty_pre_iter(context: FlowContext, passes: int, head_changed: bool, halted: bool) -> None:
    if passes == 0 and not head_changed and halted:
        setattr(context, _SUPPRESS_COMMIT_ATTR, True)


@dataclass(frozen=True)
class _LedgerCommit:
    sha: str
    parent: str
    pushed: bool = False


def _pending_ledger_paths(repo_dir: str) -> list[str]:
    spec = ["--", *LEDGER_RELS, PENDING_DIR_REL]
    res = run_git(["status", "--porcelain", "--untracked-files=all", *spec], cwd=repo_dir, check=False)
    if res.returncode != 0:
        return []
    return select_ledger_commit_paths(line[2:].strip() for line in (res.stdout or "").splitlines())


def _checked_out_branch(repo_dir: str) -> str | None:
    res = run_git(["rev-parse", "--show-toplevel", "--abbrev-ref", "HEAD"], cwd=repo_dir, check=False)
    lines = (res.stdout or "").splitlines() if res.returncode == 0 else []
    if len(lines) != 2 or os.path.realpath(lines[0]) != os.path.realpath(repo_dir) or lines[1] == "HEAD":
        return None
    return lines[1]


def _ledger_commit_message(iteration: int, reason: str = "") -> str:
    subject = f"chore(review): record review ledger rows ({reason or f'iteration {iteration}'})"
    trailers = ["Action-Origin: pr_review"] + ([f"Review-Iteration: {iteration}"] if iteration >= 1 else [])
    return subject + "\n\n" + "\n".join(trailers)


def _commit_ledger_rows(
    repo_dir: str, branch: str, message: str, log: Callable[[str], None] | None = None
) -> _LedgerCommit | None:
    pending = _engine_authored_ledger_paths(repo_dir, _pending_ledger_paths(repo_dir), log)
    if not pending:
        return None
    checked_out = _checked_out_branch(repo_dir)
    if checked_out != branch:
        if log:
            log(f"[Review Loop] Ledger rows left uncommitted: HEAD is {checked_out or 'detached'}, not '{branch}'.")
        return None
    parent = run_git(["rev-parse", "HEAD"], cwd=repo_dir).stdout.strip()
    run_git(["add", "--", *pending], cwd=repo_dir)
    # why: an explicit pathspec leaves other staged or modified files exactly as they were.
    run_git(["commit", "-q", "-m", message, "--", *pending], cwd=repo_dir, env={**os.environ, **REVIEW_GIT_ENV})
    return _LedgerCommit(sha=run_git(["rev-parse", "HEAD"], cwd=repo_dir).stdout.strip(), parent=parent)


# why: a resolver commit the host refused to push stays local; a ledger push must never carry it.
def _only_ledger_commits_ahead(repo_dir: str, rev: str, branch: str, approved_heads: Collection[str] = ()) -> bool:
    res = run_git(
        ["rev-list", "--first-parent", "--parents", f"refs/remotes/origin/{branch}..{rev}"],
        cwd=repo_dir,
        check=False,
    )
    if res.returncode != 0:
        return False
    for line in (res.stdout or "").splitlines():
        shas = line.split()
        if len(shas) < 2:
            return False
        if shas[0] in approved_heads:
            continue
        if len(shas) != 2:
            return False
        names = run_git(["diff-tree", "--no-commit-id", "--name-only", "-r", shas[0]], cwd=repo_dir, check=False)
        committed_paths = (names.stdout or "").splitlines()
        if names.returncode != 0 or select_ledger_commit_paths(committed_paths) != committed_paths:
            return False
    return True


def _push_ledger_commit(context: FlowContext, commit: _LedgerCommit, branch: str) -> _LedgerCommit:
    if not _only_ledger_commits_ahead(context.target_worktree, commit.sha, branch, _approved_unpushed_heads(context)):
        _warn(context, f"pushing ledger commit {commit.sha[:8]} refused: it sits on unpushed non-ledger commits")
        return commit
    try:
        push_commit(context.target_worktree, commit.sha, branch)
    except HostRemoteError as exc:
        _warn(context, f"pushing ledger commit {commit.sha[:8]} failed: {exc}")
        return commit
    setattr(context, _APPROVED_HEAD_ATTR, set())
    return dataclasses.replace(commit, pushed=True)


def _warn(context: FlowContext, detail: str) -> None:
    msg = f"[Review Loop] Warning: {redact_agent_secrets(detail)}"
    logger.warning(msg)
    context.log(msg)


def _ledger_branch(context: FlowContext) -> str | None:
    branch = context.execution_branch
    # why: inside a role container the host commits the mounted worktree.
    if context.dry_run or workspace_mounted() or not branch or _bare_branch(branch) in PROTECTED_BRANCHES:
        return None
    return branch


def _never_raising[T](context: FlowContext, action: str, step: Callable[[], T]) -> T | None:
    try:
        return step()
    except Exception as exc:
        _warn(context, f"{action} failed: {exc}")
        return None


# why: uncommitted rows are lost on a worktree reset and twice blocked a target-branch merge by hand.
# why: this never raises: it runs at iteration boundaries, before conflict merges and as Stage 4's exit backstop.
# why: push=False defers the push so Stage 5 publishes the rows with its calibration commits; two pushes cancelled CI.
def _commit_pending_ledger_rows(
    context: FlowContext, iteration: int, reason: str = "", *, push: bool = True
) -> _LedgerCommit | None:
    branch = None if getattr(context, _SUPPRESS_COMMIT_ATTR, False) else _ledger_branch(context)
    if branch is None:
        return None
    return _never_raising(
        context, "committing ledger rows", lambda: _commit_and_push_rows(context, branch, iteration, reason, push)
    )


def _commit_and_push_rows(
    context: FlowContext, branch: str, iteration: int, reason: str, push: bool
) -> _LedgerCommit | None:
    message = _ledger_commit_message(iteration, reason)
    commit = _commit_ledger_rows(context.target_worktree, branch, message, context.log)
    if commit is None:
        if push and not context.skip_push and _approved_unpushed_heads(context):
            _push_ledger_commits_ahead(context, branch)
        return None
    context.log(f"[Review Loop] Committed ledger rows at {commit.sha[:8]} ({reason or f'iteration {iteration}'}).")
    if context.skip_push or not push:
        return commit
    return _push_ledger_commit(context, commit, branch)


def _push_deferred_ledger_commits(context: FlowContext) -> bool:
    branch = _ledger_branch(context)
    if branch is None or context.skip_push:
        return False
    pushed = _never_raising(
        context, "pushing deferred ledger commits", lambda: _push_ledger_commits_ahead(context, branch)
    )
    return bool(pushed)


def _verified_rev(repo_dir: str, ref: str) -> str:
    res = run_git(["rev-parse", "--verify", "-q", f"{ref}^{{commit}}"], cwd=repo_dir, check=False)
    return (res.stdout or "").strip() if res.returncode == 0 else ""


def _push_ledger_commits_ahead(context: FlowContext, branch: str) -> bool:
    error = _push_ledger_only_tip_error(context, branch)
    if error:
        _warn(context, f"pushing deferred ledger commits to '{branch}' refused: {error}")
    return error is None


def _is_ancestor(repo_dir: str, ancestor: str, descendant: str) -> bool:
    return run_git(["merge-base", "--is-ancestor", ancestor, descendant], cwd=repo_dir, check=False).returncode == 0


def _first_parent_commits(repo_dir: str, base_sha: str, head_sha: str) -> tuple[str, ...]:
    resolved_base = _verified_rev(repo_dir, base_sha) if base_sha else ""
    if not resolved_base or not head_sha:
        return ()
    res = run_git(
        ["rev-list", "--first-parent", "--parents", f"{resolved_base}..{head_sha}"],
        cwd=repo_dir,
        check=False,
    )
    if res.returncode != 0:
        return ()
    commits: list[str] = []
    last_first_parent = ""
    for line in (res.stdout or "").splitlines():
        parts = line.split()
        if len(parts) < 2:
            return ()
        commits.append(parts[0])
        last_first_parent = parts[1]
    return tuple(commits) if commits and last_first_parent == resolved_base else ()


def _unpushed_tip_refusal(context: FlowContext, branch: str) -> str | None:
    repo_dir = context.target_worktree
    local = _verified_rev(repo_dir, f"refs/heads/{branch}")
    origin = _verified_rev(repo_dir, f"refs/remotes/origin/{branch}")
    if not local or (origin and _is_ancestor(repo_dir, local, origin)):
        return None
    if context.skip_push:
        return "pushing is skipped"
    if not origin or not _is_ancestor(repo_dir, origin, local):
        return "it holds commits beyond the ledger rows, which are never pushed"
    if not _only_ledger_commits_ahead(repo_dir, local, branch, _approved_unpushed_heads(context)):
        return "it holds commits beyond the ledger rows, which are never pushed"
    return None


# why: the single owner of the ledger-only push rule, shared by Stage 4 exit and the conflict gate.
def _push_ledger_only_tip_error(context: FlowContext, branch: str) -> str | None:
    repo_dir = context.target_worktree
    local = _verified_rev(repo_dir, f"refs/heads/{branch}")
    origin = _verified_rev(repo_dir, f"refs/remotes/origin/{branch}")
    if not local or (origin and _is_ancestor(repo_dir, local, origin)):
        return None
    if refusal := _unpushed_tip_refusal(context, branch):
        return refusal
    error = remote_error(push_commit, repo_dir, local, branch)
    if error is None:
        setattr(context, _APPROVED_HEAD_ATTR, set())
        context.log(f"[Review Loop] Pushed deferred ledger commits up to {local[:8]} to '{branch}'.")
    return error


# why: a ledger-only move is no diff change for convergence.
def _advance_past_ledger_commit(
    target: ReviewTarget | None, prev_head_sha: str, commit: _LedgerCommit | None
) -> tuple[ReviewTarget | None, str]:
    if target is None or commit is None or commit.parent != target.head_sha:
        return target, prev_head_sha
    carried = commit.sha if prev_head_sha == target.head_sha else prev_head_sha
    return dataclasses.replace(target, head_sha=commit.sha), carried


def _stage5_follows(context: FlowContext, review_result: StageResult | None) -> bool:
    approved = review_result is not None and review_result.status == StageStatus.APPROVED
    return approved and context.auto_calibrate and not context.skip_calibrate


def _ledger_stay_local_reason(review_result: StageResult | None) -> str | None:
    if review_result is None:
        return None
    if isinstance((review_result.payload or {}).get(QUOTA_PARK_KEY), dict):
        return "while Stage 4 waits for a quota reset"
    if review_result.status == StageStatus.FAILED:
        return "after a failed Stage 4 until the resumed run's next push"
    return None


def _reopen_answers_of_unpushed_commits(context: FlowContext) -> None:
    unpushed = _approved_unpushed_heads(context)
    reopened = [item for item in getattr(context, _ANSWERS_ATTR, ()) if item.get("commit_sha") in unpushed]
    if reopened:
        context.carried_review_findings = [*context.carried_review_findings, *reopened]
        context.log(f"[Review Loop] {len(reopened)} finding(s) stay open: the commit of the fix is not on origin.")


def _close_review_stage(
    context: FlowContext,
    on_branch: list[str],
    restore: Callable[..., object],
    review_result: StageResult | None = None,
) -> None:
    closed = False
    try:
        try:
            close_stage_measurement(context)
        finally:
            if on_branch:
                # why: restoring first re-attaches a HEAD left detached at the tip, so its rows are committed.
                restore(context.target_worktree, on_branch[0], "Stage 4 review loop", context.log, run_git)
                _commit_pending_ledger_rows(context, context.review_iterations_done, "stage 4 exit", push=False)
        closed = True
    finally:
        setattr(context, _SUPPRESS_COMMIT_ATTR, False)
        has_approved = bool(_approved_unpushed_heads(context))
        stay_local_reason = None if has_approved else _ledger_stay_local_reason(review_result)
        # why: a ledger-only head starts a CI run on an unchanged tree; the resume pushes the rows with its next push.
        if stay_local_reason:
            context.log(f"[Review Loop] Ledger rows stay local {stay_local_reason}.")
        elif has_approved or not (closed and _stage5_follows(context, review_result)):
            _push_deferred_ledger_commits(context)
            _reopen_answers_of_unpushed_commits(context)
        _set_review_push_batching(context, False)
