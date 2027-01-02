from __future__ import annotations

from typing import Any

from sandbox_executor.flow.github.ci_policy import _extract_failed_ci_check_names
from sandbox_executor.flow.review import loop_state
from sandbox_executor.flow.review.approval_fingerprint import approval_fingerprint_of
from sandbox_executor.flow.review.loop_runtime import _LoopRuntime
from sandbox_executor.review_convergence import (
    ci_unchanged_halt_message,
    ci_unchanged_halted,
    next_ci_unchanged_streak,
)
from sandbox_executor.review_ensemble_support import _has_reviewer_objection
from sandbox_executor.review_report_data import collect_review_data

_STREAK_ATTRIBUTE = "_ci_unchanged_streak"


def _approved_without_findings(state: loop_state._ReviewLoopState) -> bool:
    return (
        bool(state.reviewers)
        and not _has_reviewer_objection(state.reviewers)
        and not collect_review_data(state.reviewers).findings
    )


def _halt_on_unchanged_ci(rt: _LoopRuntime, state: loop_state._ReviewLoopState) -> bool:
    if rt.effective_dry_run or state.infra_error:
        return False
    failing = sorted(_extract_failed_ci_check_names(state.last_ci_status, state.tests_failed))
    if not failing or not _approved_without_findings(state):
        setattr(rt.context, _STREAK_ATTRIBUTE, None)
        return False
    previous = getattr(rt.context, _STREAK_ATTRIBUTE, None)
    head = state.reviewed_head_sha or ""
    code_key = (
        (approval_fingerprint_of(rt.repo_dir, head, state.effective_base_branch) or head)
        if head and not rt.effective_dry_run
        else head
    )
    streak = next_ci_unchanged_streak(previous, failing, code_key, True)
    setattr(rt.context, _STREAK_ATTRIBUTE, streak)
    if streak is None or not ci_unchanged_halted(streak):
        return False
    state.infra_error = ci_unchanged_halt_message(streak)
    return True


def _evaluate_iteration_exit(
    rt: _LoopRuntime, state: loop_state._ReviewLoopState, iteration_breached: bool, iteration_timer: Any
) -> loop_state._IterationExit:
    if _halt_on_unchanged_ci(rt, state):
        return loop_state._IterationExit(True, f"[Review Loop] {state.infra_error}")
    return loop_state._evaluate_iteration_exit(state, iteration_breached, iteration_timer, rt.effective_dry_run)
