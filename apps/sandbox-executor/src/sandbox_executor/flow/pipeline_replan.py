from __future__ import annotations

import os
from typing import Protocol

from sandbox_executor.budgets import MAX_REPLAN_ATTEMPTS, MAX_SUB_INTENT_DEPTH
from sandbox_executor.flow.context import FlowContext, FlowStage, StageResult, StageStatus
from sandbox_executor.flow.git_refs import _resolve_branch_ref
from sandbox_executor.flow.stages.decomposition import PlanDecomposition
from sandbox_executor.flow.stages.excluded_retry_support import _carry_excluded_retry_files, _context_excluded_refusals
from sandbox_executor.flow.stages.plan_amend import _plan_branch_for_replan
from sandbox_executor.flow.stages.plan_decision import _format_entropy
from sandbox_executor.flow.stages.touch_set_guard import (
    _TOUCH_SET_WIDENING_EXCLUDED,
    TOUCH_SET_VIOLATION,
    _excluded_change_replan_exhausted,
    _excluded_change_replan_feedback,
    _resolve_effective_touch_set,
    touch_set_replan_exhausted,
    touch_set_replan_feedback,
)
from sandbox_executor.flow.stages.touch_set_widening import try_preserve_passing_widening
from sandbox_executor.flow.target_sync_hooks import at_turn_boundary
from sandbox_executor.flow.test_evidence import recorded_test_pass_rate
from sandbox_executor.ledger import read_merged_rows_at_ref
from sandbox_executor.module_budget_guard import budget_config_changes
from sandbox_executor.ref_names import execution_id_of

_REPLAN_TRIGGER_KEYS = ("over_budget", TOUCH_SET_VIOLATION, _TOUCH_SET_WIDENING_EXCLUDED)


class _ReplanHost(Protocol):
    context: FlowContext

    def _run_stage_once(self, stage: FlowStage) -> StageResult: ...
    def _record_stage(self, stage: FlowStage, result: StageResult) -> None: ...
    def save_checkpoint(self) -> str: ...
    def _replan_feedback(self, result: StageResult) -> str: ...
    def _replan_exhausted_error(self, result: StageResult) -> str | None: ...
    def _preserve_passing_execution(self, result: StageResult) -> StageResult | None: ...


class _ReplanMixin:
    def _replan_feedback(self: _ReplanHost, result: StageResult) -> str:
        if excluded := result.payload.get(_TOUCH_SET_WIDENING_EXCLUDED):
            return _excluded_change_feedback(self.context, list(excluded))
        attempt, files = self.context.replan_attempts, result.payload.get(TOUCH_SET_VIOLATION)
        entropy = _format_entropy(result.payload.get("entropy"))
        budget = _format_entropy(result.payload.get("entropy_budget"))
        why = f"plan entropy {entropy} exceeds the entropy budget {budget}"
        if files:
            why = "the execution changed files outside the plan's touch set"
        self.context.log(f"Stage 3: {why}; returning to Stage 2 (re-plan attempt {attempt} of {MAX_REPLAN_ATTEMPTS}).")
        if files:
            return touch_set_replan_feedback(str(self.context.plan_branch), list(files), attempt)
        if PlanDecomposition(self.context, [], "").depth_error() is None:
            request = "write a smaller plan within the budget, or add an explicit sub-intent list."
        else:
            # why: a sub-intent list here would be refused for depth, wasting the attempt.
            request = (
                "write a smaller single plan within the budget. Do not add a sub-intent list: this intent is at "
                f"the sub-intent depth limit of {MAX_SUB_INTENT_DEPTH}, so a sub-intent list would be refused."
            )
        return (
            f"The previous plan '{self.context.plan_branch}' has entropy {entropy}, above the entropy budget "
            f"{budget}, and lists no sub-intent list. Re-plan attempt {attempt} of {MAX_REPLAN_ATTEMPTS}: {request}"
        )

    def _replan_exhausted_error(self: _ReplanHost, result: StageResult) -> str | None:
        if not _replan_requested(result):
            return None
        attempts = self.context.replan_attempts
        if excluded := result.payload.get(_TOUCH_SET_WIDENING_EXCLUDED):
            return _excluded_change_replan_exhausted(list(excluded), attempts)
        if result.payload.get(TOUCH_SET_VIOLATION):
            return touch_set_replan_exhausted(list(result.payload[TOUCH_SET_VIOLATION]), attempts)
        return (
            f"Execute stage failed: plan entropy {_format_entropy(result.payload.get('entropy'))} exceeds the "
            f"entropy budget {_format_entropy(result.payload.get('entropy_budget'))} after "
            f"{attempts} re-plan attempts and the plan lists no sub-intent list."
        )

    def _preserve_passing_execution(self: _ReplanHost, result: StageResult) -> StageResult | None:
        if result.stage != FlowStage.EXECUTE or result.status != StageStatus.FAILED:
            return None
        files = result.payload.get(TOUCH_SET_VIOLATION)
        if not isinstance(files, list) or not files:
            return None
        exec_branch = str(result.payload.get("execution_branch") or self.context.execution_branch or "")
        if not exec_branch:
            return None
        declared = _resolve_effective_touch_set(self.context)
        preserved, _widened, decision = try_preserve_passing_widening(
            self.context, declared, list(files), result.payload, execution_branch=exec_branch
        )
        if not preserved:
            if decision is not None and not decision.admitted:
                self.context.log("Stage 3: widened touch set admission refused; falling back to Stage 2 re-plan.")
            return None
        self.context.execution_branch = exec_branch
        cleaned_payload = {
            key: value
            for key, value in result.payload.items()
            if key not in {TOUCH_SET_VIOLATION, "replan_requested", "failure_reason"}
        }
        cleaned_payload.update(
            {
                "execution_branch": exec_branch,
                "touch_set_widened": True,
                "widened_touch_set_paths": list(files),
                "execution_branch_preserved": True,
            }
        )
        preserved_result = StageResult(
            stage=FlowStage.EXECUTE,
            status=StageStatus.SUCCESS,
            start_time=result.start_time,
            end_time=result.end_time,
            error=None,
            payload=cleaned_payload,
        )
        self._record_stage(FlowStage.EXECUTE, preserved_result)
        return preserved_result

    def _replan_after_over_budget(self: _ReplanHost, result: StageResult) -> StageResult:
        while _replan_requested(result):
            if (preserved := self._preserve_passing_execution(result)) is not None:
                return preserved
            if self.context.replan_attempts >= MAX_REPLAN_ATTEMPTS:
                break
            self.context.replan_attempts += 1
            _note_replan_carry_over(self.context, result, self.save_checkpoint)
            feedback = self._replan_feedback(result)
            self.context.plan_branch = _plan_branch_for_replan(self.context)
            if (turn_err := at_turn_boundary(self.context, FlowStage.PLAN, self.context.replan_attempts)) is not None:
                return turn_err
            # why: re-plan feedback is transient, never checkpointed or written to a ledger.
            self.context.intent_data["replan_feedback"] = feedback
            try:
                plan_result = self._run_stage_once(FlowStage.PLAN)
            finally:
                self.context.intent_data.pop("replan_feedback", None)
            self._record_stage(FlowStage.PLAN, plan_result)
            if plan_result.status != StageStatus.SUCCESS:
                return plan_result
            result = self._run_stage_once(FlowStage.EXECUTE)
            self._record_stage(FlowStage.EXECUTE, result)

        if (error := self._replan_exhausted_error(result)) is not None:
            result.error = error
            result.payload = {**result.payload, "replan_attempts": self.context.replan_attempts}
            self.context.stage_results[FlowStage.EXECUTE.value] = result
            self.context.log(result.error)
            self.save_checkpoint()
        return result


