from __future__ import annotations

import dataclasses
import os
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from sandbox_executor.entrypoint.execution_workspace import workspace_mounted
from sandbox_executor.flow import target_sync_hooks as _hooks
from sandbox_executor.flow.conflict_classes import ConflictClass
from sandbox_executor.flow.conflict_resolver_role import _ConflictCodeResolver
from sandbox_executor.flow.context import FlowContext, FlowStage
from sandbox_executor.flow.git_refs import _resolve_branch_ref, _track_local_branch
from sandbox_executor.flow.github.merge import PROTECTED_BRANCHES, _bare_branch
from sandbox_executor.flow.review import ledger_commit
from sandbox_executor.flow.review.conflict_halt import _conflict_halt_reason
from sandbox_executor.flow.review.ledger_commit import _commit_pending_ledger_rows
from sandbox_executor.flow.review.main_baseline_guard import baseline_sync_refusal
from sandbox_executor.flow.review.sync_scope import compute_rereview_scope as compute_rereview_scope
from sandbox_executor.flow.review.sync_scope import format_conflict_block_reason as format_conflict_block_reason
from sandbox_executor.flow.review.sync_scope import is_mechanical_only as is_mechanical_only
from sandbox_executor.flow.review.sync_scope import record_rereview_scope as record_rereview_scope
from sandbox_executor.flow.target_probe import TargetProbe, TargetProbeError, probe_target
from sandbox_executor.flow.target_sync import sync_with_target
from sandbox_executor.flow.target_sync_result import SyncBoundary, SyncRequest, SyncResult
from sandbox_executor.out_of_touch_set_evidence import collect_requests
from sandbox_executor.review_accounting import NON_DEFECT_CHURN, count_accounting
from sandbox_executor.review_target import ReviewTarget

if TYPE_CHECKING:
    from sandbox_executor.flow.review.loop_runtime import _LoopRuntime
    from sandbox_executor.flow.review.loop_state import _ReviewLoopState

_STRICT_BOUNDARIES = frozenset({SyncBoundary.PUSH, SyncBoundary.CALIBRATE})


def is_ledger_only_sync(result: SyncResult) -> bool:
    return (
        result.status == "merged"
        and bool(result.resolutions)
        and all(c == ConflictClass.LEDGER.value for _, c, _ in result.resolutions)
    )


def _precheck_review_sync(
    context: FlowContext, branch: str, target_branch: str, boundary: SyncBoundary
) -> SyncResult | None:
    strict = boundary in _STRICT_BOUNDARIES
    if context.dry_run or workspace_mounted():
        return SyncResult("unchanged", "", "", "")
    if not branch or branch == "HEAD":
        err = "cannot sync detached HEAD or empty branch" if strict else ""
        return SyncResult("blocked" if strict else "unchanged", "", "", "", error=err)
    if _bare_branch(branch) in PROTECTED_BRANCHES:
        return SyncResult("blocked", "", "", "", error=f"refusing to push to protected branch '{branch}'")
    worktree = context.target_worktree
    if not _hooks._syncable_target_sha(worktree, target_branch):
        err = f"fetching '{target_branch}' and '{branch}' failed"
    elif _resolve_branch_ref(worktree, branch, prefer_remote=True) is None:
        err = f"branch '{branch}' could not be resolved"
    else:
        return None
    return SyncResult("blocked", "", "", "", error=err) if strict else SyncResult("unchanged", "", "", "")


def _settled_sync_result(context: FlowContext, boundary: SyncBoundary, probe: Any) -> SyncResult | None:
    if not probe.moved:
        return SyncResult("unchanged", probe.head_sha, probe.head_sha, probe.target_sha, probe=probe)
    if boundary is SyncBoundary.TURN and not probe.conflicted_paths:
        return SyncResult("deferred", probe.head_sha, probe.head_sha, probe.target_sha, probe=probe)
    return baseline_sync_refusal(context, probe)


def _record_merged_sync(context: FlowContext, branch: str, result: SyncResult, push: bool) -> None:
    event = f"target_merge:{result.head_after or result.target_sha}"
    count_accounting(context, NON_DEFECT_CHURN, "target_merge", event=event)
    if push:
        _track_local_branch(context, branch)
    elif result.head_after:
        ledger_commit._record_approved_unpushed_head(context, result.head_after)
    setattr(context, _hooks._NOTICE_ATTR, _hooks.format_target_merge_notice(result.target_sha, result.changed_paths))


def sync_review_head(
    context: FlowContext,
    branch: str,
    target_branch: str,
    boundary: SyncBoundary,
    *,
    push: bool = True,
) -> SyncResult:
    if early := _precheck_review_sync(context, branch, target_branch, boundary):
        return early
    worktree = context.target_worktree
    prev, detached, checkout_err = _hooks._checkout_active_branch(context, branch)
    if checkout_err is not None:
        return SyncResult("blocked", "", "", "", error=checkout_err)
    stage = FlowStage.CALIBRATE if boundary is SyncBoundary.CALIBRATE else FlowStage.REVIEW
    try:
        probe: TargetProbe | None = probe_target(worktree, target_branch, getattr(context, _hooks._PROBE_ATTR, None))
        result = _settled_sync_result(context, boundary, probe)
        if result is None:
            if _commit_pending_ledger_rows(context, context.review_iterations_done, "before target sync", push=push):
                probe = None
            ledger, exec_id = (
                os.path.join(worktree, _hooks._LEDGER_REL),
                _hooks._execution_id_of(branch, stage, boundary),
            )
            resolver = _ConflictCodeResolver(context, context.targeted_tests_for(stage))
            req = SyncRequest(
                worktree, branch, target_branch, stage.value, boundary, ledger, exec_id, probe, resolver, push=push
            )
            result = sync_with_target(req, probe=probe)
    except TargetProbeError as exc:
        return SyncResult("blocked", "", "", "", error=str(exc))
    finally:
        _hooks._restore_checked_out_branch(worktree, prev, detached, branch)
    if result.probe is not None:
        setattr(context, _hooks._PROBE_ATTR, result.probe)
    if result.status == "merged":
        _record_merged_sync(context, branch, result, push)
    return result


