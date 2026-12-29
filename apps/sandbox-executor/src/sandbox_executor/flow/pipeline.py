from __future__ import annotations

import logging
import os
import subprocess
import time
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any, ClassVar

from sandbox_executor.base_ci_gate import check_base_ci, guard_stage_runner
from sandbox_executor.budget_limits import UNLIMITED, minutes_text, unlimited_stage_warning
from sandbox_executor.budgets import Budgets, StageTimer, load_budgets
from sandbox_executor.flow.calibrate_rerun import rerun_calibration
from sandbox_executor.flow.calibrate_sync import restore_starting_branch
from sandbox_executor.flow.checkpoint import save_checkpoint
from sandbox_executor.flow.checkpoint_guard import kept_dry_run_checkpoint
from sandbox_executor.flow.child_progress import has_recorded_decomposition
from sandbox_executor.flow.context import FlowContext, FlowStage, StageResult, StageStatus
from sandbox_executor.flow.dispatch import _stage_failure
from sandbox_executor.flow.end_of_flow_sync import finish_flow
from sandbox_executor.flow.github import ci_head_checks
from sandbox_executor.flow.github.pr_halt import hold_halted_pr
from sandbox_executor.flow.limit_wait import LimitClock, run_stage_waiting_out_limits
from sandbox_executor.flow.pipeline_base_ci import (
    _exclude_base_ci_wait,
    _record_base_ci_wait,
    _refuse_execution,
    _verdicts_waited_out,
    _wait_while_base_is_red,
)
from sandbox_executor.flow.pipeline_budget import _StageBudgetMixin
from sandbox_executor.flow.pipeline_failed_tests import _attach_failed_tests, _start_test_run_record
from sandbox_executor.flow.pipeline_replan import _ReplanMixin
from sandbox_executor.flow.pipeline_stage_scope import _stage_scope
from sandbox_executor.flow.resume_guard import _resume_context_error
from sandbox_executor.flow.review_restart import approval_stands, calibrate_with_review_restart
from sandbox_executor.flow.stage_status import _PIPELINE_STOP_STATUSES, REVIEW_BOUNDARY_STATUSES
from sandbox_executor.flow.stages.calibrate import run_calibrate_stage
from sandbox_executor.flow.stages.children import _register_child_pipeline_runner, resume_children
from sandbox_executor.flow.stages.execute import run_execute_stage as _dispatch_execute_stage
from sandbox_executor.flow.stages.intent import run_intent_stage
from sandbox_executor.flow.stages.plan import run_plan_stage
from sandbox_executor.flow.stages.review import run_review_stage
from sandbox_executor.flow.target_sync_hooks import at_stage_boundary
from sandbox_executor.flow.target_sync_result import SyncBoundary
from sandbox_executor.flow.worktree_edit_backup import _back_up_uncommitted_worktree_edits
from sandbox_executor.flow_guard import pre_run_guard_error
from sandbox_executor.git_flow import target_worktree_problem
from sandbox_executor.ledger import validate_stage_ledger
from sandbox_executor.redaction import redact_agent_secrets

logger = logging.getLogger(__name__)

STAGE_RUNNER_KEY = "stage_runner"


# why: the gate guards agent dispatch, so a test that replaces a whole stage runner also replaces its gate.
run_execute_stage = guard_stage_runner(
    lambda context, **options: _dispatch_execute_stage(context, **options),
    lambda context: _exclude_base_ci_wait(
        context,
        _wait_while_base_is_red(
            context, check_base_ci(context, head_checks=ci_head_checks, waited_out=_verdicts_waited_out(context))
        ),
    ),
    _refuse_execution,
    _record_base_ci_wait,
)


