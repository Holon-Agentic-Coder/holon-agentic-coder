from __future__ import annotations

import functools
import os
import time
from typing import TYPE_CHECKING, Any

from sandbox_executor.decomposition_rule import DECISION_DECOMPOSED
from sandbox_executor.flow.checkpoint import save_checkpoint
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.execution_publish import publish_with_first_row
from sandbox_executor.flow.git_refs import (
    EXECUTOR_GIT_ENV,
    LOCAL_HEAD_REF_PREFIX,
    ORIGIN_REF_PREFIX,
    SHORT_SHA_LOG_LENGTH,
    _execution_parent_plan_branch,
    _is_ancestor_commit,
    _resolve_branch_ref,
)
from sandbox_executor.flow.ledger_worktree import _ledger_worktree
from sandbox_executor.flow.partial_head import failed_partial_head
from sandbox_executor.flow.stages.excluded_retry_support import _context_excluded_refusals
from sandbox_executor.flow.test_evidence import recorded_test_pass_rate
from sandbox_executor.git import changed_paths, run_git
from sandbox_executor.ledger import build_execution_id, read_merged_rows_at_ref
from sandbox_executor.ledger.index_merge import (
    ConflictResolutionError,
    holds_conflict_markers,
    is_ledger_path,
    resolve_ledger_only_conflicts,
    unmerged_paths,
)
from sandbox_executor.ledger.order import utc_now_z
from sandbox_executor.merge_commit_guard import (
    MergeGuardError,
    end_failed_merge,
    record_merge,
    start_merge,
    verify_merge_commit,
)
from sandbox_executor.module_budget_guard import budget_config_changes
from sandbox_executor.redaction import redact_agent_secrets
from sandbox_executor.ref_names import execution_id_of, to_branch_ref

if TYPE_CHECKING:
    from sandbox_executor.flow.stages.execute_outcome import ExecuteState

_CARRY_OVER_FAILURE_REASON = "replan_carry_over"


def _rev_parse_commit(repo_dir: str, ref: str | None) -> str | None:
    if not ref:
        return None
    res = run_git(["rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"], cwd=repo_dir, check=False)
    sha = res.stdout.strip() if res.returncode == 0 and isinstance(res.stdout, str) else ""
    return sha or None


def _branch_has_passing_tests(repo_dir: str, exec_branch: str, ref: str | None = None) -> bool:
    resolved_ref = ref or _resolve_branch_ref(repo_dir, exec_branch)
    if not resolved_ref:
        return False
    exec_id = execution_id_of(exec_branch)
    rows = read_merged_rows_at_ref(repo_dir, resolved_ref, "executions.jsonl")
    measured = [
        rate
        for row in rows
        if row.get("entry_type") == "summary"
        and (not exec_id or row.get("execution_id") == exec_id)
        and (rate := recorded_test_pass_rate(row.get("test_pass_rate"))) is not None
    ]
    return bool(measured) and measured[-1] == 1.0


def _clear_carry_over_note(context: FlowContext) -> None:
    context.replan_carry_over_execution = None
    try:
        save_checkpoint(context, context.checkpoint_path)
    except OSError as exc:
        context.log(f"Warning: could not save checkpoint after clearing carry-over note: {exc}")


def _old_branch_eligible_tip(context: FlowContext, repo_dir: str, old_branch: str) -> str | None:
    old_ref = _resolve_branch_ref(repo_dir, old_branch)
    old_tip = _rev_parse_commit(repo_dir, old_ref)
    if not old_tip or not _branch_has_passing_tests(repo_dir, old_branch, old_ref):
        return None
    old_plan = _execution_parent_plan_branch(old_branch)
    old_plan_ref = _resolve_branch_ref(repo_dir, old_plan) if old_plan else None
    if old_plan_ref:
        try:
            changed = changed_paths(repo_dir, old_plan_ref, old_tip)
        except (RuntimeError, TimeoutError):
            return None
        if _context_excluded_refusals(context, changed) or budget_config_changes(changed):
            return None
    return old_tip


