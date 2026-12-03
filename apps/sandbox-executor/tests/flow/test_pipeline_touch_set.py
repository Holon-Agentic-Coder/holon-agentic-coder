import json
import sys
from typing import Any

import pytest
from sandbox_executor import cli
from sandbox_executor.budgets import MAX_REPLAN_ATTEMPTS
from sandbox_executor.cli import main as cli_main
from sandbox_executor.flow import FlowContext, FlowStage, PipelineEngine, StageResult, StageStatus, pipeline


class TestAllowOverlapCLI:
    def test_cli_flow_allow_overlap_reaches_the_context(self, tmp_path, monkeypatch):
        intent_file = tmp_path / "intent.json"
        intent_file.write_text(json.dumps({"slug": "cli-test", "goal": "CLI flow test"}))
        monkeypatch.setenv("HOLON_AGENT", "antigravity-agent")
        monkeypatch.setenv("HOLON_MODEL", "gemini-3.8-flash-medium")
        contexts: list[FlowContext] = []

        def fake_pipeline(*, context: FlowContext, **_kwargs: Any) -> dict[str, str]:
            contexts.append(context)
            return {"status": "ok"}

        monkeypatch.setattr(cli, "run_flow_pipeline", fake_pipeline)
        monkeypatch.setattr(sys, "exit", lambda _code=0: None)
        for extra in ([], ["--allow-overlap"]):
            argv = ["holon", "flow", str(intent_file), "--dry-run", "--json", *extra]
            monkeypatch.setattr(sys, "argv", argv)
            cli_main()
        assert [ctx.allow_overlap for ctx in contexts] == [False, True]


class TestTouchSetViolationReturnsToStage2SharingReplanCounter:
    @staticmethod
    def _violation() -> StageResult:
        return StageResult(
            stage=FlowStage.EXECUTE,
            status=StageStatus.FAILED,
            error="Execute stage failed: outside the touch set",
            payload={"touch_set_violation": ["lib/extra.py"], "replan_requested": True},
        )

    @staticmethod
    def _run(
        monkeypatch: pytest.MonkeyPatch, execute_results: list[StageResult]
    ) -> tuple[FlowContext, dict[str, StageResult], list[Any]]:
        ctx = FlowContext(token_reduce=False, intent_data={"slug": "parent"}, skip_calibrate=True)
        feedback: list[Any] = []

        def plan(context: FlowContext) -> StageResult:
            feedback.append(context.intent_data.get("replan_feedback"))
            context.plan_branch = f"I-1-parent/P-{len(feedback)}-a-b/_"
            return StageResult(stage=FlowStage.PLAN, status=StageStatus.SUCCESS)

        results_iter = iter(execute_results)
        intent = StageResult(stage=FlowStage.INTENT, status=StageStatus.SUCCESS)
        monkeypatch.setattr(pipeline, "run_intent_stage", lambda _c: intent)
        monkeypatch.setattr(pipeline, "run_plan_stage", plan)
        monkeypatch.setattr(pipeline, "run_execute_stage", lambda _c: next(results_iter))
        monkeypatch.setattr(pipeline, "save_checkpoint", lambda *_args, **_kwargs: "checkpoint.json")
        results = PipelineEngine(ctx).run()
        return ctx, results, feedback

    def test_violation_returns_to_stage_2_once(self, monkeypatch: pytest.MonkeyPatch):
        ok = StageResult(stage=FlowStage.EXECUTE, status=StageStatus.SUCCESS)
        ctx, results, feedback = self._run(monkeypatch, [self._violation(), ok])
        assert results["execute"].status == StageStatus.SUCCESS
        assert ctx.replan_attempts == 1
        assert feedback[0] is None
        assert "I-1-parent/P-1-a-b/_" in feedback[1] and "lib/extra.py" in feedback[1]
        assert "widen the '## Touch Set' section" in feedback[1]
        assert "replan_feedback" not in ctx.intent_data

    def test_exhausted_violation_names_the_files(self, monkeypatch: pytest.MonkeyPatch):
        _ctx, results, feedback = self._run(monkeypatch, [self._violation() for _ in range(MAX_REPLAN_ATTEMPTS + 1)])
        execute = results["execute"]
        assert len(feedback) == 1 + MAX_REPLAN_ATTEMPTS
        assert execute.error == (
            "Execute stage failed: the execution changed files outside the plan's touch set (lib/extra.py) after "
            f"{MAX_REPLAN_ATTEMPTS} re-plan attempts."
        )
        assert execute.payload["replan_attempts"] == MAX_REPLAN_ATTEMPTS
