from __future__ import annotations

import subprocess
import sys

from sandbox_executor.flow.calibrate_fetch_retry import _fetch_execution_branch_with_retry
from sandbox_executor.flow.calibrate_rebuild import (
    CalibrationSyncError,
    holds_only_calibration_commits,
    is_ancestor,
    rebuild_calibrated_branch,
    stale_calibrated_refs,
)
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.git_refs import fast_forward_local_branch
from sandbox_executor.flow.github.pr import check_pr_mergeability
from sandbox_executor.flow.host_remote import DEFAULT_REMOTE, HostRemoteError, _retry_transient_push
from sandbox_executor.flow.review.ledger_commit import _commit_pending_ledger_rows, _only_ledger_commits_ahead
from sandbox_executor.flow.review.proxy_env import review_proxy_env
from sandbox_executor.git import run_git
from sandbox_executor.ledger.fragments import select_ledger_commit_paths
from sandbox_executor.plan_paths import (
    bare_branch,
    calibration_report_for_branch,
    is_child_plan_branch,
    legacy_calibration_report_rel,
    plan_branch_of,
    split_plan_branch,
)
from sandbox_executor.ref_names import calibration_branch, from_branch_ref

_MERGED_FOLLOW_UP_ATTR = "_stage5_merged_follow_up"


class StartingBranchRestoreError(RuntimeError):
    def __init__(self, branch: str, detail: str, dirty_paths: list[str]) -> None:
        self.branch = branch
        self.detail = detail
        self.dirty_paths = list(dirty_paths)
        uncommitted = f"; uncommitted paths: {', '.join(dirty_paths)}" if dirty_paths else ""
        super().__init__(
            f"could not restore starting branch '{branch}': {detail or 'git checkout exited non-zero'}{uncommitted}"
        )


def _rev(repo_dir: str, ref: str, run=None) -> str:
    res = (run or run_git)(["rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"], cwd=repo_dir, check=False)
    return res.stdout.strip() if res.returncode == 0 and isinstance(res.stdout, str) else ""


def _divergence_message(repo_dir: str, branch: str, local_sha: str, origin_sha: str) -> str:
    local_range = f"refs/remotes/{DEFAULT_REMOTE}/{branch}..refs/heads/{branch}"
    count = run_git(["rev-list", "--count", local_range, "--"], cwd=repo_dir, check=False)
    local_only = count.stdout.strip() if count.returncode == 0 else "some"
    return (
        f"local branch '{branch}' ({local_sha[:12]}) holds {local_only} commit(s) that origin/{branch} "
        f"({origin_sha[:12]}) does not have. Calibrating it would analyse a head the reviewers never approved. "
        f"Recover by pushing the local commits (`git push origin {branch}`) or by resetting the local branch "
        f"deliberately (`git branch -f {branch} origin/{branch}`), then resume Stage 5."
    )


def _local_tip_ahead_only_by_ledger_commits(context: FlowContext, local_sha: str, origin_sha: str) -> str:
    repo_dir, branch = context.target_worktree, str(context.execution_branch)
    if not is_ancestor(repo_dir, origin_sha, local_sha) or not _only_ledger_commits_ahead(repo_dir, local_sha, branch):
        raise CalibrationSyncError(_divergence_message(repo_dir, branch, local_sha, origin_sha))
    context.log(
        f"Stage 5 sync: '{branch}' is ahead of origin only by ledger commits; they ride with the calibration push."
    )
    return local_sha


def _fetch_execution_branch(context: FlowContext, branch: str) -> None:
    try:
        _fetch_execution_branch_with_retry(context, branch)
    except HostRemoteError as exc:
        pr_state, pr_number = _read_pr_state(context)
        if pr_state == "MERGED":
            suffix = f" (#{pr_number})" if pr_number is not None else ""
            context.log(
                f"Stage 5 sync: PR merged before calibration{suffix}; skipping fetch of deleted origin/{branch}."
            )
            return
        if _rev(context.target_worktree, f"refs/remotes/{DEFAULT_REMOTE}/{branch}") and not context.skip_push:
            raise CalibrationSyncError(f"could not fetch origin/{branch} ({exc}); its ref may be stale.") from exc
        context.log(f"Warning: could not fetch origin/{branch} before calibration ({exc}); sync not confirmed.")


