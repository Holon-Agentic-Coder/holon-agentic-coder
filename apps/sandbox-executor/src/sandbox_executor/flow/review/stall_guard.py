from __future__ import annotations

import os
import subprocess
from collections.abc import Mapping
from typing import Any

from sandbox_executor.budgets import load_budgets
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.review.approval_revision import _approval_counts
from sandbox_executor.flow.review.loop_runtime import _LoopRuntime
from sandbox_executor.flow.review.loop_state import _ReviewLoopState
from sandbox_executor.git_ref_helpers import _resolve_branch_ref
from sandbox_executor.launcher.role_model_env import env_with_role_model
from sandbox_executor.review_isolation_failure import CONCURRENT_ISOLATION_PREFIX, is_isolation_failure_reason
from sandbox_executor.review_request import build_scoped_diff, count_diff_paths

_STALL_STOP_KEY = "review_stall_stop"
_STALL_REASON_MARKERS = ("stall budget of", "exceeded")
_FAILED_STATUS = "FAILED"
_ISOLATION_FAILURE_PREFIX = CONCURRENT_ISOLATION_PREFIX


def _every_reviewer_stalled(reviewers: list[Any]) -> bool:
    if not reviewers:
        return False
    return all(_is_stall_cut(reviewer) for reviewer in reviewers)


def _is_stall_cut(reviewer: Any) -> bool:
    status = str(getattr(reviewer, "status", "") or "")
    reason = str(getattr(reviewer, "failure_reason", "") or "")
    return status == _FAILED_STATUS and all(marker in reason for marker in _STALL_REASON_MARKERS)


def _stall_failure_message(stall_seconds: float, reviewer_count: int) -> str:
    return (
        f"all {reviewer_count} reviewers were cut short by the {stall_seconds:g} s turn stall budget; "
        f"raise HOLON_TURN_STALL_SECONDS for long-thinking models"
    )


def _recorded_stall_stop(context: FlowContext) -> dict[str, Any]:
    stop = context.review_state.get(_STALL_STOP_KEY)
    return stop if isinstance(stop, dict) else {}