def _existing_carried_branch(repo_dir: str, candidates: set[str], old_tip: str) -> str | None:
    for branch in sorted(candidates, reverse=True):
        partial_sha = failed_partial_head(repo_dir, f"{ORIGIN_REF_PREFIX}{branch}", execution_id_of(branch))
        if partial_sha and _is_ancestor_commit(repo_dir, old_tip, partial_sha):
            return branch
    return None


def _next_carry_over_branch(
    repo_dir: str,
    plan_prefix: str,
    existing: set[str],
    context: FlowContext,
) -> tuple[str, str]:
    timestamp = int(time.time())
    while True:
        exec_id = build_execution_id(timestamp, plan_prefix, context.agent, context.model)
        branch = to_branch_ref(f"{plan_prefix}/{exec_id}")
        in_repo = _rev_parse_commit(repo_dir, f"{LOCAL_HEAD_REF_PREFIX}{branch}") or _rev_parse_commit(
            repo_dir, f"{ORIGIN_REF_PREFIX}{branch}"
        )
        if branch not in existing and not in_repo:
            return exec_id, branch
        timestamp += 1


def _settle_merge_conflicts(worktree: str, start_returncode: int, start_text: str) -> str | None:
    unmerged = unmerged_paths(worktree)
    if unmerged:
        try:
            resolve_ledger_only_conflicts(worktree)
        except ConflictResolutionError:
            outside = sorted(path for path in unmerged if not is_ledger_path(path)) or unmerged
            return f"conflict with the new plan outside ledger files ({', '.join(outside)})"
    elif start_returncode != 0:
        return f"merge failed: {redact_agent_secrets(start_text)}"
    leftover = unmerged_paths(worktree)
    if leftover:
        return f"unresolved conflict paths ({', '.join(sorted(leftover))})"
    marked = sorted(path for path in unmerged if holds_conflict_markers(worktree, path))
    if marked:
        return f"conflict markers remain ({', '.join(marked)})"
    return None


def _abort_worktree_merge(git: functools.partial[Any], record: Any, plan_ref: str) -> None:
    end_failed_merge(git, record)
    git(["checkout", "--detach", plan_ref])


def _merge_in_worktree(
    worktree: str,
    plan_ref: str,
    new_branch: str,
    old_branch: str,
    old_tip: str,
) -> tuple[str | None, str | None]:
    git = functools.partial(run_git, cwd=worktree, check=False)
    # why: keeping old_tip as first parent preserves carried commits on --first-parent diffs against plan_ref.
    checkout = git(["checkout", "-b", new_branch, old_tip])
    if checkout.returncode != 0:
        return None, f"could not create carry-over branch: {redact_agent_secrets((checkout.stderr or '').strip())}"
    if _is_ancestor_commit(worktree, plan_ref, old_tip):
        git(["checkout", "--detach", plan_ref])
        return old_tip, None
    try:
        record = record_merge(git, plan_ref)
    except MergeGuardError as exc:
        git(["checkout", "--detach", plan_ref])
        return None, str(exc)
    start = start_merge(git, record, ["merge", "--no-ff", "--no-commit", plan_ref])
    conflict_error = _settle_merge_conflicts(worktree, start.exit_code, start.git_text)
    if conflict_error is not None:
        _abort_worktree_merge(git, record, plan_ref)
        return None, conflict_error
    commit_env = {**os.environ, **EXECUTOR_GIT_ENV}
    message = f"execute: carry over passing commits from {old_branch}"
    committed = run_git(["commit", "--no-edit", "-m", message], cwd=worktree, env=commit_env, check=False)
    if committed.returncode != 0:
        _abort_worktree_merge(git, record, plan_ref)
        return None, f"could not commit carry-over merge: {redact_agent_secrets((committed.stderr or '').strip())}"
    ending = verify_merge_commit(git, record)
    sha = run_git(["rev-parse", "HEAD"], cwd=worktree).stdout.strip() if ending.landed else None
    git(["checkout", "--detach", plan_ref])
    return (sha, None) if ending.landed else (None, ending.message)


