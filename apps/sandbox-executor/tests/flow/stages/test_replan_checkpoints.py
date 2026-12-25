import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
import sandbox_executor.flow.pipeline as pipeline_module
from sandbox_executor.budgets import MAX_REPLAN_ATTEMPTS
from sandbox_executor.flow import FlowContext, FlowStage, PipelineEngine, StageResult, StageStatus
from sandbox_executor.flow.stages.plan_amend import AMENDMENT_IN_PLACE_KEY, InPlaceAmendment

AMENDED_PLAN = "I-1-parent/P-2-agent-model/_"


class TestReplanLoopCheckpoints:
    @staticmethod
    def _engine_run(
        monkeypatch: pytest.MonkeyPatch,
        ctx: FlowContext,
        plans: list[StageResult | BaseException],
        executes: list[StageResult],
    ) -> tuple[dict[str, StageResult], list[dict[str, Any]]]:
        plan_iter, exec_iter = iter(plans), iter(executes)
        saved: list[dict[str, Any]] = []

        def plan(context: FlowContext) -> StageResult:
            result = next(plan_iter)
            if isinstance(result, BaseException):
                raise result
            if result.status == StageStatus.SUCCESS:
                context.plan_branch = f"I-1-parent/P-{len(saved)}-agent-model/_"
            return result

        def snapshot(context: FlowContext, filepath: str | None = None) -> str:
            saved.append(json.loads(json.dumps(context.to_dict())))
            return filepath or "checkpoint.json"

        intent = StageResult(stage=FlowStage.INTENT, status=StageStatus.SUCCESS)
        halted_review = StageResult(
            stage=FlowStage.REVIEW, status=StageStatus.HALTED_FOR_HUMAN, payload={"halted_for_human": True}
        )
        monkeypatch.setattr(pipeline_module, "run_intent_stage", lambda _c: intent)
        monkeypatch.setattr(pipeline_module, "run_plan_stage", plan)
        monkeypatch.setattr(pipeline_module, "run_execute_stage", lambda _c: next(exec_iter))
        monkeypatch.setattr(pipeline_module, "save_checkpoint", snapshot)
        monkeypatch.setattr(pipeline_module, "run_review_stage", lambda _c: halted_review)
        results = PipelineEngine(ctx).run()
        return results, saved

    @staticmethod
    def _over_budget() -> StageResult:
        return StageResult(
            stage=FlowStage.EXECUTE,
            status=StageStatus.FAILED,
            error="Execute stage failed: over budget",
            payload={"over_budget": True, "entropy": 12.6, "entropy_budget": 5.0},
        )

    def test_replan_checkpoints_the_failed_replan(self, monkeypatch: pytest.MonkeyPatch):
        ctx = FlowContext(token_reduce=False, intent_data={"slug": "parent"}, skip_calibrate=True)
        ok = StageResult(stage=FlowStage.PLAN, status=StageStatus.SUCCESS)
        no_plan = StageResult(stage=FlowStage.PLAN, status=StageStatus.FAILED, error="Plan stage failed: no plan")

        _results, saved = self._engine_run(monkeypatch, ctx, [ok, no_plan], [self._over_budget()])

        last = saved[-1]
        assert last["replan_attempts"] == 1
        assert last["plan_branch"] is None
        assert last["stage_results"]["plan"]["status"] == "failed"
        assert sum("Entering stage: PLAN" in line for line in ctx.logs) == 2

    def test_replan_checkpoints_the_new_execute_result(self, monkeypatch: pytest.MonkeyPatch):
        ctx = FlowContext(token_reduce=False, intent_data={"slug": "parent"}, skip_calibrate=True)
        ok = StageResult(stage=FlowStage.PLAN, status=StageStatus.SUCCESS)
        other = StageResult(stage=FlowStage.EXECUTE, status=StageStatus.FAILED, error="Execute stage failed: push")

        _results, saved = self._engine_run(monkeypatch, ctx, [ok, ok], [self._over_budget(), other])

        last = saved[-1]
        assert last["replan_attempts"] == 1
        assert last["stage_results"]["execute"]["error"] == "Execute stage failed: push"
        assert last["plan_branch"] == ctx.plan_branch is not None
        assert sum("Entering stage: EXECUTE" in line for line in ctx.logs) == 2

    def test_exhausted_replans_checkpoint_the_final_error(self, monkeypatch: pytest.MonkeyPatch):
        ctx = FlowContext(token_reduce=False, intent_data={"slug": "parent"}, skip_calibrate=True)
        ok = StageResult(stage=FlowStage.PLAN, status=StageStatus.SUCCESS)
        attempts = MAX_REPLAN_ATTEMPTS + 1

        results, saved = self._engine_run(
            monkeypatch, ctx, [ok] * attempts, [self._over_budget() for _ in range(attempts)]
        )

        error = results["execute"].error
        assert error == (
            f"Execute stage failed: plan entropy 12.6 exceeds the entropy budget 5 after {MAX_REPLAN_ATTEMPTS} "
            "re-plan attempts and the plan lists no sub-intent list."
        )
        assert saved[-1]["stage_results"]["execute"]["error"] == error
        assert saved[-1]["stage_results"]["execute"]["payload"]["replan_attempts"] == MAX_REPLAN_ATTEMPTS
        assert any(line.endswith("] " + error) for line in ctx.logs)

    def test_decomposed_parent_runs_review_and_calibration_like_an_executed_plan(self, monkeypatch: pytest.MonkeyPatch):
        ctx = FlowContext(token_reduce=False, intent_data={"slug": "parent"}, skip_calibrate=True)
        ok = StageResult(stage=FlowStage.PLAN, status=StageStatus.SUCCESS)
        decomposed = StageResult(
            stage=FlowStage.EXECUTE, status=StageStatus.SUCCESS, payload={"decomposed": True, "integrated": True}
        )

        results, saved = self._engine_run(monkeypatch, ctx, [ok], [decomposed])

        assert results["review"].status == StageStatus.HALTED_FOR_HUMAN
        assert results["calibrate"].payload == {"skipped_by_flag": True}
        assert saved[-1]["stage_results"]["calibrate"]["payload"] == {"skipped_by_flag": True}
        assert not any("the plan was decomposed into child pipelines" in line for line in ctx.logs)

    def test_undecomposed_success_runs_review_and_calibration_normally(self, monkeypatch: pytest.MonkeyPatch):
        ctx = FlowContext(token_reduce=False, intent_data={"slug": "parent"}, skip_calibrate=True)
        ok = StageResult(stage=FlowStage.PLAN, status=StageStatus.SUCCESS)
        plain = StageResult(stage=FlowStage.EXECUTE, status=StageStatus.SUCCESS, payload={"execution_id": "E-1"})

        results, _saved = self._engine_run(monkeypatch, ctx, [ok], [plain])

        assert results["review"].status == StageStatus.HALTED_FOR_HUMAN
        assert results["calibrate"].payload == {"skipped_by_flag": True}

    def test_replan_feedback_is_removed_when_the_replan_stage_is_interrupted(self, monkeypatch: pytest.MonkeyPatch):
        ctx = FlowContext(token_reduce=False, intent_data={"slug": "parent"}, skip_calibrate=True)
        ok = StageResult(stage=FlowStage.PLAN, status=StageStatus.SUCCESS)

        with pytest.raises(KeyboardInterrupt):
            self._engine_run(monkeypatch, ctx, [ok, KeyboardInterrupt()], [self._over_budget()])

        assert ctx.replan_attempts == 1
        assert "replan_feedback" not in ctx.intent_data

    def test_the_replan_loop_never_checkpoints_the_amendment_flag(self, monkeypatch: pytest.MonkeyPatch):
        ctx = FlowContext(token_reduce=False, intent_data={"slug": "parent"}, skip_calibrate=True)
        ctx.intent_amended = True
        ok = StageResult(stage=FlowStage.PLAN, status=StageStatus.SUCCESS)
        other = StageResult(stage=FlowStage.EXECUTE, status=StageStatus.FAILED, error="Execute stage failed: push")

        _results, saved = self._engine_run(monkeypatch, ctx, [ok, ok], [self._over_budget(), other])

        assert ctx.intent_amended is True
        assert all("intent_amended" not in snapshot for snapshot in saved)

    def test_a_replan_stage_that_does_not_succeed_ends_the_run_without_executing(self, monkeypatch: pytest.MonkeyPatch):
        ctx = FlowContext(token_reduce=False, intent_data={"slug": "parent"}, skip_calibrate=True)
        ok = StageResult(stage=FlowStage.PLAN, status=StageStatus.SUCCESS)
        skipped = StageResult(stage=FlowStage.PLAN, status=StageStatus.SKIPPED)

        self._engine_run(monkeypatch, ctx, [ok, skipped], [self._over_budget()])

        assert sum("Entering stage: EXECUTE" in line for line in ctx.logs) == 1


