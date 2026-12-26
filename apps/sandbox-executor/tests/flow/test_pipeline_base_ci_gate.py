from __future__ import annotations

import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor import base_ci_gate
from sandbox_executor.base_ci_gate import BASE_CI_PENDING_ENV, BaseCiVerdict
from sandbox_executor.base_ci_red_wait import RED_WAIT_ENV
from sandbox_executor.budgets import (
    ENV_STAGE_BUDGET_SECONDS,
    Budgets,
    StageTimer,
    active_stage_timer,
    stage_budget_handdown_env,
)
from sandbox_executor.flow import FlowContext, FlowStage, PipelineEngine, StageResult, StageStatus, pipeline
from sandbox_executor.flow.child_progress import HELD, mark_held_if_base_ci_blocked
from sandbox_executor.flow.github import ci_head_checks
from sandbox_executor.flow.pipeline_base_ci import _exclude_base_ci_wait
from sandbox_executor.flow.stages import children as stage_children
from sandbox_executor.flow.stages import execute as execute_stage_module
from sandbox_executor.flow.stages import plan as plan_stage_module

from tests.test_base_ci_gate import (
    FAILED_CHECKS,
    GITHUB_ORIGIN,
    GREEN_CHECKS,
    HEAD,
    PENDING_CHECKS,
    PLAN_BRANCH,
    STARTING_HEAD,
    FakeBase,
)

BASE_CI_KEYS = {"branch", "head_sha", "verdict", "failing_checks", "pending_checks", "repairs_base"}
GREEN = BaseCiVerdict(branch="main", head_sha=HEAD, verdict="green")
RED = BaseCiVerdict(branch="main", head_sha=HEAD, verdict="failed", failing_checks=("unit",), proceed=False)
HANDLER_STAGES = (FlowStage.INTENT, FlowStage.REVIEW, FlowStage.CALIBRATE)
UNGATED_STAGES = (*HANDLER_STAGES, FlowStage.PLAN)
WAIT_KEY = "base_ci_wait_seconds"
WAIT_LINE = "of base CI wait on"


class StageRecorder:
    def __init__(self) -> None:
        self.ran: list[FlowStage] = []
        self.options: list[dict[str, Any]] = []
        self.during: dict[FlowStage, Callable[[], None]] = {}
        self.dispatch_status: dict[FlowStage, StageStatus] = {}

    def handler(self, stage: FlowStage, status: StageStatus) -> Callable[[Any], StageResult]:
        def run(_engine: Any) -> StageResult:
            self.ran.append(stage)
            return StageResult(stage=stage, status=status, payload={})

        return run

    def dispatcher(self, stage: FlowStage) -> Callable[..., StageResult]:
        def dispatch(_context: FlowContext, **options: Any) -> StageResult:
            self.ran.append(stage)
            self.options.append(options)
            if stage in self.during:
                self.during[stage]()
            return StageResult(stage=stage, status=self.dispatch_status.get(stage, StageStatus.SUCCESS), payload={})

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
    monkeypatch.setenv(RED_WAIT_ENV, "0")
    for stage in HANDLER_STAGES:
        status = StageStatus.FAILED if stage == FlowStage.REVIEW else StageStatus.SUCCESS
        monkeypatch.setitem(PipelineEngine.STAGE_HANDLERS, stage, recorder.handler(stage, status))
    monkeypatch.setattr(pipeline, "run_plan_stage", recorder.dispatcher(FlowStage.PLAN))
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
    from_stage: FlowStage = FlowStage.PLAN,
    **intent: Any,
) -> PipelineEngine:
    monkeypatch.setattr(pipeline, "check_base_ci", gate)
    context = FlowContext(target_worktree=str(worktree), intent_data=intent, dry_run=dry_run, token_reduce=False)
    return PipelineEngine(context, from_stage=from_stage)


def _seamed_gate(base: FakeBase) -> Callable[..., BaseCiVerdict]:
    return lambda context, **_adapter: base_ci_gate.check_base_ci(context, ci_head_checks, base.seams())


def _engine_on_the_base_clock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, base: FakeBase) -> PipelineEngine:
    engine = _engine(tmp_path, monkeypatch, _seamed_gate(base))
    engine.clock = lambda: base.now
    engine.budgets = Budgets()
    return engine


