from __future__ import annotations

import os
from collections.abc import Callable
from datetime import UTC, datetime

from sandbox_executor.entrypoint.execution_workspace import workspace_mounted
from sandbox_executor.flow.conflict_resolver_role import _ConflictCodeResolver
from sandbox_executor.flow.context import FlowContext, FlowStage, StageResult
from sandbox_executor.flow.dispatch import _stage_failure
from sandbox_executor.flow.git_refs import _track_local_branch
from sandbox_executor.flow.host_remote import HostRemoteError
from sandbox_executor.flow.parent_branch_refresh import take_in_remote_plan_branch
from sandbox_executor.flow.plan_branch_publication import (
    _leave_out_unpublished_code,
    _publish_unpublished_plan_merge,
    _unpublished_plan_target_merge_head,
)
from sandbox_executor.flow.target_probe import TargetProbe, TargetProbeError, probe_target
from sandbox_executor.flow.target_sync import _preflight_sync, sync_with_target
from sandbox_executor.flow.target_sync_branch import (
    _best_branch_ref,
    _checkout_active_branch,
    _restore_checked_out_branch,
    _rev_sha,
    _syncable_target_sha,
)
from sandbox_executor.flow.target_sync_own_ledger import _commit_own_pending_ledger_rows
from sandbox_executor.flow.target_sync_result import SyncBoundary, SyncRequest, SyncResult

_PROBE_ATTR = "_last_target_probe"
_NOTICE_ATTR = "_pending_target_merge_notice"
_LEDGER_REL = "holon-knowledge/ledger/executions.jsonl"
_PRE_SYNC_BOUNDARIES = frozenset(
    {SyncBoundary.FLOW_START, SyncBoundary.STAGE_START, SyncBoundary.STAGE_END, SyncBoundary.CALIBRATE}
)


class TurnBoundarySyncError(RuntimeError):
    def __init__(self, failure: StageResult) -> None:
        self.failure = failure
        super().__init__(failure.error or "turn-boundary target sync blocked")


def format_target_merge_notice(target_sha: str, changed_paths: tuple[str, ...] | list[str]) -> str:
    paths = [str(p) for p in changed_paths if p]
    bullets = "\n".join(f"- `{p}`" for p in paths) if paths else "- (no file changes)"
    header = f"## Target branch merged\n\nThe target branch was merged into this flow branch at commit `{target_sha}`."
    return f"{header}\nChanged paths:\n{bullets}"


def consume_target_merge_notice(context: FlowContext | None = None) -> str:
    notice = str(getattr(context, _NOTICE_ATTR, "") or "").strip() if context is not None else ""
    if context is not None:
        setattr(context, _NOTICE_ATTR, "")
    return notice


def _hand_down_target_merge_notice(parent: FlowContext, child: FlowContext) -> None:
    if notice := consume_target_merge_notice(parent):
        setattr(child, _NOTICE_ATTR, notice)


def _is_execute_pre_dispatch(stage: FlowStage, boundary: SyncBoundary | None) -> bool:
    return stage is FlowStage.EXECUTE and boundary in (SyncBoundary.FLOW_START, SyncBoundary.STAGE_START)


def _branch_candidates(
    context: FlowContext, stage: FlowStage, boundary: SyncBoundary | None = None
) -> tuple[str | None, ...]:
    if _is_execute_pre_dispatch(stage, boundary):
        # why: pre-dispatch Stage 3 sync must refresh plan_branch rather than a prior failed execution_branch
        return (context.plan_branch, context.execution_branch, context.intent_branch)
    candidates: dict[FlowStage, tuple[str | None, ...]] = {
        FlowStage.INTENT: (context.intent_branch,),
        FlowStage.PLAN: (context.plan_branch, context.intent_branch),
        FlowStage.EXECUTE: (context.execution_branch, context.plan_branch, context.intent_branch),
        FlowStage.REVIEW: (context.execution_branch, context.plan_branch),
        FlowStage.CALIBRATE: (context.execution_branch,),
    }
    return candidates.get(stage, ())


