from __future__ import annotations

import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from sandbox_executor.exit_errors import CliRefusal
from sandbox_executor.flow.checkpoint import load_checkpoint
from sandbox_executor.flow.checkpoint_discovery import get_default_checkpoint_path
from sandbox_executor.flow.child_progress import (
    _PARENT_AMENDMENT_KEY,
    IN_PROGRESS,
    MERGED,
    PROGRESS_KEY,
    REVIEW_DONE,
    has_recorded_decomposition,
)
from sandbox_executor.flow.context import REVIEW_BOUNDARY_STATUSES, FlowContext, FlowStage
from sandbox_executor.flow.stages.plan_amend_refusal import _NOTHING_WRITTEN

_SPLIT_AMENDMENT_KEY = "amended_split_flow"
_AMENDED_PARENT_FIELDS = ("goal", "constraints", "acceptance_criteria")
_STAGES_FROM_THE_REVIEW = (FlowStage.REVIEW, FlowStage.CALIBRATE, FlowStage.COMPLETED)


@dataclass(frozen=True)
class _SplitAmendment:
    amended_fields: tuple[str, ...]
    plan_branch: str
    execution_branch: str | None
    merged_children: tuple[tuple[int, str], ...]
    pending_children: tuple[tuple[int, str], ...]
    checkpointed_children: tuple[str, ...] = ()
    rereviewed_children: tuple[str, ...] = ()
    covered_by_final_correction: tuple[str, ...] = ()

    def as_metadata(self) -> dict[str, Any]:
        return {
            "rereviewed_children": list(self.rereviewed_children),
            "covered_by_final_correction": list(self.covered_by_final_correction),
            "amended_fields": list(self.amended_fields),
            "plan_branch": self.plan_branch,
            "execution_branch": self.execution_branch,
            "merged_children": [{"index": index, "slug": slug} for index, slug in self.merged_children],
            "pending_children": [{"index": index, "slug": slug} for index, slug in self.pending_children],
        }

    def describe(self) -> str:
        return (
            f"The amendment of {', '.join(self.amended_fields)} is applied on the existing branches of the flow split "
            f"into sub-intents: plan branch '{self.plan_branch}' and execution branch "
            f"'{self.execution_branch or 'none yet'}'; no new plan is written."
        )


def _decomposition_payload(context: FlowContext) -> dict[str, Any] | None:
    result = context.stage_results.get(FlowStage.EXECUTE.value)
    if result is None or not has_recorded_decomposition(result, context.plan_branch):
        return None
    return result.payload


def _children_named(progress: Sequence[Mapping[str, Any]], merged: bool) -> tuple[tuple[int, str], ...]:
    return tuple(
        (int(entry["index"]), str(entry.get("slug") or ""))
        for entry in progress
        if (entry.get("status") == MERGED) is merged
    )


def _child_checkpoint_path(context: FlowContext, entry: Mapping[str, Any]) -> str:
    intent_branch = str(entry.get("intent_branch") or "").removesuffix("/_")
    return get_default_checkpoint_path(context.target_worktree, intent_branch)


def _checkpointed_child_entries(
    context: FlowContext, progress: Sequence[Mapping[str, Any]]
) -> list[tuple[Mapping[str, Any], str]]:
    return [
        (entry, path)
        for entry in progress
        if entry.get("status") != MERGED and os.path.exists(path := _child_checkpoint_path(context, entry))
    ]


def _checkpointed_child_context(context: FlowContext, path: str) -> FlowContext:
    child = load_checkpoint(path).context
    child.target_worktree = context.target_worktree
    return child


# why: a sub-intent saved at or after its approved review is calibrated and merged on that approval, whatever status its
# why: parent recorded; the review status outlives a withdrawal, so a retried amendment names the same sub-intents, and
# why: an unreadable checkpoint is refused on its resume
def _approved_checkpoint_stage(path: str) -> FlowStage | None:
    try:
        checkpoint = load_checkpoint(path)
    except (OSError, ValueError):
        return None
    review = checkpoint.context.stage_results.get(FlowStage.REVIEW.value)
    approved = review is not None and review.status in REVIEW_BOUNDARY_STATUSES
    return checkpoint.current_stage if approved and checkpoint.current_stage in _STAGES_FROM_THE_REVIEW else None


