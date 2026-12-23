from __future__ import annotations

import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor import base_ci_gate
from sandbox_executor.base_ci_gate import BaseCiVerdict
from sandbox_executor.flow import FlowContext, FlowStage, PipelineEngine, StageResult, StageStatus, pipeline
from sandbox_executor.flow.github import ci_head_checks
from sandbox_executor.flow.stages import children as stage_children
from sandbox_executor.flow.stages import execute as execute_stage_module
from sandbox_executor.flow.stages import plan as plan_stage_module

from tests.test_base_ci_gate import FAILED_CHECKS, GITHUB_ORIGIN, GREEN_CHECKS, HEAD, PLAN_BRANCH, FakeBase

BASE_CI_KEYS = {"branch", "head_sha", "verdict", "failing_checks", "pending_checks", "repairs_base"}
GREEN = BaseCiVerdict(branch="main", head_sha=HEAD, verdict="green")
RED = BaseCiVerdict(branch="main", head_sha=HEAD, verdict="failed", failing_checks=("unit",), proceed=False)
UNGATED_STAGES = (FlowStage.INTENT, FlowStage.REVIEW, FlowStage.CALIBRATE)


class StageRecorder:
    def __init__(self) -> None:
        self.ran: list[FlowStage] = []
        self.options: list[dict[str, Any]] = []

    def handler(self, stage: FlowStage, status: StageStatus) -> Callable[[Any], StageResult]:
        def run(_engine: Any) -> StageResult:
            self.ran.append(stage)
            return StageResult(stage=stage, status=status, payload={})

        return run

    def dispatcher(self, stage: FlowStage) -> Callable[..., StageResult]:
        def dispatch(_context: FlowContext, **options: Any) -> StageResult:
            self.ran.append(stage)
            self.options.append(options)
            return StageResult(stage=stage, status=StageStatus.SUCCESS, payload={})

        return dispatch


class GateRecorder:
    def __init__(self, *verdicts: BaseCiVerdict) -> None:
        self.verdicts = list(verdicts)
        self.entered_lines: list[str] = []

    def __call__(self, context: FlowContext, **_adapter: Any) -> BaseCiVerdict:
        self.entered_lines.append(context.logs[-1])
        return self.verdicts.pop(0) if len(self.verdicts) > 1 else self.verdicts[0]


@pytest.fixture
def stages(monkeypatch: pytest.MonkeyPatch) -> StageRecorder:
    recorder = StageRecorder()
    for stage in UNGATED_STAGES:
        status = StageStatus.FAILED if stage == FlowStage.REVIEW else StageStatus.SUCCESS
        monkeypatch.setitem(PipelineEngine.STAGE_HANDLERS, stage, recorder.handler(stage, status))
    monkeypatch.setattr(pipeline, "_dispatch_plan_stage", recorder.dispatcher(FlowStage.PLAN))
    monkeypatch.setattr(pipeline, "_dispatch_execute_stage", recorder.dispatcher(FlowStage.EXECUTE))
    monkeypatch.setattr(pipeline, "pre_run_guard_error", lambda *_a: None)
    monkeypatch.setattr(pipeline, "_resume_context_error", lambda *_a: None)
    monkeypatch.setattr(pipeline, "at_stage_boundary", lambda *_a: None)
    monkeypatch.setattr(pipeline, "restore_starting_branch", lambda _context: None)
    monkeypatch.setattr(pipeline, "save_checkpoint", lambda *_a: "")
    monkeypatch.setattr(pipeline, "validate_stage_ledger", lambda *_a: None)
    return recorder


def _engine(
    worktree: Path,
    monkeypatch: pytest.MonkeyPatch,
    gate: Callable[..., BaseCiVerdict],
    dry_run: bool = False,
    **intent: Any,
) -> PipelineEngine:
    monkeypatch.setattr(pipeline, "check_base_ci", gate)
    context = FlowContext(target_worktree=str(worktree), intent_data=intent, dry_run=dry_run, token_reduce=False)
    return PipelineEngine(context, from_stage=FlowStage.PLAN)


def _seamed_gate(base: FakeBase) -> Callable[..., BaseCiVerdict]:
    return lambda context, **_adapter: base_ci_gate.check_base_ci(context, ci_head_checks, base.seams())


def _github_checkout(tmp_path: Path) -> Path:
    subprocess.run(["git", "init", "--quiet", str(tmp_path)], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "remote", "add", "origin", GITHUB_ORIGIN], check=True)
    return tmp_path