def _active_branch_ref(
    worktree: str, context: FlowContext, stage: FlowStage, boundary: SyncBoundary
) -> tuple[str, str | None]:
    for branch in _branch_candidates(context, stage, boundary):
        if branch and (branch_ref := _best_branch_ref(worktree, branch)) is not None:
            return branch, branch_ref
    return "", None


def _execution_id_of(branch: str, stage: FlowStage, boundary: SyncBoundary) -> str:
    segments = [part for part in branch.split("/") if part and part != "_"]
    for prefix in ("E-", "P-", "I-"):
        if found := next((part for part in reversed(segments) if part.startswith(prefix)), ""):
            return found
    return segments[-1] if segments else f"SYNC-{stage.value}-{boundary.value}"


def _blocked_stage_failure(
    context: FlowContext, stage: FlowStage, boundary: SyncBoundary, branch: str, result: SyncResult
) -> StageResult:
    paths = ", ".join(result.conflicted_paths or result.code_paths)
    where = f" in {paths}" if paths else ""
    base = result.error or "target sync blocked"
    detail = f"{base} ({result.test_result})" if result.test_result else base
    msg = (
        f"{stage.value.capitalize()} stage failed at {boundary.value}: target sync of '{branch}' with "
        f"'origin/{context.target_branch}' was blocked{where}: {detail}"
    )
    ts = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    return _stage_failure(
        context,
        stage,
        ts,
        msg,
        sync_boundary=boundary.value,
        conflicted_paths=list(result.conflicted_paths or result.code_paths),
        sync_error=result.error,
    )


def _after_boundary_merge(context: FlowContext, stage: FlowStage, branch: str, result: SyncResult) -> None:
    _track_local_branch(context, branch)
    setattr(context, _NOTICE_ATTR, format_target_merge_notice(result.target_sha, result.changed_paths))
    if stage is FlowStage.REVIEW:
        from sandbox_executor.flow.review.sync_scope import compute_rereview_scope, record_rereview_scope

        record_rereview_scope(context, compute_rereview_scope(result))


def _committed_engine_ledger_rows(context: FlowContext, req: SyncRequest) -> bool:
    if req.boundary not in _PRE_SYNC_BOUNDARIES or req.branch != context.execution_branch:
        return False
    # why: container entrypoints import this module and must not load the host review package the ledger commit needs
    from sandbox_executor.entrypoint.ledger_commit_retry import retry_with_backoff
    from sandbox_executor.flow.review.ledger_commit import (
        _SUPPRESS_COMMIT_ATTR,
        _checked_out_branch,
        _commit_pending_ledger_rows,
        _ledger_branch,
        _pending_ledger_paths,
    )

    commits: list[bool] = []

    def commit_once() -> bool:
        commit = _commit_pending_ledger_rows(context, context.review_iterations_done, "before target sync", push=False)
        commits.append(commit is not None)
        return commit is not None or not _pending_ledger_paths(req.worktree)

    # why: a suppressed commit, a missing ledger branch or HEAD off the branch fails the same way on every attempt
    committable = (
        not getattr(context, _SUPPRESS_COMMIT_ATTR, False)
        and _ledger_branch(context) == req.branch
        and _checked_out_branch(req.worktree) == req.branch
    )
    if committable:
        retry_with_backoff(commit_once)
    else:
        commit_once()
    return any(commits)


def _reprobed_after_local_commits(
    context: FlowContext, req: SyncRequest, probe: TargetProbe
) -> TargetProbe | SyncResult:
    # why: the sync records the probed head as the head before the merge and derives the changed paths from it
    if _rev_sha(req.worktree, "HEAD") == probe.head_sha:
        return probe
    try:
        probe = probe_target(req.worktree, req.target_branch, probe, fetch=False)
    except TargetProbeError as exc:
        return SyncResult("blocked", "", "", "", error=str(exc))
    setattr(context, _PROBE_ATTR, probe)
    return probe


