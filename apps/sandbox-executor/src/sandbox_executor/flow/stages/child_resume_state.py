from __future__ import annotations

import os
from typing import Any

from sandbox_executor.flow.checkpoint import load_checkpoint
from sandbox_executor.flow.checkpoint_discovery import get_default_checkpoint_path
from sandbox_executor.flow.context import FlowContext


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
    child.execution_branch, child.replan_attempts = saved.execution_branch, saved.replan_attempts
    return checkpoint.current_stage, None
