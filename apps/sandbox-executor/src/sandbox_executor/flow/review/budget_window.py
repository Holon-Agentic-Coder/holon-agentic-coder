from __future__ import annotations

import subprocess
from collections.abc import Mapping
from typing import Any

from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.git_refs import _resolve_review_commit
from sandbox_executor.flow.review.approval_gates import diff_gate_holds, diff_gate_of
from sandbox_executor.flow.review.loop_state import _ReviewLoopState
from sandbox_executor.git import run_git
from sandbox_executor.review_accounting import (
    format_iteration_windows,
    int_or_zero,
    iteration_windows_of,
    start_review_window,
)


def _resolve_resume_head(context: FlowContext) -> str | None:
    repo_dir = context.target_worktree
    if not repo_dir:
        return None
    target = str(context.execution_branch or context.intent_branch or "HEAD").strip()
    try:
        short_sha = _resolve_review_commit(repo_dir, target, fetch=False)
        if not short_sha or (short_sha == target and target != "HEAD"):
            return None
        proc = run_git(["rev-parse", "--verify", "--quiet", f"{short_sha}^{{commit}}"], cwd=repo_dir, check=False)
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        return None
    full_sha = proc.stdout.strip() if proc.returncode == 0 and isinstance(proc.stdout, str) else ""
    return full_sha or None


def _approved_head_for_resume(context: FlowContext) -> bool:
    if int_or_zero(context.review_iterations_done) <= 0:
        return False
    gate = diff_gate_of(context)
    if gate is None or not gate.approved:
        return False
    head = _resolve_resume_head(context)
    if head:
        return diff_gate_holds(context, context.target_worktree, head)
    return bool(gate.reviewed_head)


def _prepare_approved_resume_window(context: FlowContext) -> bool:
    if not _approved_head_for_resume(context):
        return False
    start_review_window(context, reason="approved_head_resume")
    summary = format_iteration_windows(
        iteration_windows_of(context), context.review_iterations_done, context.max_review_iterations
    )
    context.log(f"[Review Loop] Latest head already approved; starting fresh review budget window ({summary}).")
    return True


def _record_engine_loop_iterations(context: FlowContext, loop_res: Mapping[str, Any]) -> None:
    raw_counted = loop_res.get("counted_iterations")
    counted = int(loop_res.get("total_iterations") or 0) if raw_counted is None else int(raw_counted)
    context.review_iterations_done = max(context.review_iterations_done, counted)
    windows = iteration_windows_of(context)
    if windows:
        summary = format_iteration_windows(windows, context.review_iterations_done, context.max_review_iterations)
        context.log(f"[Review Loop] Review iteration windows: {summary}.")


def _counted_passes_of(rt: Any, state: _ReviewLoopState) -> int:
    value = getattr(rt, "counted_passes", None)
    first_label = int(getattr(state, "first_label", 1))
    return max(0, state.iteration - first_label + 1) if value is None else int(value)


def _can_continue_review_loop(counted_passes: int, state: _ReviewLoopState) -> bool:
    return counted_passes < state.budget and state.iteration < state.last_label + state.budget


def _record_reused_pass_count(rt: Any, state: _ReviewLoopState, prior_counted: int) -> None:
    if rt.counted_passes == prior_counted and state.blockers:
        rt.counted_passes += 1


def _counted_iterations_of(state: _ReviewLoopState, counted_passes: int) -> int:
    return int(getattr(state, "first_label", 1)) - 1 + counted_passes


def _is_budget_exhausted(state: _ReviewLoopState, counted_passes: int) -> bool:
    return counted_passes >= state.budget or state.iteration >= state.last_label + state.budget