@dataclasses.dataclass(frozen=True)
class _TurnSyncTarget:
    target_branch: str
    label: str


def _apply_turn_sync(
    context: FlowContext,
    resolved_target: ReviewTarget | None,
    sync_target: _TurnSyncTarget,
    *,
    boundary: SyncBoundary = SyncBoundary.TURN,
    push: bool = True,
) -> tuple[ReviewTarget | None, str | None]:
    branch = (resolved_target.head_branch if resolved_target else None) or context.execution_branch or ""
    if context.dry_run or not branch:
        return resolved_target, None
    result = sync_review_head(
        context, branch, sync_target.target_branch, boundary, **({"push": False} if not push else {})
    )
    if result.status == "blocked":
        reason = _conflict_halt_reason(context.target_worktree, result, branch, sync_target.target_branch)
        context.log(f"[Review Loop] Target sync {sync_target.label} blocked: {reason}.")
        return resolved_target, f"target sync blocked: {reason}"
    if result.status == "merged":
        record_rereview_scope(context, compute_rereview_scope(result))
        if resolved_target is not None and result.head_after:
            resolved_target = dataclasses.replace(resolved_target, head_sha=result.head_after)
        context.log(
            f"[Review Loop] Target sync {sync_target.label} merged '{sync_target.target_branch}' into '{branch}'."
        )
    return resolved_target, None


def sync_iteration_mergeability(
    context: FlowContext,
    resolved_target: ReviewTarget | None,
    target_branch: str,
    iteration: int,
    mergeability_probe: Callable[[], dict[str, Any]],
) -> tuple[ReviewTarget | None, dict[str, Any], bool, str | None]:
    mergeability = mergeability_probe()
    before_sha = resolved_target.head_sha if resolved_target is not None else ""
    updated, sync_error = _apply_turn_sync(
        context,
        resolved_target,
        _TurnSyncTarget(target_branch, f"before iteration {iteration}"),
        boundary=SyncBoundary.STAGE_START,
    )
    if sync_error is None and updated and updated.head_sha and updated.head_sha != before_sha:
        mergeability = mergeability_probe()
    return updated, mergeability, bool(mergeability.get("is_dirty")), sync_error


def sync_after_resolver_turn(
    context: FlowContext,
    resolved_target: ReviewTarget | None,
    target_branch: str,
    iteration: int,
    *,
    push: bool | None = None,
) -> tuple[ReviewTarget | None, str | None]:
    branch = (resolved_target.head_branch if resolved_target else None) or context.execution_branch or ""
    effective_push = (not ledger_commit._can_batch_branch_push(context, branch)) if push is None else push
    return _apply_turn_sync(
        context,
        resolved_target,
        _TurnSyncTarget(target_branch, f"after resolver iteration {iteration}"),
        push=effective_push,
    )


def _sync_before_carried_pass(rt: _LoopRuntime, state: _ReviewLoopState) -> ReviewTarget | None:
    target, halt = state.resolved_target, state.infra_error or rt.effective_dry_run
    if halt or target is None or not (state.carried_rows and rt.resolver_enabled):
        return None
    sync_target = _TurnSyncTarget(rt.target_branch, "before the carried findings pass")
    with ledger_commit._review_push_batching_suspended(rt.context):
        state.resolved_target, state.infra_error = _apply_turn_sync(rt.context, target, sync_target)
    return None if state.infra_error else state.resolved_target


def _flush_before_touch_set_widening(context: FlowContext, outcome: Any) -> str | None:
    if not ledger_commit._approved_unpushed_heads(context):
        return None
    if collect_requests(getattr(outcome, "dispositions", ())) is None:
        return None
    branch = ledger_commit._ledger_branch(context)
    if branch is None or context.skip_push:
        return None
    return ledger_commit._push_ledger_only_tip_error(context, branch)


def finalize_resolver_turn(context: FlowContext, target: ReviewTarget, iteration: int, outcome: Any) -> Any:
    if outcome.error or context.dry_run:
        return outcome
    if outcome.pushed and hasattr(context, "review_scope_paths"):
        context.review_scope_paths = []
    updated = dataclasses.replace(target, head_sha=outcome.head_sha) if outcome.head_sha else target
    synced, sync_err = sync_after_resolver_turn(
        context, updated, str(context.intent_data.get("target_branch") or "main"), iteration
    )
    if sync_err:
        return dataclasses.replace(outcome, error=sync_err)
    if synced and synced.head_sha and synced.head_sha != outcome.head_sha:
        outcome = dataclasses.replace(outcome, head_sha=synced.head_sha, pushed=True)
    if flush_err := _flush_before_touch_set_widening(context, outcome):
        return dataclasses.replace(outcome, pushed=False, dispositions=(), error=f"Resolver push failed: {flush_err}")
    return outcome
