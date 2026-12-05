from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.base_ci_gate import BaseCiVerdict, check_base_ci
from sandbox_executor.flow import FlowContext, FlowStage, PipelineEngine, StageResult, StageStatus, pipeline
from sandbox_executor.flow.github import ci_head_checks

from tests.test_base_ci_gate import FAILED_CHECKS, GREEN_CHECKS, HEAD, PLAN_BRANCH, FakeBase

BASE_CI_KEYS = {"branch", "head_sha", "verdict", "failing_checks", "pending_checks", "repairs_base"}
GREEN = BaseCiVerdict(branch="main", head_sha=HEAD, verdict="green")
RED = BaseCiVerdict(branch="main", head_sha=HEAD, verdict="failed", failing_checks=("unit",), proceed=False)


class StageRecorder:
    def __init__(self) -> None:
        self.ran: list[FlowStage] = []

    def handler(self, stage: FlowStage, status: StageStatus = StageStatus.SUCCESS) -> Callable[[Any], StageResult]:
        def run(_engine: Any) -> StageResult:
            self.ran.append(stage)
            return StageResult(stage=stage, status=status, payload={})

        return run


class GateRecorder:
    def __init__(self, *verdicts: BaseCiVerdict) -> None:
        self.verdicts = list(verdicts)
        self.entered_lines: list[str] = []

    def __call__(self, context: FlowContext) -> BaseCiVerdict:
        self.entered_lines.append(context.logs[-1])
        return self.verdicts.pop(0) if len(self.verdicts) > 1 else self.verdicts[0]


@pytest.fixture
def stages(monkeypatch: pytest.MonkeyPatch) -> StageRecorder:
    recorder = StageRecorder()
    for stage in FlowStage:
        status = StageStatus.FAILED if stage == FlowStage.REVIEW else StageStatus.SUCCESS
        monkeypatch.setitem(PipelineEngine.STAGE_HANDLERS, stage, recorder.handler(stage, status))
    monkeypatch.setattr(pipeline, "pre_run_guard_error", lambda *_a: None)
    monkeypatch.setattr(pipeline, "_resume_context_error", lambda *_a: None)
    monkeypatch.setattr(pipeline, "at_flow_start", lambda *_a: None)
    monkeypatch.setattr(pipeline, "restore_starting_branch", lambda _context: None)
    monkeypatch.setattr(pipeline, "save_checkpoint", lambda *_a: "")
    monkeypatch.setattr(pipeline, "validate_stage_ledger", lambda *_a: None)
    return recorder


def _context(tmp_path: Path, dry_run: bool = False, **intent: Any) -> FlowContext:
    return FlowContext(target_worktree=str(tmp_path), intent_data=dict(intent), dry_run=dry_run, token_reduce=False)


def _engine(context: FlowContext, gate: Callable[[FlowContext], BaseCiVerdict]) -> PipelineEngine:
    engine = PipelineEngine(context, from_stage=FlowStage.PLAN)
    engine.base_ci_gate = gate
    return engine


def _seamed_gate(base: FakeBase) -> Callable[[FlowContext], BaseCiVerdict]:
    return lambda context, **_adapter: check_base_ci(context, ci_head_checks, base.seams())


def test_refused_plan_dispatches_no_planner_and_halts(tmp_path: Path, stages: StageRecorder) -> None:
    context = _context(tmp_path)
    results = _engine(context, GateRecorder(RED)).run()
    assert stages.ran == []
    assert results["plan"].status == StageStatus.FAILED
    assert set(results["plan"].payload["base_ci"]) == BASE_CI_KEYS
    assert results["plan"].error == "base main a1b2c3d is failed: unit"
    assert "execute" not in results
    assert "Pipeline halted due to failure in stage 'plan'." in "\n".join(context.logs)


def test_refused_execute_runs_the_planner_but_no_executor(tmp_path: Path, stages: StageRecorder) -> None:
    context = _context(tmp_path)
    gate = GateRecorder(GREEN, RED)
    results = _engine(context, gate).run()
    assert stages.ran == [FlowStage.PLAN]
    assert results["execute"].status == StageStatus.FAILED
    assert results["execute"].payload["base_ci"]["verdict"] == "failed"
    assert "Entering stage: PLAN" in gate.entered_lines[0]
    assert "Entering stage: EXECUTE" in gate.entered_lines[1]
    assert context.replan_attempts == 0