def test_refused_plan_dispatches_no_planner_and_halts(
    tmp_path: Path, stages: StageRecorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = _engine(tmp_path, monkeypatch, GateRecorder(RED))
    results = engine.run()
    assert stages.ran == []
    assert results["plan"].status == StageStatus.FAILED
    assert set(results["plan"].payload["base_ci"]) == BASE_CI_KEYS
    assert results["plan"].error == "base main a1b2c3d is failed: unit"
    assert "execute" not in results
    assert "Pipeline halted due to failure in stage 'plan'." in "\n".join(engine.context.logs)


def test_refused_execute_runs_the_planner_but_no_executor(
    tmp_path: Path, stages: StageRecorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate = GateRecorder(GREEN, RED)
    engine = _engine(tmp_path, monkeypatch, gate)
    results = engine.run()
    assert stages.ran == [FlowStage.PLAN]
    assert results["execute"].status == StageStatus.FAILED
    assert results["execute"].payload["base_ci"]["verdict"] == "failed"
    assert "Entering stage: PLAN" in gate.entered_lines[0]
    assert "Entering stage: EXECUTE" in gate.entered_lines[1]
    assert engine.context.replan_attempts == 0


def test_green_base_runs_both_stages_and_logs_one_gate_line_each(
    tmp_path: Path, stages: StageRecorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = _engine(tmp_path, monkeypatch, _seamed_gate(FakeBase([GREEN_CHECKS])))
    engine.run()
    assert stages.ran == [FlowStage.PLAN, FlowStage.EXECUTE, FlowStage.REVIEW]
    gate_lines = [line for line in engine.context.logs if "Base CI gate: main a1b2c3d green; proceeding" in line]
    assert len(gate_lines) == 2


def test_resumed_execute_passes_resume_partial_through_the_gate(
    tmp_path: Path, stages: StageRecorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = _engine(tmp_path, monkeypatch, GateRecorder(GREEN))
    engine._resume_partial_pending = True
    engine._run_stage_once(FlowStage.EXECUTE)
    assert stages.options == [{"resume_partial": True}]


@pytest.mark.parametrize("stage", UNGATED_STAGES)
def test_the_gate_skips_intent_review_and_calibrate(
    tmp_path: Path, stages: StageRecorder, monkeypatch: pytest.MonkeyPatch, stage: FlowStage
) -> None:
    gate = GateRecorder(RED)
    _engine(tmp_path, monkeypatch, gate)._run_stage_once(stage)
    assert gate.entered_lines == []
    assert stages.ran == [stage]


def test_child_on_a_red_parent_plan_branch_refuses_before_stage_2(
    tmp_path: Path, stages: StageRecorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    results = _engine(tmp_path, monkeypatch, _seamed_gate(FakeBase([FAILED_CHECKS])), target_branch=PLAN_BRANCH).run()
    assert stages.ran == []
    assert results["plan"].payload["base_ci"]["branch"] == PLAN_BRANCH


def test_child_on_a_parent_plan_branch_without_checks_proceeds(
    tmp_path: Path, stages: StageRecorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = _engine(tmp_path, monkeypatch, _seamed_gate(FakeBase([[]])), target_branch=PLAN_BRANCH)
    engine.run()
    assert stages.ran[:2] == [FlowStage.PLAN, FlowStage.EXECUTE]
    assert any("no CI recorded on base head; proceeding" in line for line in engine.context.logs)


def test_child_pipeline_engines_go_through_the_gate(
    tmp_path: Path, stages: StageRecorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pipeline, "check_base_ci", _seamed_gate(FakeBase([FAILED_CHECKS])))
    context = FlowContext(target_worktree=str(tmp_path), intent_data={"target_branch": PLAN_BRANCH}, token_reduce=False)
    results = stage_children._resolve_child_pipeline_runner(None)(context, FlowStage.PLAN)
    assert stages.ran == []
    assert results["plan"].payload["base_ci"]["verdict"] == "failed"


def test_repair_intent_proceeds_on_a_red_base(
    tmp_path: Path, stages: StageRecorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    _engine(tmp_path, monkeypatch, _seamed_gate(FakeBase([FAILED_CHECKS])), repairs_base=True).run()
    assert stages.ran[:2] == [FlowStage.PLAN, FlowStage.EXECUTE]


def test_repair_intent_refuses_an_unreadable_base(
    tmp_path: Path, stages: StageRecorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    results = _engine(tmp_path, monkeypatch, _seamed_gate(FakeBase([None])), repairs_base=True).run()
    assert stages.ran == []
    assert results["plan"].payload["base_ci"] == {
        "branch": "main",
        "head_sha": HEAD,
        "verdict": "unreadable",
        "failing_checks": [],
        "pending_checks": [],
        "repairs_base": True,
    }


def test_dry_run_logs_a_red_base_and_proceeds(
    tmp_path: Path, stages: StageRecorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = _engine(tmp_path, monkeypatch, _seamed_gate(FakeBase([FAILED_CHECKS])), dry_run=True)
    engine.run()
    assert stages.ran[:2] == [FlowStage.PLAN, FlowStage.EXECUTE]
    assert any("dry run; not refusing" in line for line in engine.context.logs)


def test_hermetic_origin_proceeds_through_the_default_gate(tmp_path: Path, stages: StageRecorder) -> None:
    context = FlowContext(target_worktree=str(tmp_path), intent_data={}, token_reduce=False)
    PipelineEngine(context, from_stage=FlowStage.PLAN).run()
    assert stages.ran[:2] == [FlowStage.PLAN, FlowStage.EXECUTE]
    assert any("not a GitHub origin" in line for line in context.logs)


def test_replacing_the_stage_runners_replaces_their_gate(
    tmp_path: Path, stages: StageRecorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate = GateRecorder(RED)
    engine = _engine(_github_checkout(tmp_path), monkeypatch, gate)
    monkeypatch.setattr(pipeline, "run_plan_stage", stages.dispatcher(FlowStage.PLAN))
    monkeypatch.setattr(pipeline, "run_execute_stage", stages.dispatcher(FlowStage.EXECUTE))
    engine.run()
    assert gate.entered_lines == []
    assert stages.ran[:2] == [FlowStage.PLAN, FlowStage.EXECUTE]


def test_the_gated_names_dispatch_the_real_stage_runners() -> None:
    assert pipeline._dispatch_plan_stage is plan_stage_module.run_plan_stage
    assert pipeline._dispatch_execute_stage is execute_stage_module.run_execute_stage
    assert pipeline.run_plan_stage is not plan_stage_module.run_plan_stage
    assert pipeline.run_execute_stage is not execute_stage_module.run_execute_stage
