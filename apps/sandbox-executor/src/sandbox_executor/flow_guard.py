from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING

from sandbox_executor.git_flow import default_branch_worktree_problem

if TYPE_CHECKING:
    from sandbox_executor.flow import FlowContext

SKIP_PUSH_DISPATCH_ERROR: str = (
    "holon flow dispatches containerised role agents that fetch from origin, reviews the origin execution branch and "
    "pushes the calibrated branch to origin; --skip-push is only valid with --dry-run."
)

_CALIBRATE_STAGE = "calibrate"
_EXECUTE_STAGE = "execute"
_REVIEW_STAGE = "review"
_SUCCESS_STATUS = "success"
_APPROVED_STATUS = "approved"
_NOT_RECORDED = "not recorded"
_SYMBOLIC_HEAD = "HEAD"
_STAGE4_RERUN_MARKERS = ("withdrawn", "pipeline_defect")
_CALIBRATE_REFUSAL_ADVICE = (
    "Nothing was calibrated or pushed; resume with --from-stage execute or --from-stage review so Stage 4 records an "
    "approved commit first."
)


def _recorded_status(context: FlowContext, stage_name: str) -> str:
    result = context.stage_results.get(stage_name)
    return str(result.status.value) if result is not None else _NOT_RECORDED


def _unmet_review_prerequisite(context: FlowContext) -> str | None:
    review = context.stage_results.get(_REVIEW_STAGE)
    consensus = (review.payload.get("consensus") if review is not None else None) or {}
    records = [consensus.get(marker) for marker in _STAGE4_RERUN_MARKERS]
    # why: Stage 5 reruns Stage 4 before calibrating only for a non-empty withdrawal or CI defect record.
    if any(isinstance(record, dict) and record for record in records):
        return None
    status = _recorded_status(context, _REVIEW_STAGE)
    if status != _APPROVED_STATUS or not consensus.get("approved"):
        return f"the review stage did not reach consensus approval (recorded status: {status})"
    approved_commit = str(consensus.get("target_commit") or "").strip()
    if not approved_commit or approved_commit == _SYMBOLIC_HEAD:
        return f"the review consensus records no approved commit (recorded status: {status})"
    return None


def calibrate_prerequisite_error(context: FlowContext, start_stage: str | None) -> str | None:
    if start_stage != _CALIBRATE_STAGE or context.dry_run:
        return None
    unmet: list[str] = []
    execute_status = _recorded_status(context, _EXECUTE_STAGE)
    if execute_status != _SUCCESS_STATUS:
        unmet.append(f"the execute stage did not succeed (recorded status: {execute_status})")
    unmet_review = _unmet_review_prerequisite(context)
    if unmet_review is not None:
        unmet.append(unmet_review)
    if not unmet:
        return None
    return f"Cannot start at stage '{_CALIBRATE_STAGE}': {'; '.join(unmet)}. {_CALIBRATE_REFUSAL_ADVICE}"


def _worktree_error(context: FlowContext, worktree_validator: Callable[[str], str | None] | None) -> str | None:
    if worktree_validator is None:
        return None
    base_branch = context.intent_data.get("target_branch") if isinstance(context.intent_data, dict) else None
    return worktree_validator(context.target_worktree) or default_branch_worktree_problem(
        context.target_worktree, base_branch
    )


def pre_run_guard_error(
    context: FlowContext,
    worktree_validator: Callable[[str], str | None] | None = None,
    start_stage: str | None = None,
) -> str | None:
    if context.skip_push and not context.dry_run:
        return SKIP_PUSH_DISPATCH_ERROR
    return _worktree_error(context, worktree_validator) or calibrate_prerequisite_error(context, start_stage)
