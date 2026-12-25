from __future__ import annotations

import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from sandbox_executor.flow.checkpoint_discovery import get_default_checkpoint_path
from sandbox_executor.flow.child_progress import (
    _PARENT_AMENDMENT_KEY,
    IN_PROGRESS,
    MERGED,
    PROGRESS_KEY,
    REVIEW_DONE,
    has_recorded_decomposition,
)
from sandbox_executor.flow.context import FlowContext, FlowStage

_SPLIT_AMENDMENT_KEY = "amended_split_flow"
_AMENDED_PARENT_FIELDS = ("goal", "constraints", "acceptance_criteria")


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


def _review_done_outcome(
    progress: Sequence[Mapping[str, Any]], checkpointed: tuple[str, ...]
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    review_done = [str(entry.get("slug") or "") for entry in progress if entry.get("status") == REVIEW_DONE]
    rereviewed = tuple(slug for slug in review_done if slug in checkpointed)
    left_as_reviewed = tuple(slug for slug in review_done if slug not in checkpointed)
    return rereviewed, left_as_reviewed


def _snapshot_split_amendment(context: FlowContext, changed_fields: Sequence[str]) -> _SplitAmendment | None:
    payload = _decomposition_payload(context)
    if payload is None:
        return None
    progress = [entry for entry in payload[PROGRESS_KEY] if isinstance(entry, Mapping)]
    checkpointed = tuple(str(entry.get("slug") or "") for entry, _ in _checkpointed_child_entries(context, progress))
    rereviewed, left_as_reviewed = _review_done_outcome(progress, checkpointed)
    merged = _children_named(progress, merged=True)
    return _SplitAmendment(
        amended_fields=tuple(changed_fields),
        plan_branch=str(payload.get("plan_branch") or context.plan_branch),
        execution_branch=str(payload.get("execution_branch") or context.execution_branch or "") or None,
        merged_children=merged,
        pending_children=_children_named(progress, merged=False),
        checkpointed_children=checkpointed,
        rereviewed_children=rereviewed,
        covered_by_final_correction=(*(slug for _, slug in merged), *left_as_reviewed),
    )


def _log_review_done_children(context: FlowContext, rereviewed: Sequence[str], left_as_reviewed: Sequence[str]) -> None:
    for slug in rereviewed:
        context.log(
            f"Amended intent: sub-intent '{slug}' finished its review before the amendment and is reviewed again "
            "with the amended text before its merge."
        )
    for slug in left_as_reviewed:
        context.log(
            f"Amended intent: sub-intent '{slug}' finished its review before the amendment and has no checkpoint to "
            "resume; it is merged as reviewed and the final correction of the combined pull request covers the "
            "amendment for it."
        )


def _reset_rereviewed(payload: Mapping[str, Any], rereviewed: Sequence[str]) -> None:
    for entry in payload[PROGRESS_KEY]:
        if isinstance(entry, dict) and entry.get("slug") in rereviewed:
            entry["status"] = IN_PROGRESS


def _split_child_outcome(child: FlowContext) -> tuple[tuple[str, ...], tuple[str, ...]]:
    payload = _decomposition_payload(child)
    if payload is None:
        return (), ()
    progress = [entry for entry in payload[PROGRESS_KEY] if isinstance(entry, Mapping)]
    checkpointed = tuple(str(entry.get("slug") or "") for entry, _ in _checkpointed_child_entries(child, progress))
    return _review_done_outcome(progress, checkpointed)


def _amend_split_child_progress(child: FlowContext) -> tuple[tuple[str, ...], tuple[str, ...]]:
    rereviewed, left_as_reviewed = _split_child_outcome(child)
    payload = _decomposition_payload(child)
    if payload is not None:
        _reset_rereviewed(payload, rereviewed)
    _log_review_done_children(child, rereviewed, left_as_reviewed)
    return rereviewed, left_as_reviewed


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
    merged = {slug for _, slug in amendment.merged_children}
    left_as_reviewed = [slug for slug in amendment.covered_by_final_correction if slug not in merged]
    _log_review_done_children(context, amendment.rereviewed_children, left_as_reviewed)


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