def _commit_sync_ledger_rows(context: FlowContext, branch: str, local_sha: str) -> str:
    head = run_git(["symbolic-ref", "--short", "-q", "HEAD"], cwd=context.target_worktree, check=False)
    if head.returncode != 0 or not isinstance(head.stdout, str) or head.stdout.strip() != branch:
        return local_sha
    commit = _commit_pending_ledger_rows(context, context.review_iterations_done, "stage 5 sync", push=False)
    return commit.sha if commit is not None else local_sha


def sync_execution_ref(context: FlowContext) -> str | None:
    branch = context.execution_branch
    if context.dry_run or not branch:
        return None
    repo_dir = context.target_worktree
    _fetch_execution_branch(context, branch)
    local_sha = _rev(repo_dir, f"refs/heads/{branch}")
    origin_sha = _rev(repo_dir, f"refs/remotes/{DEFAULT_REMOTE}/{branch}")
    if origin_sha and (not local_sha or (local_sha != origin_sha and is_ancestor(repo_dir, local_sha, origin_sha))):
        if fast_forward_local_branch(context, branch, origin_sha):
            context.log(f"Stage 5 sync: fast-forwarded '{branch}' to origin head {origin_sha[:12]}.")
            local_sha = origin_sha
        else:
            context.log(f"Stage 5 sync: could not move '{branch}'; calibrating from origin head {origin_sha[:12]}.")
            return origin_sha
    local_sha = _commit_sync_ledger_rows(context, branch, local_sha)
    if not origin_sha:
        context.log(f"Stage 5 sync: origin/{branch} not found; using the local ref.")
        return local_sha or None
    if local_sha == origin_sha:
        return origin_sha
    return _local_tip_ahead_only_by_ledger_commits(context, local_sha, origin_sha)


def prepare_calibrated_branch(context: FlowContext, start_sha: str | None) -> bool:
    branch = context.execution_branch
    if not branch or not start_sha or context.dry_run:
        return False
    repo_dir = context.target_worktree
    calibrated = calibration_branch(branch)
    local_sha = _rev(repo_dir, f"refs/heads/{calibrated}")
    remote_sha = _rev(repo_dir, f"refs/remotes/{DEFAULT_REMOTE}/{calibrated}")
    if not local_sha and not remote_sha:
        # why: run_calibrate checks out an existing local branch, so creating it here fixes its start point
        res = run_git(["branch", "--no-track", calibrated, start_sha], cwd=repo_dir, check=False)
        if res.returncode != 0:
            context.log(f"Warning: could not create '{calibrated}' at {start_sha[:12]}.")
        return res.returncode == 0
    stale = stale_calibrated_refs(repo_dir, start_sha, local_sha, remote_sha)
    if not any(stale):
        return False
    if not all(holds_only_calibration_commits(repo_dir, start_sha, sha) for sha in stale if sha):
        raise CalibrationSyncError(
            f"existing '{calibrated}' does not contain the execution head {start_sha[:12]}, so it cannot "
            f"fast-forward onto '{branch}'. Delete it (`git branch -D {calibrated}`) and resume to rebuild."
        )
    # why: a current origin /calibrated may hold calibration commits past the head; keep them so the push fast-forwards
    rebuild_calibrated_branch(context, remote_sha if remote_sha and not stale[1] else start_sha, *stale)
    return True


def discard_empty_calibrated_branch(context: FlowContext, created: bool) -> None:
    branch = context.execution_branch
    if not branch or not created:
        return
    repo_dir = context.target_worktree
    calibrated = calibration_branch(branch)
    tip = _rev(repo_dir, f"refs/heads/{calibrated}")
    head = run_git(["symbolic-ref", "--short", "-q", "HEAD"], cwd=repo_dir, check=False)
    if tip and tip == _rev(repo_dir, f"refs/heads/{branch}") and head.stdout.strip() != calibrated:
        run_git(["branch", "-D", calibrated], cwd=repo_dir, check=False)