class PipelineEngine(_ReplanMixin, _StageBudgetMixin):
    STAGE_HANDLERS: ClassVar[dict[FlowStage, Callable[[PipelineEngine], StageResult]]] = {
        FlowStage.INTENT: lambda engine: run_intent_stage(engine.context),
        FlowStage.PLAN: lambda engine: run_plan_stage(engine.context),
        FlowStage.EXECUTE: lambda engine: engine._run_execute_stage(),
        FlowStage.REVIEW: lambda engine: run_review_stage(engine.context),
        FlowStage.CALIBRATE: lambda engine: engine._run_calibrate_stage(),
    }
    STAGE_ORDER: ClassVar[list[FlowStage]] = list(STAGE_HANDLERS)
    # why: a post-hoc stage-budget overrun only records these stages' finished results, never downgrades them.
    POST_HOC_BUDGET_EXEMPT: ClassVar[frozenset[FlowStage]] = frozenset({FlowStage.REVIEW, FlowStage.CALIBRATE})

    def __init__(
        self,
        context: FlowContext,
        from_stage: FlowStage | str | None = None,
        checkpoint_path: str | None = None,
        budgets: Budgets | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.context: FlowContext = context
        self.from_stage = FlowStage.from_str(from_stage) if from_stage else None
        # why: Stage 3 saves its admission state to the same checkpoint, so the context carries the path too.
        self.checkpoint_path = context.checkpoint_path = checkpoint_path
        self.budgets = budgets or load_budgets(os.environ)
        self.clock = clock
        # why: deliberately not checkpointed; it holds only while the first stage of a Stage 3 resume is pending.
        self._resume_partial_pending = False
        self.worktree_validator: Callable[[str], str | None] | None = None
        self.limit_clock = LimitClock()

    def timed_execute_stage(self, stage: FlowStage) -> StageResult:
        timer = StageTimer(stage.value, self.stage_budget_seconds(stage), clock=self.clock)
        if timer.unlimited:
            self.context.log(f"WARNING: {unlimited_stage_warning(stage.value)}")
        try:
            with _stage_scope(stage, timer):
                result = self.execute_stage(stage)
        except Exception as e:
            logger.warning("stage execution failed (%s)", type(e).__name__)
            result = self.handle_stage_failure(stage, e)
        elapsed = timer.stop()
        budget_seconds = self.stage_budget_seconds(stage, result)
        result.elapsed_seconds = round(elapsed, 3)
        result.budget_seconds = budget_seconds
        if budget_seconds is None:
            result.payload = {**result.payload, "stage_budget": UNLIMITED}
            return result
        if elapsed > budget_seconds and result.status not in (*_PIPELINE_STOP_STATUSES, StageStatus.SKIPPED):
            # why: a decomposed Execute stage spans whole child pipelines whose stages ran under their own budgets.
            if stage in self.POST_HOC_BUDGET_EXEMPT or result.payload.get("decomposed"):
                result.payload = {
                    **result.payload,
                    "budget_overrun": {
                        "budget_name": "stage",
                        "budget_seconds": budget_seconds,
                        "elapsed_seconds": round(elapsed, 3),
                    },
                }
                self.context.log(
                    f"WARNING: Stage '{stage.value}' ran {elapsed / 60.0:.1f} min against its "
                    f"{minutes_text(budget_seconds)} min budget; keeping its '{result.status.value}' result."
                )
                return result
            result.status = StageStatus.FAILED
            result.error = (
                f"Stage '{stage.value}' exceeded its stage budget: {elapsed / 60.0:.1f} min elapsed against "
                f"{minutes_text(budget_seconds)} min."
            )
            result.payload = {
                **result.payload,
                "budget_breach": {"budget_name": "stage", "budget_seconds": budget_seconds},
            }
            self.context.log(result.error)
        return result

    def _rerun_if_calibrate(self, stage: FlowStage, result: StageResult) -> StageResult:
        if stage != FlowStage.CALIBRATE:
            return result
        return rerun_calibration(self.context, result, run_calibrate_stage)

    def _run_stage_once(self, stage: FlowStage) -> StageResult:
        self.context.log(f"--> [Flow Engine] Entering stage: {stage.value.upper()}")
        _start_test_run_record()
        # why: the Stage 5 rerun happens before the result is recorded, so the checkpoint holds the refreshed result.
        return self._rerun_if_calibrate(stage, self.timed_execute_stage(stage))

    def _replan_feedback(self, result: StageResult) -> str:
        # why: the turn-boundary sync that follows belongs to Stage 2, so its halt must not name the Stage 3 tests.
        _start_test_run_record()
        return super()._replan_feedback(result)

    def _record_stage(self, stage: FlowStage, result: StageResult) -> None:
        self.after_stage(stage, result)
        self.save_checkpoint()

    def _run_execute_stage(self) -> StageResult:
        # why: only the first Execute stage of a Stage 3 resume continues partial work; a re-plan starts afresh.
        resume_partial, self._resume_partial_pending = self._resume_partial_pending, False
        previous = self.context.stage_results.get(FlowStage.EXECUTE.value)
        if previous is not None and has_recorded_decomposition(previous, self.context.plan_branch):
            # why: a decomposed Stage 3 never re-dispatches the parent; its children resume from their progress.
            return resume_children(self.context, previous)
        if resume_partial:
            return run_execute_stage(self.context, resume_partial=True)
        return run_execute_stage(self.context)

    def _run_calibrate_stage(self) -> StageResult:
        if self.context.skip_calibrate:
            return StageResult(stage=FlowStage.CALIBRATE, status=StageStatus.SKIPPED, payload={"skipped_by_flag": True})
        return run_calibrate_stage(self.context)

    def execute_stage(self, stage: FlowStage) -> StageResult:
        if (handler := self.STAGE_HANDLERS.get(stage)) is None:
            return StageResult(stage=stage, status=StageStatus.FAILED, error=f"Unsupported stage '{stage}'")
        return handler(self)

    def after_stage(self, stage: FlowStage, result: StageResult) -> None:
        _stamp_stage_runner(self.context, result)
        if result.budget_seconds is None:
            result.budget_seconds = self.stage_budget_seconds(stage, result)
        if result.elapsed_seconds is None and result.status == StageStatus.SKIPPED:
            result.elapsed_seconds = 0.0
        _attach_failed_tests(self.context, stage, result)
        self.context.stage_results[stage.value] = result
        self.context.log(f"<-- [Flow Engine] Exited stage: {stage.value.upper()} (status={result.status.value})")
        self.context.log(result.summary_line())

        repo_dir = getattr(self.context, "target_worktree", None) or getattr(self.context, "repo_dir", None)
        validate_stage_ledger(repo_dir, stage)

    def handle_stage_failure(self, stage: FlowStage, error: Exception) -> StageResult:
        err_msg = redact_agent_secrets(f"Unhandled exception in stage '{stage.value}': {error}")
        self.context.log(err_msg)
        res = StageResult(stage=stage, status=StageStatus.FAILED, error=err_msg)
        self.context.stage_results[stage.value] = res
        return res

    def save_checkpoint(self) -> str:
        path = self.checkpoint_path
        return kept_dry_run_checkpoint(self.context, path) or save_checkpoint(self.context, path)

    def run(self) -> dict[str, StageResult]:
        try:
            return self._run_stages()
        finally:
            hold_halted_pr(self.context)
            restore_starting_branch(self.context)

    def _start_index(self) -> int:
        if not self.from_stage:
            return 0
        try:
            return self.STAGE_ORDER.index(self.from_stage)
        except ValueError:
            valid = [s.value for s in self.STAGE_ORDER]
            raise ValueError(f"Invalid resumption stage '{self.from_stage}'. Must be one of: {valid}") from None

    def _halt_on(self, result: StageResult) -> None:
        # why: a target sync that blocks a flow start or a re-plan returns its result without recording it.
        if STAGE_RUNNER_KEY not in result.payload:
            self._record_stage(result.stage, result)
        self.context.log(f"Pipeline halted due to failure in stage '{result.stage.value}'.")

    def _run_stages(self) -> dict[str, StageResult]:
        start_idx = self._start_index()
        _start_test_run_record(self.context, self.STAGE_ORDER[start_idx:])
        # why: cli.py sets from_stage from the checkpoint, so a --checkpoint resume at Stage 3 counts too.
        self._resume_partial_pending = self.from_stage == FlowStage.EXECUTE
        first_stage = self.STAGE_ORDER[start_idx]
        self.context.log(
            f"Pipeline run initiated from stage: {first_stage.value.upper()} "
            f"(dry_run={self.context.dry_run}, auto_calibrate={self.context.auto_calibrate})"
        )
        _back_up_uncommitted_worktree_edits(self.context, self.from_stage)
        guard_error = pre_run_guard_error(
            self.context, self.worktree_validator, self.from_stage
        ) or _resume_context_error(self.context, self.from_stage, self.checkpoint_path)
        if guard_error is not None:
            _stage_failure(self.context, first_stage, datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"), guard_error)
            self.context.log(f"Pipeline halted due to failure in stage '{first_stage.value}'.")
            return self.context.stage_results
        if (start_failure := at_stage_boundary(self.context, first_stage, SyncBoundary.FLOW_START)) is not None:
            self._halt_on(start_failure)
            return self.context.stage_results

        for stage in self.STAGE_ORDER[start_idx:]:
            if stage == FlowStage.CALIBRATE and self.context.skip_calibrate:
                self._skip_calibration()
                continue

            # why: a resumed Stage 5 may restart Stage 4 on a red merged head too.
            if stage == FlowStage.CALIBRATE:
                result = calibrate_with_review_restart(self.context, self._run_stage_once, self._record_stage)
            else:
                result = run_stage_waiting_out_limits(self, stage, self.limit_clock)

            if stage == FlowStage.EXECUTE:
                result = self._replan_after_over_budget(result)

            if result.status in _PIPELINE_STOP_STATUSES:
                self._halt_on(result)
                break

            # why: Stage 4 ends at the consensus boundary before merge; no earlier stage halts or waits for a human.
            if result.status in REVIEW_BOUNDARY_STATUSES:
                self._handle_review_boundary(stage, result)
                break
            rev = self.context.stage_results.get(FlowStage.REVIEW.value)
            if stage == FlowStage.CALIBRATE and result.status == StageStatus.SUCCESS and rev is not None:
                self._finalize_approved_flow(stage, rev)

        return self.context.stage_results

    def _handle_review_boundary(self, stage: FlowStage, result: StageResult) -> None:
        if stage == FlowStage.REVIEW:
            self._calibrate_after_consensus_halt()
        cal = self.context.stage_results.get(FlowStage.CALIBRATE.value)
        if approval_stands(self.context, result) and (cal is None or cal.status != StageStatus.FAILED):
            self._finalize_approved_flow(stage)
        elif not approval_stands(self.context, result):
            halt = f"safely halted for human intervention at stage '{stage.value}'. Halting execution without merging."
            self.context.log(f"Pipeline {halt}")

    def _finalize_approved_flow(self, stage: FlowStage, review: StageResult | None = None) -> None:
        if review is not None and not approval_stands(self.context, review):
            return
        end_sync = finish_flow(self.context, self._run_stage_once, self._record_stage)
        if end_sync.blocked or not end_sync.clean:
            self._record_stage(FlowStage.CALIBRATE, end_sync.failure_result(self.context))
            self.context.log(f"Pipeline blocked at end-of-flow sync: {end_sync.reason}")
            return
        done = f"review approved, waits for the independent check (stage '{stage.value}'); completed successfully."
        self.context.log(f"Pipeline finished at the merge boundary: {done}")

    def _calibrate_after_consensus_halt(self) -> None:
        if self.context.skip_calibrate:
            self._skip_calibration()
        elif self.context.auto_calibrate:
            calibrate_with_review_restart(self.context, self._run_stage_once, self._record_stage)

    def _skip_calibration(self) -> None:
        self.context.log("Stage 5 (CALIBRATE) skipped due to --skip-calibrate flag.")
        self._record_stage(FlowStage.CALIBRATE, self._run_calibrate_stage())


def _stamp_stage_runner(context: FlowContext, result: StageResult) -> None:
    if result.status == StageStatus.SKIPPED or STAGE_RUNNER_KEY in result.payload:
        return
    # why: a stage that recorded its own runner keeps that record over the context's current values.
    result.payload = {**result.payload, STAGE_RUNNER_KEY: {"agent": context.agent, "model": context.model}}


# why: avoids a children -> pipeline import cycle while preserving patch.object(PipelineEngine, "run", ...).
_register_child_pipeline_runner(lambda child, from_stage: PipelineEngine(child, from_stage=from_stage).run())


def run_flow_pipeline(
    context: FlowContext,
    from_stage: FlowStage | str | None = None,
    checkpoint_path: str | None = None,
) -> dict[str, Any]:
    try:
        engine = PipelineEngine(context, from_stage=from_stage, checkpoint_path=checkpoint_path)
        engine.worktree_validator = target_worktree_problem
        engine.run()
        return context.to_dict()
    finally:
        if context.token_reduce:
            try:
                from sandbox_executor.launcher import sidecar

                sidecar.teardown_token_reduction_proxy()
            except (ImportError, OSError, RuntimeError, subprocess.SubprocessError) as exc:
                logger.warning(
                    "Token reduction proxy teardown failed (%s: %s)",
                    type(exc).__name__,
                    redact_agent_secrets(str(exc)),
                )