def _early_plan_sync_blocked_or_skip(
    context: FlowContext, stage: FlowStage, boundary: SyncBoundary, branch: str, probe: TargetProbe
) -> tuple[bool, StageResult | None]:
    if branch != context.plan_branch:
        return True, None
    try:
        head = _unpublished_plan_target_merge_head(context, branch)
    except HostRemoteError as exc:
        blocked = SyncResult("blocked", "", "", probe.target_sha, probe=probe, error=str(exc))
        return True, _blocked_stage_failure(context, stage, boundary, branch, blocked)
    return head is None, None


def _early_result_after_salvage(context: FlowContext, req: SyncRequest, reprobed: TargetProbe) -> SyncResult | None:
    unchanged = not reprobed.moved
    deferred = req.boundary is SyncBoundary.TURN and not reprobed.conflicted_paths
    if not unchanged and not deferred:
        return None
    if (
        req.branch == context.plan_branch
        and (error := _publish_unpublished_plan_merge(context, req.branch)) is not None
    ):
        return SyncResult(
            "blocked", reprobed.head_sha, reprobed.head_sha, reprobed.target_sha, probe=reprobed, error=error
        )
    # why: a leftover merge record or prior refused push can leave the branch with the target already merged
    status = "unchanged" if unchanged else "deferred"
    return SyncResult(status, reprobed.head_sha, reprobed.head_sha, reprobed.target_sha, probe=reprobed)


def _sync_after_salvage(context: FlowContext, stage: FlowStage, req: SyncRequest, probe: TargetProbe) -> SyncResult:
    if req.branch == context.plan_branch and (error := _leave_out_unpublished_code(context, req.branch)) is not None:
        return SyncResult("blocked", "", "", "", error=error)
    _committed_engine_ledger_rows(context, req)
    if stage is FlowStage.REVIEW and req.boundary is SyncBoundary.FLOW_START:
        # why: container entrypoints import this module and must not load the host stage package the salvage needs
        from sandbox_executor.flow.review_resume_salvage import _salvage_resolver_leftovers

        _salvage_resolver_leftovers(context, req.worktree, req.branch)
    reprobed = _reprobed_after_local_commits(context, req, probe)
    if isinstance(reprobed, SyncResult):
        return reprobed
    if (early := _early_result_after_salvage(context, req, reprobed)) is not None:
        return early
    return sync_with_target(req, probe=reprobed)


def _salvaged_execution_leftovers(context: FlowContext, stage: FlowStage, boundary: SyncBoundary) -> str | None:
    if not _is_execute_pre_dispatch(stage, boundary):
        return None
    # why: container entrypoints import this module and must not load the host stage package the salvage needs
    from sandbox_executor.flow.execute_resume_salvage import _salvage_execution_leftovers

    return _salvage_execution_leftovers(context)


def _checkout_after_salvage(
    context: FlowContext, stage: FlowStage, boundary: SyncBoundary, branch: str, branch_ref: str | None
) -> tuple[str, bool, str | None]:
    if (salvage_error := _salvaged_execution_leftovers(context, stage, boundary)) is not None:
        return "", False, salvage_error
    if (
        _is_execute_pre_dispatch(stage, boundary)
        and (ledger_error := _commit_own_pending_ledger_rows(context)) is not None
    ):
        return "", False, ledger_error
    return _checkout_active_branch(context, branch, branch_ref)


def _refreshes_plan_branch(context: FlowContext, stage: FlowStage, boundary: SyncBoundary, branch: str) -> bool:
    if branch != context.plan_branch:
        return False
    # why: the EXECUTE turn boundary on the plan branch is the sync between sub-intents, after a child merged on origin
    return boundary in (SyncBoundary.FLOW_START, SyncBoundary.STAGE_START) or (
        boundary is SyncBoundary.TURN and stage is FlowStage.EXECUTE
    )