def _flow_intent_prefix(context: FlowContext) -> str:
    if context.intent_branch:
        return from_branch_ref(context.intent_branch)
    for branch in (context.plan_branch, context.execution_branch):
        if plan_branch := plan_branch_of(branch) if branch else "":
            return plan_branch if is_child_plan_branch(plan_branch) else split_plan_branch(plan_branch)[0]
    return ""


def _is_flow_lineage_branch(context: FlowContext, branch: str) -> bool:
    prefix = _flow_intent_prefix(context)
    if not prefix:
        return False
    normalized = bare_branch(branch)
    return normalized == prefix or normalized.startswith((f"{prefix}/", f"{prefix}--"))


def _normalize_starting_branch(context: FlowContext) -> None:
    if context.dry_run or context.starting_detached or not context.starting_branch or not context.execution_branch:
        return
    if _is_flow_lineage_branch(context, context.starting_branch):
        context.starting_branch = context.execution_branch


def record_starting_branch(context: FlowContext, run=None) -> None:
    # why: run is the caller's git runner, so a stage whose tests replace it never spawns a real git process here
    if context.dry_run:
        return
    if context.starting_branch:
        _normalize_starting_branch(context)
        return
    repo_dir = context.target_worktree
    git = run or run_git
    head = git(["symbolic-ref", "--short", "-q", "HEAD"], cwd=repo_dir, check=False)
    if head.returncode == 0 and head.stdout.strip():
        current = head.stdout.strip()
        in_flow = bool(context.execution_branch and _is_flow_lineage_branch(context, current))
        context.starting_branch = context.execution_branch if in_flow else current
        return
    sha = _rev(repo_dir, "HEAD", git)
    if sha and context.execution_branch and sha == _rev(repo_dir, f"refs/heads/{context.execution_branch}", git):
        # why: the worktree is detached at the branch tip, so exit must never re-detach it
        context.starting_branch = context.execution_branch
    elif sha:
        context.starting_branch = sha
        context.starting_detached = True


def _dirty_worktree_paths(porcelain_output: str) -> list[str]:
    paths: list[str] = []
    for line in porcelain_output.splitlines():
        if not line.strip():
            continue
        path = line[3:].strip() if len(line) > 3 else line.strip()
        if path:
            paths.append(path)
    return paths


def _dirty_paths(repo_dir: str) -> list[str] | None:
    # why: a collapsed untracked directory or a rename pair is spelt per branch, so each file is listed on its own
    status = run_git(["status", "--porcelain", "--untracked-files=all", "--no-renames"], cwd=repo_dir, check=False)
    if status.returncode != 0 or not isinstance(status.stdout, str):
        return None
    return _dirty_worktree_paths(status.stdout)


def _uncommitted_paths_before_restore(repo_dir: str, ledger_rows_committed: bool) -> list[str]:
    dirty_paths = _dirty_paths(repo_dir) or []
    # why: after the run-exit commit attempt any engine row still dirty was not committed, so it is named too
    if ledger_rows_committed:
        return dirty_paths
    ledger_paths = select_ledger_commit_paths(dirty_paths)
    return [path for path in dirty_paths if path not in ledger_paths]


def _log_uncommitted_paths_after_restore(context: FlowContext, before: list[str], after: list[str] | None) -> None:
    # why: an unreadable status says nothing about the paths, and a checkout that succeeded carried them
    carried_over = before if after is None else [path for path in before if path in after]
    no_longer_uncommitted = [path for path in before if path not in carried_over]
    if carried_over:
        context.log(
            f"Warning: uncommitted changes remain in the worktree after Stage 5 ({', '.join(carried_over)}); "
            "they are carried over."
        )
    if no_longer_uncommitted:
        context.log(
            f"Warning: uncommitted changes to {', '.join(no_longer_uncommitted)} were in the worktree before "
            "the Stage 5 restore and are no longer uncommitted after it."
        )


