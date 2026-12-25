from __future__ import annotations

import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from sandbox_executor.flow.checkpoint_discovery import get_default_checkpoint_path
from sandbox_executor.flow.child_progress import (
    _PARENT_AMENDMENT_KEY,
    MERGED,
    PROGRESS_KEY,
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

    def as_metadata(self) -> dict[str, Any]:
        return {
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


def _has_child_checkpoint(context: FlowContext, entry: Mapping[str, Any]) -> bool:
    intent_branch = str(entry.get("intent_branch") or "").removesuffix("/_")
    return os.path.exists(get_default_checkpoint_path(context.target_worktree, intent_branch))


def _checkpointed_children(context: FlowContext, progress: Sequence[Mapping[str, Any]]) -> tuple[str, ...]:
    return tuple(
        str(entry.get("slug") or "")
        for entry in progress
        if entry.get("status") != MERGED and _has_child_checkpoint(context, entry)
    )


def _snapshot_split_amendment(context: FlowContext, changed_fields: Sequence[str]) -> _SplitAmendment | None:
    payload = _decomposition_payload(context)
    if payload is None:
        return None
    progress = [entry for entry in payload[PROGRESS_KEY] if isinstance(entry, Mapping)]
    return _SplitAmendment(
        amended_fields=tuple(changed_fields),
        plan_branch=str(payload.get("plan_branch") or context.plan_branch),
        execution_branch=str(payload.get("execution_branch") or context.execution_branch or "") or None,
        merged_children=_children_named(progress, merged=True),
        pending_children=_children_named(progress, merged=False),
        checkpointed_children=_checkpointed_children(context, progress),
    )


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
            "before the amendment is kept and not written again, and their executor, review and resolve read the "
            "intent rows recorded on their branches before the amendment; what the amendment changes for their work "
            "is left to the review and resolve of the combined pull request."
        )
    if amendment.merged_children:
        context.log(
            f"Amended intent: sub-intent(s) {merged} already merged are neither run "
            "again nor rewritten; what the amendment changes for their work is left to the review and resolve of the "
            "combined pull request."
        )


def _apply_split_amendment(context: FlowContext, amended_intent: Mapping[str, Any], amendment: _SplitAmendment) -> None:
    payload = _decomposition_payload(context)
    if payload is None:
        return
    record = {field: amended_intent[field] for field in _AMENDED_PARENT_FIELDS if field in amended_intent}
    record["amended_fields"] = list(amendment.amended_fields)
    record["merged_children"] = [slug for _, slug in amendment.merged_children]
    # why: one record replaces the earlier one, so a second amendment never stacks on the first
    payload[_PARENT_AMENDMENT_KEY] = record
    if not context.execution_branch and amendment.execution_branch:
        context.execution_branch = amendment.execution_branch
    _log_split_amendment(context, amendment)