def test_in_place_amended_replan_keeps_the_recorded_plan_branch(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    recorded = InPlaceAmendment(("goal",), AMENDED_PLAN, 1).as_metadata()
    ctx = FlowContext(
        token_reduce=False,
        target_worktree=str(tmp_path),
        intent_data={"slug": "parent", AMENDMENT_IN_PLACE_KEY: recorded},
        skip_calibrate=True,
    )
    ctx.intent_branch, ctx.plan_branch = "I-1-parent/_", AMENDED_PLAN
    planned_on: list[tuple[str | None, bool]] = []
    saved: list[dict[str, Any]] = []
    executes = iter([TestReplanLoopCheckpoints._over_budget(), StageResult(FlowStage.EXECUTE, StageStatus.SUCCESS)])

    def plan(context: FlowContext) -> StageResult:
        planned_on.append((context.plan_branch, bool(context.intent_data.get("replan_feedback"))))
        return StageResult(stage=FlowStage.PLAN, status=StageStatus.SUCCESS)

    def snapshot(context: FlowContext, filepath: str | None = None) -> str:
        saved.append(json.loads(json.dumps(context.to_dict())))
        return filepath or "checkpoint.json"

    halted = StageResult(FlowStage.REVIEW, StageStatus.HALTED_FOR_HUMAN, payload={"halted_for_human": True})
    intent = StageResult(FlowStage.INTENT, StageStatus.SUCCESS)
    monkeypatch.setattr(pipeline_module, "run_intent_stage", lambda _c: intent)
    monkeypatch.setattr(pipeline_module, "run_plan_stage", plan)
    monkeypatch.setattr(pipeline_module, "run_execute_stage", lambda _c: next(executes))
    monkeypatch.setattr(pipeline_module, "save_checkpoint", snapshot)
    monkeypatch.setattr(pipeline_module, "run_review_stage", lambda _c: halted)
    monkeypatch.setattr("sandbox_executor.flow.pipeline_replan.at_turn_boundary", lambda *_args: None)

    PipelineEngine(ctx).run()

    assert planned_on == [(AMENDED_PLAN, False), (AMENDED_PLAN, True)]
    assert saved[-1]["plan_branch"] == AMENDED_PLAN
    assert saved[-1]["intent_data"][AMENDMENT_IN_PLACE_KEY]["plan_branch"] == AMENDED_PLAN