def test_green_base_runs_both_stages_and_logs_one_gate_line_each(tmp_path: Path, stages: StageRecorder) -> None:
    context = _context(tmp_path)
    _engine(context, _seamed_gate(FakeBase([GREEN_CHECKS]))).run()
    assert stages.ran == [FlowStage.PLAN, FlowStage.EXECUTE, FlowStage.REVIEW]
    gate_lines = [line for line in context.logs if "Base CI gate: main a1b2c3d green; proceeding" in line]
    assert len(gate_lines) == 2


@pytest.mark.parametrize("stage", [FlowStage.INTENT, FlowStage.REVIEW, FlowStage.CALIBRATE])
def test_the_gate_skips_intent_review_and_calibrate(tmp_path: Path, stages: StageRecorder, stage: FlowStage) -> None:
    gate = GateRecorder(RED)
    _engine(_context(tmp_path), gate)._run_stage_once(stage)
    assert gate.entered_lines == []
    assert stages.ran == [stage]


def test_child_on_a_red_parent_plan_branch_refuses_before_stage_2(tmp_path: Path, stages: StageRecorder) -> None:
    context = _context(tmp_path, target_branch=PLAN_BRANCH)
    results = _engine(context, _seamed_gate(FakeBase([FAILED_CHECKS]))).run()
    assert stages.ran == []
    assert results["plan"].payload["base_ci"]["branch"] == PLAN_BRANCH


def test_child_on_a_parent_plan_branch_without_checks_proceeds(tmp_path: Path, stages: StageRecorder) -> None:
    context = _context(tmp_path, target_branch=PLAN_BRANCH)
    _engine(context, _seamed_gate(FakeBase([[]]))).run()
    assert stages.ran[:2] == [FlowStage.PLAN, FlowStage.EXECUTE]
    assert any("no CI recorded on base head; proceeding" in line for line in context.logs)


def test_child_pipeline_engines_use_the_module_gate(
    tmp_path: Path, stages: StageRecorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pipeline, "check_base_ci", _seamed_gate(FakeBase([FAILED_CHECKS])))
    results = pipeline._run_child_pipeline(_context(tmp_path, target_branch=PLAN_BRANCH), FlowStage.PLAN)
    assert stages.ran == []
    assert results["plan"].payload["base_ci"]["verdict"] == "failed"


def test_repair_intent_proceeds_on_a_red_base(tmp_path: Path, stages: StageRecorder) -> None:
    context = _context(tmp_path, repairs_base=True)
    _engine(context, _seamed_gate(FakeBase([FAILED_CHECKS]))).run()
    assert stages.ran[:2] == [FlowStage.PLAN, FlowStage.EXECUTE]


def test_repair_intent_refuses_an_unreadable_base(tmp_path: Path, stages: StageRecorder) -> None:
    results = _engine(_context(tmp_path, repairs_base=True), _seamed_gate(FakeBase([None]))).run()
    assert stages.ran == []
    assert results["plan"].payload["base_ci"] == {
        "branch": "main",
        "head_sha": HEAD,
        "verdict": "unreadable",
        "failing_checks": [],
        "pending_checks": [],
        "repairs_base": True,
    }


def test_dry_run_logs_a_red_base_and_proceeds(tmp_path: Path, stages: StageRecorder) -> None:
    context = _context(tmp_path, dry_run=True)
    _engine(context, _seamed_gate(FakeBase([FAILED_CHECKS]))).run()
    assert stages.ran[:2] == [FlowStage.PLAN, FlowStage.EXECUTE]
    assert any("dry run; not refusing" in line for line in context.logs)


def test_hermetic_origin_proceeds_through_the_default_gate(tmp_path: Path, stages: StageRecorder) -> None:
    context = _context(tmp_path)
    PipelineEngine(context, from_stage=FlowStage.PLAN).run()
    assert stages.ran[:2] == [FlowStage.PLAN, FlowStage.EXECUTE]
    assert any("not a GitHub origin" in line for line in context.logs)