def _valid_diff_paths(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _reviewers_diff_paths(reviewers: list[Any]) -> int | None:
    for reviewer in reviewers:
        count = _valid_diff_paths(getattr(reviewer, "diff_paths", None))
        if count is not None:
            return count
    return None


def _flow_model_stall_seconds(context: FlowContext, diff_paths: int = 0) -> float:
    turn_budgets = load_budgets(env_with_role_model(os.environ, context.model), diff_paths=diff_paths).turn
    return turn_budgets.stall_seconds


def _failed_isolation(reviewer: Any) -> bool:
    status = str(getattr(reviewer, "status", "") or "")
    reason = str(getattr(reviewer, "failure_reason", "") or "")
    return status == _FAILED_STATUS and is_isolation_failure_reason(reason)


def _isolation_failure_message(unisolated: list[Any], reviewer_count: int) -> str:
    reason = str(getattr(unisolated[0], "failure_reason", "") or "")
    if reason.startswith(f"{CONCURRENT_ISOLATION_PREFIX}: "):
        return (
            f"{len(unisolated)} of {reviewer_count} reviewers could not get an isolated copy, so this round is not "
            f"counted and the flow is resumable: {reason}"
        )
    return (
        f"{len(unisolated)} of {reviewer_count} reviewers could not be isolated, so this round is not "
        f"counted and the flow is resumable: {reason}"
    )


# why: completed reviews are already saved per reviewer, so only the round counters are taken back for the resume
def _handle_failed_isolation_round(rt: _LoopRuntime, state: _ReviewLoopState) -> bool:
    unisolated = [reviewer for reviewer in state.reviewers if _failed_isolation(reviewer)]
    if not unisolated:
        return False
    message = _isolation_failure_message(unisolated, len(state.reviewers))
    state.iteration -= 1
    rt.counted_passes = max(0, rt.counted_passes - 1)
    state.infra_error = message
    rt.context.log(f"[Review Loop] {message}")
    return True


def _handle_all_stall_round(rt: _LoopRuntime, state: _ReviewLoopState) -> bool:
    if _handle_failed_isolation_round(rt, state):
        return True
    if _every_reviewer_stalled(state.reviewers):
        diff_paths = _reviewers_diff_paths(state.reviewers)
        stall_seconds = _flow_model_stall_seconds(rt.context, diff_paths=diff_paths or 0)
        message = _stall_failure_message(stall_seconds, len(state.reviewers))
        state.iteration -= 1
        state.infra_error = message
        stop_record: dict[str, Any] = {
            "head_sha": state.reviewed_head_sha or "",
            "stall_budget_seconds": stall_seconds,
            "message": message,
        }
        if diff_paths is not None:
            stop_record["diff_paths"] = diff_paths
        rt.context.review_state[_STALL_STOP_KEY] = stop_record
        rt.context.log(f"[Review Loop] {message}")
        return True
    if state.reviewers:
        rt.context.review_state.pop(_STALL_STOP_KEY, None)
    return False


def _refused_stall_result(state: _ReviewLoopState, message: str) -> dict[str, Any]:
    completed = state.first_label - 1
    return {
        "target": state.review_target,
        "approved": False,
        "merged": False,
        "ready_for_maintainer_merge": False,
        "consensus": {
            "approved": False,
            "score": 0.0,
            "iterations": completed,
            "passes": 0,
            "max_review_iterations": state.last_label,
            "status": "failed",
        },
        "halted_for_human": False,
        "human_merge_gate_enforced": False,
        "ci_checks": {},
        "trailers": "",
        "total_iterations": completed,
        "max_iterations": state.last_label,
        "findings": [],
        "severity": "clean",
        "reviewers": [],
        "ensemble_verdict": None,
        "error": message,
    }


def _resume_diff_paths(context: FlowContext, repo_dir: str, state: _ReviewLoopState, stop: Mapping[str, Any]) -> int:
    recorded = _valid_diff_paths(stop.get("diff_paths"))
    if recorded is not None:
        return recorded
    head_sha = state.reviewed_head_sha or ""
    base_ref = getattr(state, "effective_base_branch", "") or context.target_branch
    if not head_sha or not base_ref or not os.path.isdir(repo_dir):
        return 0
    try:
        resolved_base = _resolve_branch_ref(repo_dir, base_ref, prefer_remote=True) or base_ref
        diff_text, _ = build_scoped_diff(
            repo_dir, resolved_base, head_sha, review_paths=context.review_scope_paths or None
        )
    except (RuntimeError, OSError, subprocess.SubprocessError):
        return 0
    return count_diff_paths(diff_text)


def _stall_retry_refusal(context: FlowContext, repo_dir: str, state: _ReviewLoopState) -> dict[str, Any] | None:
    stop = _recorded_stall_stop(context)
    recorded_head = str(stop.get("head_sha") or "")
    recorded_budget = stop.get("stall_budget_seconds")
    if not recorded_head or not isinstance(recorded_budget, int | float):
        return None
    diff_paths = _resume_diff_paths(context, repo_dir, state, stop)
    if _flow_model_stall_seconds(context, diff_paths=diff_paths) != float(recorded_budget):
        return None
    # why: a head moved by an amendment row is a changed head, so the stopped retry is no longer the same retry
    stopped_on = {"reviewed_head": recorded_head}
    if not _approval_counts(context, repo_dir, state.reviewed_head_sha or "", stopped_on).counts:
        return None
    message = str(stop.get("message") or "") or _stall_failure_message(float(recorded_budget), len(state.reviewers))
    return _refused_stall_result(state, message)


def _ensemble_failure_summary(context: FlowContext, summaries: str) -> str:
    message = str(_recorded_stall_stop(context).get("message") or "")
    if message:
        return message
    return f"the reviewer ensemble did not complete ({summaries})"