def _refreshed_active_branch_ref(
    context: FlowContext, stage: FlowStage, boundary: SyncBoundary
) -> tuple[str, str | None, StageResult | None]:
    branch, branch_ref = _active_branch_ref(context.target_worktree, context, stage, boundary)
    if branch_ref is None or not _refreshes_plan_branch(context, stage, boundary, branch):
        return branch, branch_ref, None
    if (refresh_error := take_in_remote_plan_branch(context, branch)) is not None:
        blocked = SyncResult("blocked", "", "", "", error=refresh_error)
        return branch, branch_ref, _blocked_stage_failure(context, stage, boundary, branch, blocked)
    return branch, _best_branch_ref(context.target_worktree, branch) or branch_ref, None


def at_stage_boundary(context: FlowContext, stage: FlowStage, boundary: SyncBoundary) -> StageResult | None:
    worktree, target_branch = context.target_worktree, context.target_branch
    if context.dry_run or not _syncable_target_sha(worktree, target_branch):
        return None
    branch, branch_ref, refresh_failure = _refreshed_active_branch_ref(context, stage, boundary)
    if refresh_failure is not None or not branch or branch_ref is None:
        return refresh_failure
    last = getattr(context, _PROBE_ATTR, None)
    try:
        probe, early = _preflight_sync(worktree, target_branch, boundary, last, head_ref=branch_ref)
    except TargetProbeError as exc:
        blocked = SyncResult("blocked", "", "", "", error=str(exc))
        return _blocked_stage_failure(context, stage, boundary, branch, blocked)
    setattr(context, _PROBE_ATTR, probe)
    if early is not None:
        skip, early_failure = _early_plan_sync_blocked_or_skip(context, stage, boundary, branch, probe)
        if skip:
            return early_failure
    prev, detached, checkout_err = _checkout_after_salvage(context, stage, boundary, branch, branch_ref)
    if checkout_err is not None:
        blocked = SyncResult("blocked", "", "", "", error=checkout_err)
        return _blocked_stage_failure(context, stage, boundary, branch, blocked)
    ledger, exec_id = os.path.join(worktree, _LEDGER_REL), _execution_id_of(branch, stage, boundary)
    resolver = _ConflictCodeResolver(context, context.targeted_tests_for(stage))
    req = SyncRequest(worktree, branch, target_branch, stage.value, boundary, ledger, exec_id, probe, resolver)
    try:
        result = _sync_after_salvage(context, stage, req, probe)
    finally:
        _restore_checked_out_branch(worktree, prev, detached, branch)
    if result.status == "merged":
        _after_boundary_merge(context, stage, branch, result)
    return _blocked_stage_failure(context, stage, boundary, branch, result) if result.status == "blocked" else None


def at_turn_boundary(context: FlowContext, stage: FlowStage, turn_index: int = 0) -> StageResult | None:
    del turn_index
    return at_stage_boundary(context, stage, SyncBoundary.TURN)


def make_turn_boundary_hook(
    worktree: str, branch: str, target_branch: str, stage: FlowStage, *, context: FlowContext | None = None
) -> Callable[[int], str | None]:
    ctx = context or FlowContext(
        target_worktree=worktree,
        intent_data={"target_branch": target_branch},
        plan_branch=branch if stage == FlowStage.PLAN else None,
        execution_branch=branch if stage == FlowStage.EXECUTE else None,
        token_reduce=False,
    )

    def _on_turn(turn_index: int) -> str | None:
        # why: inside a mounted container the host owns the target sync, so the in-container hook does nothing
        if workspace_mounted():
            return None
        if failure := at_turn_boundary(ctx, stage, turn_index):
            raise TurnBoundarySyncError(failure)
        return consume_target_merge_notice(ctx) or None

    return _on_turn