def restore_starting_branch(context: FlowContext, *, commit_ledger_rows: bool = True) -> None:
    target = context.starting_branch
    if context.dry_run or not target:
        return
    repo_dir = context.target_worktree
    if commit_ledger_rows:
        _commit_pending_ledger_rows(context, context.review_iterations_done, "run exit", push=False)
    uncommitted_before = _uncommitted_paths_before_restore(repo_dir, commit_ledger_rows)
    if target == context.execution_branch:
        _log_uncommitted_paths_after_restore(context, uncommitted_before, uncommitted_before)
        context.log(f"Stage 5: the flow started on '{target}'; nothing to restore.")
        return
    args = ["checkout", "--detach", target] if context.starting_detached else ["checkout", target]
    res = run_git(args, cwd=repo_dir, check=False)
    if res.returncode != 0:
        detail = res.stderr.strip() if isinstance(res.stderr, str) else ""
        failure = StartingBranchRestoreError(target, detail, _dirty_paths(repo_dir) or [])
        # why: both callers invoke this from a finally block, so raising while another exception unwinds would mask it
        if sys.exception() is not None:
            context.log(f"ERROR: could not restore the starting branch ({failure})")
            return
        raise failure
    _log_uncommitted_paths_after_restore(context, uncommitted_before, _dirty_paths(repo_dir))
    context.log(f"Stage 5: restored the worktree to '{target[:12] if context.starting_detached else target}'.")


def _calibration_report_rel(execution_branch: str) -> str:
    plan_id = split_plan_branch(execution_branch)[1] or "P-unknown"
    return calibration_report_for_branch(execution_branch) or legacy_calibration_report_rel(plan_id)


def _read_pr_state(context: FlowContext) -> tuple[str, int | None]:
    branch = context.execution_branch
    if context.dry_run or context.skip_push or not branch:
        return "", None
    try:
        verdict = check_pr_mergeability(
            context.target_worktree, branch, context.target_branch, proxy_env=review_proxy_env(context)
        )
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        context.log(
            f"Warning: could not read the PR state of '{branch}' before publishing ({exc}); publishing as open."
        )
        return "", None
    return str(verdict.get("pr_state") or "").upper(), verdict.get("pr_number")


def _publish_merged_calibration(context: FlowContext, calibrated: str, pr_number: int | None) -> bool:
    pushed = _retry_transient_push(
        run_git, ["push", "-u", DEFAULT_REMOTE, calibrated], context.target_worktree, context.log
    )
    context.log(
        f"Stage 5: PR #{pr_number} was merged before calibration was published; the report is on '{calibrated}' "
        "only and needs a calibration-only follow-up PR to reach main."
    )
    follow_up = {
        "pr_number": pr_number,
        "calibrated_branch": calibrated,
        "report_path": _calibration_report_rel(str(context.execution_branch)),
    }
    setattr(context, _MERGED_FOLLOW_UP_ATTR, follow_up)
    return pushed.returncode == 0


def publish_calibration(context: FlowContext) -> bool:
    repo_dir = context.target_worktree
    calibrated = context.calibrated_branch
    branch = context.execution_branch
    if not calibrated:
        return False
    pr_state, pr_number = _read_pr_state(context)
    if pr_state == "MERGED":
        return _publish_merged_calibration(context, calibrated, pr_number)
    if not context.skip_push:
        _retry_transient_push(run_git, ["push", "-u", DEFAULT_REMOTE, calibrated], repo_dir, context.log)
    if not branch:
        return False
    merged = run_git(["checkout", branch], cwd=repo_dir, check=False)
    if merged.returncode == 0:
        merged = run_git(["merge", "--ff-only", f"refs/heads/{calibrated}"], cwd=repo_dir, check=False)
    if merged.returncode != 0:
        detail = merged.stderr.strip() if isinstance(merged.stderr, str) else ""
        context.log(f"Warning: '{branch}' not updated to '{calibrated}' (checkout/ff-only failed): {detail}")
        return False
    if context.skip_push:
        return False
    pushed = _retry_transient_push(run_git, ["push", DEFAULT_REMOTE, branch], repo_dir, context.log)
    return pushed.returncode == 0