def _github_checkout(tmp_path: Path) -> Path:
    subprocess.run(["git", "init", "--quiet", str(tmp_path)], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "remote", "add", "origin", GITHUB_ORIGIN], check=True)
    return tmp_path


def test_red_base_runs_intent_and_plan_then_refuses_stage_3(
    tmp_path: Path, stages: StageRecorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = _engine(tmp_path, monkeypatch, _seamed_gate(FakeBase([FAILED_CHECKS])), from_stage=FlowStage.INTENT)
    results = engine.run()
    assert stages.ran == [FlowStage.INTENT, FlowStage.PLAN]
    assert results["plan"].status == StageStatus.SUCCESS
    assert results["execute"].status == StageStatus.FAILED
    assert set(results["execute"].payload["base_ci"]) == BASE_CI_KEYS
    assert results["execute"].payload["base_ci"]["failing_checks"] == ["unit"]
    assert results["execute"].error == "base main a1b2c3d is failed: unit"
    assert "review" not in results
    assert "Pipeline halted due to failure in stage 'execute'." in "\n".join(engine.context.logs)


def test_refused_execute_runs_the_planner_but_no_executor(
    tmp_path: Path, stages: StageRecorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate = GateRecorder(RED)
    engine = _engine(tmp_path, monkeypatch, gate)
    results = engine.run()
    assert stages.ran == [FlowStage.PLAN]
    assert results["execute"].status == StageStatus.FAILED
    assert results["execute"].payload["base_ci"]["verdict"] == "failed"
    assert len(gate.entered_lines) == 1
    assert "Entering stage: EXECUTE" in gate.entered_lines[0]
    assert engine.context.replan_attempts == 0


def test_green_base_runs_both_stages_and_logs_one_gate_line(
    tmp_path: Path, stages: StageRecorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = _engine(tmp_path, monkeypatch, _seamed_gate(FakeBase([GREEN_CHECKS])))
    engine.run()
    assert stages.ran == [FlowStage.PLAN, FlowStage.EXECUTE, FlowStage.REVIEW]
    gate_lines = [line for line in engine.context.logs if "Base CI gate: main a1b2c3d green; proceeding" in line]
    assert len(gate_lines) == 1


def test_resumed_execute_passes_resume_partial_through_the_gate(
    tmp_path: Path, stages: StageRecorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = _engine(tmp_path, monkeypatch, GateRecorder(GREEN))
    engine._resume_partial_pending = True
    engine._run_stage_once(FlowStage.EXECUTE)
    assert stages.options == [{"resume_partial": True}]


@pytest.mark.parametrize("stage", UNGATED_STAGES)
def test_the_gate_skips_every_stage_but_execute(
    tmp_path: Path, stages: StageRecorder, monkeypatch: pytest.MonkeyPatch, stage: FlowStage
) -> None:
    gate = GateRecorder(RED)
    _engine(tmp_path, monkeypatch, gate)._run_stage_once(stage)
    assert gate.entered_lines == []
    assert stages.ran == [stage]


def test_child_on_a_red_parent_plan_branch_plans_and_refuses_before_stage_3(
    tmp_path: Path, stages: StageRecorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    results = _engine(tmp_path, monkeypatch, _seamed_gate(FakeBase([FAILED_CHECKS])), target_branch=PLAN_BRANCH).run()
    assert stages.ran == [FlowStage.PLAN]
    assert results["execute"].payload["base_ci"]["branch"] == PLAN_BRANCH
    assert results["execute"].payload["base_ci"]["verdict"] == "failed"
    assert "unit" in str(results["execute"].error)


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
    assert stages.ran == [FlowStage.PLAN]
    assert results["execute"].payload["base_ci"]["verdict"] == "failed"
    assert results["execute"].payload["base_ci"]["failing_checks"] == ["unit"]


def test_repair_intent_proceeds_on_a_red_base(
    tmp_path: Path, stages: StageRecorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    _engine(tmp_path, monkeypatch, _seamed_gate(FakeBase([FAILED_CHECKS])), repairs_base=True).run()
    assert stages.ran[:2] == [FlowStage.PLAN, FlowStage.EXECUTE]


def test_repair_intent_refuses_an_unreadable_base(
    tmp_path: Path, stages: StageRecorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    results = _engine(tmp_path, monkeypatch, _seamed_gate(FakeBase([None])), repairs_base=True).run()
    assert stages.ran == [FlowStage.PLAN]
    assert results["execute"].payload["base_ci"] == {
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


def test_only_the_execute_runner_is_guarded() -> None:
    assert pipeline.run_plan_stage is plan_stage_module.run_plan_stage
    assert pipeline._dispatch_execute_stage is execute_stage_module.run_execute_stage
    assert pipeline.run_execute_stage is not execute_stage_module.run_execute_stage


def test_pending_base_plans_at_once_and_executes_after_it_turns_green(
    tmp_path: Path, stages: StageRecorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    base = FakeBase([PENDING_CHECKS, PENDING_CHECKS, GREEN_CHECKS])
    reads_and_sleeps: dict[FlowStage, tuple[int, int]] = {}
    for stage in (FlowStage.PLAN, FlowStage.EXECUTE):
        stages.during[stage] = lambda stage=stage: reads_and_sleeps.update(
            {stage: (len(base.probed), len(base.sleeps))}
        )
    engine = _engine(tmp_path, monkeypatch, _seamed_gate(base))
    results = engine.run()
    assert reads_and_sleeps == {FlowStage.PLAN: (0, 0), FlowStage.EXECUTE: (3, 2)}
    assert results["execute"].status == StageStatus.SUCCESS
    assert results["execute"].payload[WAIT_KEY] == 60.0
    assert "base_ci" not in results["execute"].payload
    assert WAIT_KEY not in results["plan"].payload
    wait_lines = [line for line in engine.context.logs if WAIT_LINE in line]
    assert len(wait_lines) == 1
    assert "Stage 3 excludes 60.0s of base CI wait on main." in wait_lines[0]


@pytest.mark.parametrize(
    ("answers", "expected_error_and_wait"),
    [
        ([PENDING_CHECKS, FAILED_CHECKS], ("base main a1b2c3d is failed: unit", 30.0)),
        ([PENDING_CHECKS], ("base main a1b2c3d is pending after 90 s: unit", 90.0)),
    ],
    ids=["turns-red", "past-the-limit"],
)
def test_pending_base_that_never_turns_green_refuses_stage_3_and_records_the_wait(
    tmp_path: Path,
    stages: StageRecorder,
    monkeypatch: pytest.MonkeyPatch,
    answers: list[list[dict[str, Any]] | None],
    expected_error_and_wait: tuple[str, float],
) -> None:
    monkeypatch.setenv(BASE_CI_PENDING_ENV, "90")
    results = _engine(tmp_path, monkeypatch, _seamed_gate(FakeBase(answers))).run()
    assert stages.ran == [FlowStage.PLAN]
    assert set(results["execute"].payload["base_ci"]) == BASE_CI_KEYS
    assert (results["execute"].error, results["execute"].payload[WAIT_KEY]) == expected_error_and_wait


def test_green_base_records_a_zero_wait_without_a_wait_line(
    tmp_path: Path, stages: StageRecorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = _engine(tmp_path, monkeypatch, _seamed_gate(FakeBase([GREEN_CHECKS])))
    results = engine.run()
    assert FlowStage.EXECUTE in stages.ran
    assert results["execute"].payload[WAIT_KEY] == 0.0
    assert not any(WAIT_LINE in line for line in engine.context.logs)


@pytest.mark.parametrize(
    ("checks", "expected_wait"), [(FAILED_CHECKS, 0.0), (PENDING_CHECKS, 90.0)], ids=["red", "stays-pending"]
)
def test_repair_intent_executes_and_records_its_wait(
    tmp_path: Path,
    stages: StageRecorder,
    monkeypatch: pytest.MonkeyPatch,
    checks: list[dict[str, Any]],
    expected_wait: float,
) -> None:
    monkeypatch.setenv(BASE_CI_PENDING_ENV, "90")
    results = _engine(tmp_path, monkeypatch, _seamed_gate(FakeBase([checks])), repairs_base=True).run()
    assert stages.ran[:2] == [FlowStage.PLAN, FlowStage.EXECUTE]
    assert results["execute"].payload[WAIT_KEY] == expected_wait
    assert "base_ci" not in results["execute"].payload


def test_plan_made_in_the_same_run_gets_the_starting_base_grace(
    tmp_path: Path, stages: StageRecorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(BASE_CI_PENDING_ENV, "90")
    base = FakeBase(
        [PENDING_CHECKS],
        starting_sha=STARTING_HEAD,
        answers_by_sha={HEAD: [PENDING_CHECKS], STARTING_HEAD: [GREEN_CHECKS]},
    )
    engine = _engine(tmp_path, monkeypatch, _seamed_gate(base))
    results = engine.run()
    assert stages.ran[:2] == [FlowStage.PLAN, FlowStage.EXECUTE]
    assert results["execute"].payload[WAIT_KEY] == 90.0
    assert any("proceeding because starting base 1122334 is green" in line for line in engine.context.logs)


def test_stage_3_elapsed_time_excludes_the_base_ci_wait(
    tmp_path: Path, stages: StageRecorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    base = FakeBase([PENDING_CHECKS, PENDING_CHECKS, GREEN_CHECKS])
    stages.during[FlowStage.EXECUTE] = lambda: setattr(base, "now", base.now + 30.0)
    results = _engine_on_the_base_clock(tmp_path, monkeypatch, base).run()
    assert base.now == 90.0
    assert results["execute"].elapsed_seconds == 30.0
    assert results["execute"].payload[WAIT_KEY] == 60.0


def test_executor_container_budget_is_the_same_with_and_without_a_wait(
    tmp_path: Path, stages: StageRecorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    handed_down: list[dict[str, str]] = []
    stages.during[FlowStage.EXECUTE] = lambda: handed_down.append(stage_budget_handdown_env())
    for answers in ([GREEN_CHECKS], [PENDING_CHECKS, PENDING_CHECKS, GREEN_CHECKS]):
        _engine_on_the_base_clock(tmp_path, monkeypatch, FakeBase(list(answers))).run()
    without_wait, with_wait = handed_down
    assert int(without_wait[ENV_STAGE_BUDGET_SECONDS]) > 0
    assert with_wait == without_wait


def test_stage_3_refusal_marks_the_child_as_held(
    tmp_path: Path, stages: StageRecorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    results = _engine(tmp_path, monkeypatch, _seamed_gate(FakeBase([FAILED_CHECKS])), target_branch=PLAN_BRANCH).run()
    entry: dict[str, Any] = {}
    mark_held_if_base_ci_blocked(entry, results)
    assert stages.ran == [FlowStage.PLAN]
    assert entry["status"] == HELD
    assert entry["base_ci"] == results["execute"].payload["base_ci"]
    assert entry["hold_reason"] == results["execute"].error


def test_executor_failure_after_a_wait_does_not_hold_the_child(
    tmp_path: Path, stages: StageRecorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    stages.dispatch_status[FlowStage.EXECUTE] = StageStatus.FAILED
    base = FakeBase([PENDING_CHECKS, GREEN_CHECKS])
    results = _engine(tmp_path, monkeypatch, _seamed_gate(base), target_branch=PLAN_BRANCH).run()
    entry: dict[str, Any] = {}
    mark_held_if_base_ci_blocked(entry, results)
    assert results["execute"].status == StageStatus.FAILED
    assert results["execute"].payload[WAIT_KEY] == 30.0
    assert entry == {}


def test_the_base_ci_wait_credit_adds_only_the_seconds_a_rate_limit_wait_inside_it_did_not_credit() -> None:
    now = [0.0]
    timer = StageTimer("execute", 600.0, clock=lambda: now[0])
    waited = BaseCiVerdict(branch="main", head_sha=HEAD, verdict="green", waited_seconds=300.0)
    with active_stage_timer(timer):
        now[0] = 20.0
        with timer.crediting_rate_limit_wait():
            now[0] = 120.0
        now[0] = 320.0
        _exclude_base_ci_wait(FlowContext(), waited)
        now[0] = 330.0

    assert timer.rate_limit_wait_seconds == 100.0
    assert timer.credited_seconds == 300.0
    assert timer.elapsed() == 30.0
