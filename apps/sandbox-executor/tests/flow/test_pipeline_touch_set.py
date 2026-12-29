import argparse
import json
import sys
from typing import Any

import pytest
from sandbox_executor import cli
from sandbox_executor.budgets import MAX_REPLAN_ATTEMPTS
from sandbox_executor.cli import build_parser
from sandbox_executor.cli import main as cli_main
from sandbox_executor.cli.commands._flow_context import _update_flow_context
from sandbox_executor.flow import (
    FlowContext,
    FlowStage,
    PipelineEngine,
    StageResult,
    StageStatus,
    pipeline,
    pipeline_replan,
)
from sandbox_executor.launcher.coherence import FlowProxyChoice
from sandbox_executor.replan_touch_set import violated_files_in_feedback


class TestAllowOverlapCLI:
    def test_cli_flow_allow_overlap_reaches_the_context(self, tmp_path, monkeypatch):
        intent_file = tmp_path / "intent.json"
        intent_file.write_text(json.dumps({"slug": "cli-test", "goal": "CLI flow test"}))
        monkeypatch.setenv("HOLON_AGENT", "antigravity-agent")
        monkeypatch.setenv("HOLON_MODEL", "gemini-3.8-flash-medium")
        maintainer_token_file = tmp_path / "maintainer_auth"
        maintainer_token_file.write_text("maintainer-token-of-this-test\n", encoding="utf-8")
        monkeypatch.setenv("HOLON_MAINTAINER_AUTH", "maintainer-token-of-this-test")
        monkeypatch.setenv("HOLON_MAINTAINER_AUTH_FILE", str(maintainer_token_file))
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


class TestSupersedesCLI:
    def test_cli_flow_supersedes_reaches_the_context(self, tmp_path, monkeypatch, feature_worktree_cwd):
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
        for extra in ([], ["--supersedes", "9", "--supersedes", "7", "--supersedes", "7"]):
            argv = ["holon", "flow", str(intent_file), "--dry-run", "--json", *extra]
            monkeypatch.setattr(sys, "argv", argv)
            cli_main()
        assert [ctx.superseded_pull_requests for ctx in contexts] == [[], [7, 9]]

    @staticmethod
    def _resume_args(**supersedes: list[int]) -> argparse.Namespace:
        return argparse.Namespace(
            intent_file=None,
            max_review_iterations=None,
            ensemble_size=None,
            mitm_web=False,
            token_reduce=False,
            **supersedes,
        )

    def test_resume_adds_command_line_numbers_and_never_removes_them(self):
        context = FlowContext(token_reduce=False, superseded_pull_requests=[3, 7])
        no_proxy = FlowProxyChoice(spawn_sidecar=False, attach_running_proxy=False)
        _update_flow_context(context, self._resume_args(supersedes=[5, 7]), "agent", "model", no_proxy)
        assert context.superseded_pull_requests == [3, 5, 7]
        _update_flow_context(context, self._resume_args(), "agent", "model", no_proxy)
        assert context.superseded_pull_requests == [3, 5, 7]

    @pytest.mark.parametrize("value", ["0", "-4", "abc"])
    def test_non_positive_or_non_numeric_supersedes_is_rejected(self, value):
        with pytest.raises(SystemExit) as exited:
            build_parser().parse_args(["flow", "intent.md", "--supersedes", value])
        assert exited.value.code == 2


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
        assert "list them in the '## Touch Set' section of the new plan" in feedback[1]
        assert len(feedback) == 2
        assert "replan_feedback" not in ctx.intent_data

    @staticmethod
    def _excluded_change(**summary: Any) -> StageResult:
        return StageResult(
            stage=FlowStage.EXECUTE,
            status=StageStatus.FAILED,
            error="Execute stage failed: lib/extra.py matched the intent's reserved list; excluded by the intent",
            payload={
                "touch_set_widening_excluded": ["lib/extra.py"],
                "failure_reason": "touch_set_widening_excluded",
                **summary,
            },
        )

    def test_excluded_change_replans_with_do_the_work_without_it_feedback(self, monkeypatch: pytest.MonkeyPatch):
        ok = StageResult(stage=FlowStage.EXECUTE, status=StageStatus.SUCCESS)
        ctx, results, feedback = self._run(monkeypatch, [self._excluded_change(), ok])
        assert results["execute"].status == StageStatus.SUCCESS
        assert ctx.replan_attempts == 1 and len(feedback) == 2 and feedback[0] is None
        assert "I-1-parent/P-1-a-b/_" in feedback[1] and "lib/extra.py" in feedback[1]
        assert "excluded by the intent" in feedback[1]
        assert f"Re-plan attempt 1 of {MAX_REPLAN_ATTEMPTS}" in feedback[1]
        assert "Do not list them in the '## Touch Set' section of the new plan" in feedback[1]
        assert "have the executor do the work without changing them" in feedback[1]
        assert "scope expansion" not in feedback[1]
        assert violated_files_in_feedback(feedback[1]) == []
        assert "scope_expansion" not in ctx.intent_data and "replan_feedback" not in ctx.intent_data

    def test_exhausted_excluded_change_halts_naming_the_file(self, monkeypatch: pytest.MonkeyPatch):
        excluded = [self._excluded_change() for _ in range(MAX_REPLAN_ATTEMPTS + 1)]
        _ctx, results, feedback = self._run(monkeypatch, excluded)
        execute = results["execute"]
        assert len(feedback) == 1 + MAX_REPLAN_ATTEMPTS
        assert execute.error == (
            "Execute stage failed: the execution changed file(s) the intent excludes (lib/extra.py) after "
            f"{MAX_REPLAN_ATTEMPTS} re-plan attempts; the flow halts because the intent excludes the changed file(s)."
        )
        assert execute.payload["replan_attempts"] == MAX_REPLAN_ATTEMPTS

    def test_module_budget_refusal_still_halts_without_a_replan(self, monkeypatch: pytest.MonkeyPatch):
        budget_refusal = StageResult(
            stage=FlowStage.EXECUTE,
            status=StageStatus.FAILED,
            error="Execute stage failed: module budget change refused",
            payload={"failure_reason": "module_budget_change_refused"},
        )
        ctx, results, feedback = self._run(monkeypatch, [budget_refusal])
        assert results["execute"] is budget_refusal
        assert ctx.replan_attempts == 0
        assert feedback == [None]

    def test_passing_excluded_change_is_never_preserved(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr(
            pipeline_replan,
            "try_preserve_passing_widening",
            lambda *_args, **_kwargs: pytest.fail("an excluded change must never be preserved"),
        )
        ok = StageResult(stage=FlowStage.EXECUTE, status=StageStatus.SUCCESS)
        _ctx, results, _feedback = self._run(monkeypatch, [self._excluded_change(test_pass_rate=1.0), ok])
        assert results["execute"] is ok
        assert "execution_branch_preserved" not in results["execute"].payload

    def test_exhausted_violation_names_the_files(self, monkeypatch: pytest.MonkeyPatch):
        _ctx, results, feedback = self._run(monkeypatch, [self._violation() for _ in range(MAX_REPLAN_ATTEMPTS + 1)])
        execute = results["execute"]
        assert len(feedback) == 1 + MAX_REPLAN_ATTEMPTS
        assert execute.error == (
            "Execute stage failed: the execution changed files outside the plan's touch set (lib/extra.py) after "
            f"{MAX_REPLAN_ATTEMPTS} re-plan attempts."
        )
        assert execute.payload["replan_attempts"] == MAX_REPLAN_ATTEMPTS
