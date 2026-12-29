from __future__ import annotations

import dataclasses
from collections.abc import Callable, Mapping
from typing import Any

from sandbox_executor.flow.review.acceptance_check import clear_unmet_on_new_head
from sandbox_executor.flow.review.approval_gates import DiffGate, record_diff_gate
from sandbox_executor.flow.review.budget_window import _can_continue_review_loop
from sandbox_executor.flow.review.loop_iteration import _run_iteration_loop
from sandbox_executor.flow.review.loop_runtime import _LoopRuntime, _merged_pr_result
from sandbox_executor.flow.review.loop_state import _ReviewLoopState
from sandbox_executor.review_finding_outcomes import undisposed_findings


def _leave_the_approved_head(rt: _LoopRuntime, state: _ReviewLoopState, merged_head: str) -> None:
    state.ensemble_verdict, state.blockers, state.ci_wait, state.is_dirty = None, [], None, False
    # why: the answers are recorded by now; a row that waits for a dropped answer would block the next approval
    state.carried_rows = undisposed_findings(state.carried_rows, state.all_dispositions)
    state.pending_dispositions = ()
    clear_unmet_on_new_head(state)
    if state.resolved_target is not None:
        state.resolved_target = dataclasses.replace(state.resolved_target, head_sha=merged_head)
    # why: a merge that kept the own change has an equal fingerprint, and an approved gate would skip the reviewers
    record_diff_gate(
        rt.context, DiffGate(False, merged_head, base_branch=state.effective_base_branch, iteration=state.iteration)
    )


def _continue_on_merged_head(
    rt: _LoopRuntime,
    state: _ReviewLoopState,
    posting_res: Mapping[str, Any],
    post_error: str | None,
    finalize: Callable[[_LoopRuntime, _ReviewLoopState], dict[str, Any]],
) -> tuple[str | None, dict[str, Any] | None]:
    gate = posting_res.get("conflict_gate") or {}
    if not gate.get("merged"):
        return post_error, None
    merged_head, merged = str(gate["merged_head"]), f"target branch '{state.effective_base_branch}' merged"
    if not _can_continue_review_loop(rt.counted_passes, state):
        spent = (
            f"conflict gate: {merged} at {merged_head[:8]}, but the review budget of {state.budget} iteration(s) is "
            "spent; a resume with --from-stage review and a higher --max-review-iterations reviews that head"
        )
        return spent, None
    rt.context.log(f"[Review Loop] Conflict gate: {merged}; the review continues at {merged_head[:8]}.")
    _leave_the_approved_head(rt, state, merged_head)
    if (merged_exit := _run_iteration_loop(rt, state)) is not None:
        iteration, passes, pr_number = merged_exit
        return None, _merged_pr_result(rt.review_target, iteration, state.last_label, pr_number, passes=passes)
    return None, finalize(rt, state)
