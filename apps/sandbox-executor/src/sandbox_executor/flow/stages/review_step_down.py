from __future__ import annotations

from typing import Any

from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.review.stall_guard import _STALL_STOP_KEY, _recorded_stall_stop
from sandbox_executor.quota_park import ExhaustedRunner, read_quota_stop, review_quota_stop
from sandbox_executor.quota_step_down import step_down_for_quota, step_down_for_stall


def next_review_step_down(context: FlowContext, loop_res: dict[str, Any]) -> dict[str, Any] | None:
    if _quota_retry_allowed(context, loop_res) and (record := _review_step_down(context, loop_res)):
        return record
    return _stall_step_down(context, loop_res)


def _stall_step_down(context: FlowContext, loop_res: dict[str, Any]) -> dict[str, Any] | None:
    stop = _recorded_stall_stop(context)
    if (
        not stop
        or loop_res.get("error") != stop.get("message")
        or context.review_iterations_done >= context.max_review_iterations
    ):
        return None
    record = step_down_for_stall(context, ExhaustedRunner(context.agent, context.model))
    if record:
        context.review_state.pop(_STALL_STOP_KEY, None)
    return record


def _quota_retry_allowed(context: FlowContext, loop_res: dict[str, Any]) -> bool:
    mergeability = loop_res.get("mergeability") or {}
    error = loop_res.get("error")
    non_quota_error = bool(error) and read_quota_stop(error) is None
    return not (
        (loop_res.get("consensus") or {}).get("approved")
        or mergeability.get("is_dirty")
        or mergeability.get("merge_state_status") == "MISSING_REF"
        or non_quota_error
        or loop_res.get("budget_breach")
        or context.review_iterations_done >= context.max_review_iterations
    )


def _review_step_down(context: FlowContext, loop_res: dict[str, Any]) -> dict[str, Any] | None:
    found = review_quota_stop(loop_res.get("reviewers") or [])
    if found is None:
        return None
    reviewer, stop = found
    runner = ExhaustedRunner(str(reviewer.get("agent") or ""), str(reviewer.get("model") or context.model))
    return step_down_for_quota(context, runner, stop)
