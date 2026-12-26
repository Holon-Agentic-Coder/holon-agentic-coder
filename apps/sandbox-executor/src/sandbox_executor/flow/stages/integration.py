from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sandbox_executor.flow.context import FlowContext, FlowStage, StageResult, StageStatus
from sandbox_executor.flow.dispatch import TEST_MEASUREMENT_KEYS, _stage_failure
from sandbox_executor.flow.git_refs import (
    _append_superseding_execution_row,
    _latest_execution_summary,
    _track_local_branch,
)
from sandbox_executor.flow.github.merge import merge_into_branch
from sandbox_executor.flow.stages.parent_takeover import _take_over_child_files
from sandbox_executor.ledger import read_merged_rows_at_ref
from sandbox_executor.ledger.order import utc_now_z

CHILD_ROW_KEYS = (
    "slug",
    "intent_branch",
    "execution_branch",
    "pr_number",
    "pr_url",
    "merge_commit",
    "approval_fingerprint",
)


def _superseding_row(summary_row: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
    try:
        prior_revision = int(summary_row.get("ledger_revision") or 1)
    except (TypeError, ValueError):
        prior_revision = 1
    children = [{key: entry.get(key) for key in CHILD_ROW_KEYS} for entry in payload["children_progress"]]
    row = {k: v for k, v in summary_row.items() if k not in TEST_MEASUREMENT_KEYS}
    if payload.get("inherited_touch_set"):
        row["inherited_touch_set"] = payload["inherited_touch_set"]
    row.update(
        {
            "status": "decomposed",
            "plan_branch": payload["plan_branch"],
            "children": children,
            "integrated": True,
            "summary": (
                f"Decomposed into {len(children)} sub-intent(s), each merged into '{payload['plan_branch']}' and "
                "integrated into this execution branch; Stage 4 raises the combined PR."
            ),
            "created_at": utc_now_z(),
            "ledger_revision": max(2, prior_revision + 1),
        }
    )
    return row


def _record_integration_row(context: FlowContext, payload: dict[str, Any]) -> str | None:
    exec_branch, exec_id = str(payload["execution_branch"]), str(payload.get("execution_id") or "")
    rows = read_merged_rows_at_ref(context.target_worktree, f"refs/remotes/origin/{exec_branch}", "executions.jsonl")
    latest = _latest_execution_summary(rows, exec_id, exec_branch) or {"entry_type": "summary", "execution_id": exec_id}
    # why: a resumed Stage 3 must never write a second integration row
    if latest.get("integrated"):
        return None
    return _append_superseding_execution_row(context, exec_branch, _superseding_row(latest, payload))


def integrate_children(context: FlowContext, start_time: str, payload: dict[str, Any]) -> StageResult:
    plan_branch, exec_branch = str(payload["plan_branch"]), str(payload.get("execution_branch") or "")
    if not exec_branch:
        error = "Execute stage failed: no parent execution branch to integrate."
        return _stage_failure(context, FlowStage.EXECUTE, start_time, error, **payload)
    slugs = ", ".join(str(e.get("slug")) for e in payload["children_progress"])
    message = f"integrate: merge {plan_branch} ({slugs}) into {exec_branch}"
    merged_sha, error = merge_into_branch(context.target_worktree, plan_branch, exec_branch, message)
    if merged_sha is None:
        reason = f"Execute stage failed: integrating '{plan_branch}' into '{exec_branch}' failed: {error}"
        return _stage_failure(context, FlowStage.EXECUTE, start_time, reason, **payload)
    widening_error, taken = _take_over_child_files(context, plan_branch, payload["children_progress"])
    if widening_error:
        reason = f"Execute stage failed: taking over the files admitted for the sub-intents failed: {widening_error}"
        return _stage_failure(context, FlowStage.EXECUTE, start_time, reason, **payload)
    if taken:
        payload["inherited_touch_set"] = taken
        listed = ", ".join(f"{item['path']} ({item['sub_intent']}, {item['rule']})" for item in taken)
        context.log(f"Stage 3: the parent plan takes over files admitted for its sub-intents: {listed}")
    row_error = _record_integration_row(context, payload)
    if row_error:
        reason = f"Execute stage failed: recording the integrated children on '{exec_branch}' failed: {row_error}"
        return _stage_failure(context, FlowStage.EXECUTE, start_time, reason, **payload)
    context.execution_branch = exec_branch
    _track_local_branch(context, exec_branch)
    payload["integrated"] = True
    context.log(f"Stage 3 completed: '{plan_branch}' integrated into '{exec_branch}'; Stage 4 raises the combined PR.")
    result = StageResult(
        stage=FlowStage.EXECUTE,
        status=StageStatus.SUCCESS,
        start_time=start_time,
        end_time=datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        payload=payload,
    )
    context.stage_results[FlowStage.EXECUTE.value] = result
    return result
