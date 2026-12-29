from __future__ import annotations

import os
from typing import Any

from sandbox_executor.flow.checkpoint import load_checkpoint
from sandbox_executor.flow.checkpoint_discovery import get_default_checkpoint_path
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.stages.flow_start_record import _FlowStartRecordError, _recorded_flow_start
from sandbox_executor.flow.stages.touch_set_widening import _record_scope_expansion, _stored_expansions


def _resumed_replan_attempts(saved_attempts: int, intent_amended: bool) -> int:
    return 0 if intent_amended else saved_attempts


def _carry_recorded_scope_expansion(
    saved_intent: dict[str, Any], rebuilt_intent: dict[str, Any], *, amended: bool
) -> None:
    if not amended:
        return
    recorded = _stored_expansions(saved_intent)
    if recorded:
        _record_scope_expansion(rebuilt_intent, recorded)


def _handed_target_branch_error(path: str, child: FlowContext) -> str | None:
    try:
        record = _recorded_flow_start(path)
    except _FlowStartRecordError as exc:
        return f"could not be resumed: {exc}"
    if record is None or child.target_branch == record.target_branch:
        return None
    return (
        f"could not be resumed: the plan branch '{child.target_branch}' that the parent hands to the part as its "
        f"target branch differs from the target branch '{record.target_branch}' the host recorded at the flow start "
        f"of the part in {record.record_file}"
    )


def _load_child_checkpoint(context: FlowContext, child: FlowContext, entry: dict[str, Any]) -> tuple[Any, str | None]:
    path = get_default_checkpoint_path(context.target_worktree, str(entry["intent_branch"]).removesuffix("/_"))
    if record_error := _handed_target_branch_error(path, child):
        return None, record_error
    if not os.path.exists(path):
        # why: re-running a child with an execution branch or PR would dispatch its executor again
        if entry.get("execution_branch") or entry.get("pr_number"):
            return (
                None,
                f"it has an execution branch or PR on origin but no checkpoint at {path}; refusing to re-run it",
            )
        return None, None
    try:
        checkpoint = load_checkpoint(path)
    except (OSError, ValueError) as exc:
        return None, f"could not be resumed: its checkpoint {path} could not be read: {exc}"
    saved = checkpoint.context
    child.stage_results = dict(saved.stage_results)
    child.intent_branch, child.plan_branch = saved.intent_branch, saved.plan_branch
    child.execution_branch = saved.execution_branch
    child.replan_attempts = _resumed_replan_attempts(saved.replan_attempts, context.intent_amended)
    _carry_recorded_scope_expansion(saved.intent_data, child.intent_data, amended=context.intent_amended)
    return checkpoint.current_stage, None
