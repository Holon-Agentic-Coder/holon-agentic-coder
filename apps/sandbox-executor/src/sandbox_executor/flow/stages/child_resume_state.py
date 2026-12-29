from __future__ import annotations

import os
from typing import Any

from sandbox_executor.flow.checkpoint import load_checkpoint
from sandbox_executor.flow.checkpoint_discovery import get_default_checkpoint_path
from sandbox_executor.flow.context import FlowContext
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


def _load_child_checkpoint(context: FlowContext, child: FlowContext, entry: dict[str, Any]) -> tuple[Any, str | None]:
    path = get_default_checkpoint_path(context.target_worktree, str(entry["intent_branch"]).removesuffix("/_"))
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