def _excluded_change_feedback(context: FlowContext, files: list[str]) -> str:
    attempt = context.replan_attempts
    context.log(
        "Stage 3: the execution changed file(s) the intent excludes; returning to Stage 2 "
        f"(re-plan attempt {attempt} of {MAX_REPLAN_ATTEMPTS})."
    )
    # why: an amendment may clear the excluded list after the refusal, and the feedback must still name every file
    named = {path: f"{path} is excluded by the intent" for path in files}
    refusals = {**named, **_context_excluded_refusals(context, files)}
    _carry_excluded_retry_files(context, files)
    return _excluded_change_replan_feedback(str(context.plan_branch), refusals, attempt)


def _replan_requested(result: StageResult) -> bool:
    refused = any(result.payload.get(key) for key in _REPLAN_TRIGGER_KEYS)
    return result.stage == FlowStage.EXECUTE and result.status == StageStatus.FAILED and refused


def _execution_has_passing_tests(context: FlowContext, exec_branch: str, result: StageResult) -> bool:
    if recorded_test_pass_rate(result.payload.get("test_pass_rate")) == 1.0:
        return True
    repo_dir = context.target_worktree
    if not repo_dir or not os.path.exists(os.path.join(repo_dir, ".git")):
        return False
    ref = _resolve_branch_ref(repo_dir, exec_branch)
    if not ref:
        return False
    exec_id = execution_id_of(exec_branch)
    rows = read_merged_rows_at_ref(repo_dir, ref, "executions.jsonl")
    measured = [
        rate
        for row in rows
        if row.get("entry_type") == "summary"
        and (not exec_id or row.get("execution_id") == exec_id)
        and (rate := recorded_test_pass_rate(row.get("test_pass_rate"))) is not None
    ]
    return bool(measured) and measured[-1] == 1.0


def _note_replan_carry_over(context: FlowContext, result: StageResult, save: object) -> None:
    if result.payload.get(_TOUCH_SET_WIDENING_EXCLUDED):
        context.replan_carry_over_execution = None
        if callable(save):
            save()
        return
    files = result.payload.get(TOUCH_SET_VIOLATION)
    if not isinstance(files, list) or not files:
        return
    exec_branch = str(result.payload.get("execution_branch") or context.execution_branch or "")
    eligible = (
        bool(exec_branch)
        and not _context_excluded_refusals(context, files)
        and not budget_config_changes(list(files))
        and _execution_has_passing_tests(context, exec_branch, result)
    )
    context.replan_carry_over_execution = exec_branch if eligible else None
    if callable(save):
        save()