# why: the review that approved such a sub-intent predates the amendment, so merging it as reviewed would let an
# why: approval of the earlier intent count; without a checkpoint it cannot be reviewed again, so it is refused
def _rereviewed_children(context: FlowContext) -> tuple[str, ...]:
    payload = _decomposition_payload(context)
    if payload is None:
        return ()
    progress = [entry for entry in payload[PROGRESS_KEY] if isinstance(entry, Mapping)]
    checkpointed = _checkpointed_child_entries(context, progress)
    resumable = [str(entry.get("slug") or "") for entry, _ in checkpointed]
    for entry in progress:
        if entry.get("status") == REVIEW_DONE and str(entry.get("slug") or "") not in resumable:
            raise CliRefusal(
                f"Error: sub-intent '{entry.get('slug')}' finished its review before the amendment and has no "
                f"checkpoint at {_child_checkpoint_path(context, entry)} to resume, so it cannot be reviewed again "
                f"with the amended text and its approval no longer counts. {_NOTHING_WRITTEN} Restore that "
                "checkpoint, or start a fresh flow for the amended intent."
            )
    return tuple(
        str(entry.get("slug") or "")
        for entry, path in checkpointed
        if entry.get("status") == REVIEW_DONE or _approved_checkpoint_stage(path) is not None
    )


def _snapshot_split_amendment(context: FlowContext, changed_fields: Sequence[str]) -> _SplitAmendment | None:
    payload = _decomposition_payload(context)
    if payload is None:
        return None
    progress = [entry for entry in payload[PROGRESS_KEY] if isinstance(entry, Mapping)]
    checkpointed = tuple(str(entry.get("slug") or "") for entry, _ in _checkpointed_child_entries(context, progress))
    merged = _children_named(progress, merged=True)
    return _SplitAmendment(
        amended_fields=tuple(changed_fields),
        plan_branch=str(payload.get("plan_branch") or context.plan_branch),
        execution_branch=str(payload.get("execution_branch") or context.execution_branch or "") or None,
        merged_children=merged,
        pending_children=_children_named(progress, merged=False),
        checkpointed_children=checkpointed,
        rereviewed_children=_rereviewed_children(context),
        covered_by_final_correction=tuple(slug for _, slug in merged),
    )


def _log_review_done_children(context: FlowContext, rereviewed: Sequence[str]) -> None:
    for slug in rereviewed:
        context.log(
            f"Amended intent: sub-intent '{slug}' finished its review before the amendment and is reviewed again "
            "with the amended text before its merge."
        )


# why: a sub-intent reviewed again from its own checkpoint keeps the status its parent recorded unless it says reviewed
def _reset_rereviewed(payload: Mapping[str, Any], rereviewed: Sequence[str]) -> None:
    for entry in payload[PROGRESS_KEY]:
        if isinstance(entry, dict) and entry.get("slug") in rereviewed and entry.get("status") == REVIEW_DONE:
            entry["status"] = IN_PROGRESS


def _amend_split_child_progress(child: FlowContext) -> tuple[str, ...]:
    rereviewed = _rereviewed_children(child)
    payload = _decomposition_payload(child)
    if payload is not None:
        _reset_rereviewed(payload, rereviewed)
    _log_review_done_children(child, rereviewed)
    return rereviewed


def _log_split_amendment(context: FlowContext, amendment: _SplitAmendment) -> None:
    pending = ", ".join(f"'{slug}'" for _, slug in amendment.pending_children)
    merged = ", ".join(f"'{slug}'" for _, slug in amendment.merged_children)
    context.log(amendment.describe())
    if amendment.pending_children:
        context.log(
            f"Amended intent: sub-intent(s) {pending} not yet merged receive the "
            "amended parent goal, constraints and acceptance criteria."
        )
    if amendment.checkpointed_children:
        checkpointed = ", ".join(f"'{slug}'" for slug in amendment.checkpointed_children)
        context.log(
            f"Amended intent: sub-intent(s) {checkpointed} resume from their saved checkpoint, so a plan they wrote "
            "before the amendment is kept and not written again; their executor, review and resolve read the amended "
            "intent row recorded on their branches."
        )
    if amendment.merged_children:
        context.log(
            f"Amended intent: sub-intent(s) {merged} already merged are neither run "
            "again nor rewritten; what the amendment changes for their work is left to the final correction: the "
            "review and resolve of the combined pull request."
        )
    _log_review_done_children(context, amendment.rereviewed_children)


def _apply_split_amendment(context: FlowContext, amended_intent: Mapping[str, Any], amendment: _SplitAmendment) -> None:
    payload = _decomposition_payload(context)
    if payload is None:
        return
    record = {field: amended_intent[field] for field in _AMENDED_PARENT_FIELDS if field in amended_intent}
    record["amended_fields"] = list(amendment.amended_fields)
    record["merged_children"] = [slug for _, slug in amendment.merged_children]
    # why: one record replaces the earlier one, so a second amendment never stacks on the first
    payload[_PARENT_AMENDMENT_KEY] = record
    _reset_rereviewed(payload, amendment.rereviewed_children)
    if not context.execution_branch and amendment.execution_branch:
        context.execution_branch = amendment.execution_branch
    _log_split_amendment(context, amendment)