def _carry_over_row(
    context: FlowContext,
    exec_id: str,
    old_branch: str,
    carried_sha: str,
) -> dict[str, Any]:
    return {
        "entry_type": "summary",
        "execution_id": exec_id,
        "plan_branch": str(context.plan_branch),
        "agent": context.agent,
        "model": context.model,
        "status": "failure",
        "failure_reason": _CARRY_OVER_FAILURE_REASON,
        "summary": f"Carried over passing commits from refused execution '{old_branch}'.",
        "created_at": utc_now_z(),
        "ledger_revision": 1,
        "partial_head": carried_sha,
    }


def _create_and_publish_carry_over(
    context: FlowContext,
    state: ExecuteState,
    old_branch: str,
    old_tip: str,
    plan_ref: str,
) -> None:
    repo_dir = state.repo_dir
    exec_id, new_branch = _next_carry_over_branch(repo_dir, state.plan_prefix, state.existing_executions, context)
    try:
        with _ledger_worktree(repo_dir, plan_ref, run_git) as worktree:
            carried_sha, merge_error = _merge_in_worktree(worktree, plan_ref, new_branch, old_branch, old_tip)
    except (RuntimeError, TimeoutError, OSError) as exc:
        carried_sha, merge_error = None, redact_agent_secrets(str(exc))
    if merge_error is not None or not carried_sha:
        run_git(["branch", "-D", new_branch], cwd=repo_dir, check=False)
        context.log(f"Stage 3: did not carry over commits from kept execution branch '{old_branch}': {merge_error}.")
        _clear_carry_over_note(context)
        return
    publish_error = publish_with_first_row(
        context,
        new_branch,
        lambda: _carry_over_row(context, exec_id, old_branch, carried_sha),
    )
    if publish_error is not None:
        run_git(["branch", "-D", new_branch], cwd=repo_dir, check=False)
        context.log(f"Stage 3: could not publish carried execution branch for '{old_branch}': {publish_error}.")
        return
    _clear_carry_over_note(context)
    state.existing_executions.add(new_branch)
    state.executor_args.append(new_branch)
    context.log(
        f"Stage 3: carried over passing commits from '{old_branch}' onto partial execution branch "
        f"'{new_branch}' ({carried_sha[:SHORT_SHA_LOG_LENGTH]})."
    )


def _carry_over_skip_reason(state: ExecuteState) -> str | None:
    if state.republished or state.continued_branch:
        return ""
    if state.precheck is not None and state.precheck.decision == DECISION_DECOMPOSED:
        return "the new plan has a sub-intent list"
    return None


def _carry_over_refused_execution(context: FlowContext, state: ExecuteState) -> None:
    old_branch = context.replan_carry_over_execution
    if not old_branch or context.dry_run:
        return
    skip_reason = _carry_over_skip_reason(state)
    if skip_reason is not None:
        if skip_reason:
            context.log(
                f"Stage 3: did not carry over commits from kept execution branch '{old_branch}': {skip_reason}."
            )
        _clear_carry_over_note(context)
        return
    repo_dir = state.repo_dir
    if not repo_dir or not os.path.exists(os.path.join(repo_dir, ".git")):
        return
    old_tip = _old_branch_eligible_tip(context, repo_dir, old_branch)
    if not old_tip:
        _clear_carry_over_note(context)
        return
    reused = _existing_carried_branch(repo_dir, state.existing_executions - {old_branch}, old_tip)
    if reused is not None:
        context.log(f"Stage 3: reusing carried partial execution branch '{reused}' for '{old_branch}'.")
        _clear_carry_over_note(context)
        if len(state.executor_args) == 3:
            state.executor_args.append(reused)
        return
    if plan_ref := _resolve_branch_ref(repo_dir, str(context.plan_branch)):
        _create_and_publish_carry_over(context, state, old_branch, old_tip, plan_ref)
