from __future__ import annotations

from collections.abc import Sequence as _Sequence

from sandbox_executor import workspace_mount as _workspace_mount
from sandbox_executor.flow.checkpoint import save_checkpoint as _save_checkpoint
from sandbox_executor.flow.context import FlowContext as _FlowContext
from sandbox_executor.flow.context import FlowStage as _FlowStage
from sandbox_executor.flow.review import delta_review as _delta_review
from sandbox_executor.flow.review.delta_review_mode import FULL as _FULL
from sandbox_executor.flow.review.delta_review_mode import ReviewMode as _ReviewMode
from sandbox_executor.flow.review.records import ReviewerResult as _ReviewerResult
from sandbox_executor.flow.review.records import ReviewerStatus as _ReviewerStatus
from sandbox_executor.flow.review.records import _bounded_error_context
from sandbox_executor.review_accounting import count_accounting as _count_accounting
from sandbox_executor.review_turn_trace import UNMEASURED_STARTS as _UNMEASURED_STARTS

_FULL_REVIEW_HEADS = "unmeasured_full_review_heads"
_FULL_REASON = "the commands of the scoped review were not measured"


def _unmeasured_reviewers(reviewers: _Sequence[_ReviewerResult]) -> list[_ReviewerResult]:
    failed = [reviewer for reviewer in reviewers if reviewer.status is _ReviewerStatus.FAILED]
    # why: another failure beside the unmeasured one would stand after a full review too, so it ends the round as before
    measured = [reviewer for reviewer in failed if not (reviewer.failure_reason or "").startswith(_UNMEASURED_STARTS)]
    return [] if measured else failed


def _record_full_review(context: _FlowContext, head: str, iteration: int) -> bool:
    scoped = _delta_review.current_decision(context)
    recorded = context.review_state.get(_FULL_REVIEW_HEADS) or []
    context.review_state[_FULL_REVIEW_HEADS] = [*recorded, head]
    _delta_review.set_current(context, _ReviewMode(_FULL, _FULL_REASON, head))
    _delta_review.take_selective_plan(context)
    # why: the head is on disk before the review starts, so a crash during it cannot allow another one after a resume;
    # why: without a path of its own the flow is resumed from the default one, where the save then goes.
    try:
        _save_checkpoint(context, context.checkpoint_path, in_flight_stage=_FlowStage.REVIEW)
    except OSError as exc:
        context.review_state[_FULL_REVIEW_HEADS] = recorded
        _delta_review.set_current(context, scoped)
        context.log(
            f"[Review Loop] No full review follows the unmeasured scoped review at iteration {iteration}: "
            f"the checkpoint could not be saved ({_bounded_error_context(str(exc))})."
        )
        return False
    return True


def _full_review_must_follow(
    context: _FlowContext, head: str, iteration: int, reviewers: _Sequence[_ReviewerResult]
) -> bool:
    if _workspace_mount.workspace_mounted() or not _delta_review.current_decision(context).scoped:
        return False
    refused = _unmeasured_reviewers(reviewers)
    if not refused:
        return False
    reason = _bounded_error_context(str(refused[0].failure_reason))
    if head in (context.review_state.get(_FULL_REVIEW_HEADS) or []):
        context.log(
            f"[Review Loop] Head {head} already had its one full review after an unmeasured scoped review; "
            f"the refusal at iteration {iteration} stands ({reason})."
        )
        return False
    if not _record_full_review(context, head, iteration):
        return False
    _count_accounting(context, "full_reviews", event=f"unmeasured:{head}")
    context.log(
        f"[Review Loop] Scoped review at iteration {iteration} refused as unmeasured for reviewer(s) "
        f"{', '.join(str(reviewer.index) for reviewer in refused)} "
        f"({reason}); one full review of head {head} starts."
    )
    return True
