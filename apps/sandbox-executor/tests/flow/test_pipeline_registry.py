from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import sandbox_executor.flow.pipeline as pipeline_module
from sandbox_executor.flow.context import FlowContext, FlowStage, StageResult, StageStatus
from sandbox_executor.flow.pipeline import PipelineEngine


def _make_engine(tmp_path: Path, **context_kwargs: Any) -> PipelineEngine:
    ctx = FlowContext(repo_dir=str(tmp_path), intent_data={"slug": "registry-test"}, dry_run=True, **context_kwargs)
    return PipelineEngine(ctx)


def test_stage_handlers_match_canonical_stage_order() -> None:
    expected = [
        FlowStage.INTENT,
        FlowStage.PLAN,
        FlowStage.EXECUTE,
        FlowStage.REVIEW,
        FlowStage.CALIBRATE,
    ]
    assert list(PipelineEngine.STAGE_HANDLERS) == expected
    assert expected == PipelineEngine.STAGE_ORDER
    assert list(PipelineEngine.STAGE_HANDLERS) == PipelineEngine.STAGE_ORDER


@pytest.mark.parametrize(
    ("stage", "attr_name"),
    [
        (FlowStage.INTENT, "run_intent_stage"),
        (FlowStage.PLAN, "run_plan_stage"),
        (FlowStage.EXECUTE, "run_execute_stage"),
        (FlowStage.REVIEW, "run_review_stage"),
        (FlowStage.CALIBRATE, "run_calibrate_stage"),
    ],
)
def test_execute_stage_dispatches_and_honors_module_patches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stage: FlowStage, attr_name: str
) -> None:
    engine = _make_engine(tmp_path)
    expected = StageResult(stage=stage, status=StageStatus.SUCCESS, payload={"patched": stage.value})
    seen: list[FlowContext] = []

    def fake_stage(context: FlowContext) -> StageResult:
        seen.append(context)
        return expected

    monkeypatch.setattr(pipeline_module, attr_name, fake_stage)
    result = engine.execute_stage(stage)
    assert result is expected
    assert seen == [engine.context]


def test_execute_handler_resumes_partial_once_then_resets(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    engine = _make_engine(tmp_path)
    engine._resume_partial_pending = True
    first = StageResult(stage=FlowStage.EXECUTE, status=StageStatus.SUCCESS, payload={"call": 1})
    second = StageResult(stage=FlowStage.EXECUTE, status=StageStatus.SUCCESS, payload={"call": 2})
    outcomes = iter([first, second])
    calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    def fake_exec(*args: Any, **kwargs: Any) -> StageResult:
        calls.append((args, kwargs))
        return next(outcomes)

    monkeypatch.setattr(pipeline_module, "run_execute_stage", fake_exec)
    assert engine.execute_stage(FlowStage.EXECUTE) is first
    assert engine._resume_partial_pending is False
    assert engine.execute_stage(FlowStage.EXECUTE) is second
    assert calls[0] == ((engine.context,), {"resume_partial": True})
    assert calls[1] == ((engine.context,), {})


def test_execute_handler_delegates_to_resume_children_on_recorded_decomposition(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = _make_engine(tmp_path)
    previous = StageResult(stage=FlowStage.EXECUTE, status=StageStatus.SUCCESS, payload={"decomposed": True})
    engine.context.stage_results[FlowStage.EXECUTE.value] = previous
    resumed = StageResult(stage=FlowStage.EXECUTE, status=StageStatus.SUCCESS, payload={"resumed": True})
    has_calls: list[tuple[Any, ...]] = []
    resume_calls: list[tuple[Any, ...]] = []
    exec_calls: list[tuple[Any, ...]] = []

    def fake_has(*args: Any) -> bool:
        has_calls.append(args)
        return True

    def fake_resume(*args: Any) -> StageResult:
        resume_calls.append(args)
        return resumed

    def fake_exec(*args: Any, **_kwargs: Any) -> StageResult:
        exec_calls.append(args)
        return resumed

    monkeypatch.setattr(pipeline_module, "has_recorded_decomposition", fake_has)
    monkeypatch.setattr(pipeline_module, "resume_children", fake_resume)
    monkeypatch.setattr(pipeline_module, "run_execute_stage", fake_exec)
    result = engine.execute_stage(FlowStage.EXECUTE)
    assert result is resumed
    assert has_calls == [(previous, engine.context.plan_branch)]
    assert resume_calls == [(engine.context, previous)]
    assert exec_calls == []


def test_calibrate_handler_skips_when_flag_is_set(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    engine = _make_engine(tmp_path, skip_calibrate=True)
    cal_calls: list[tuple[Any, ...]] = []

    def fake_cal(*args: Any) -> StageResult:
        cal_calls.append(args)
        return StageResult(stage=FlowStage.CALIBRATE, status=StageStatus.SUCCESS)

    monkeypatch.setattr(pipeline_module, "run_calibrate_stage", fake_cal)
    result = engine.execute_stage(FlowStage.CALIBRATE)
    assert result.stage == FlowStage.CALIBRATE
    assert result.status == StageStatus.SKIPPED
    assert result.payload == {"skipped_by_flag": True}
    assert cal_calls == []


def test_overriding_stage_handlers_redirects_execute_stage(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    engine = _make_engine(tmp_path)
    custom = StageResult(stage=FlowStage.PLAN, status=StageStatus.SUCCESS, payload={"custom": True})
    seen: list[PipelineEngine] = []

    def fake_handler(target: PipelineEngine) -> StageResult:
        seen.append(target)
        return custom

    monkeypatch.setitem(PipelineEngine.STAGE_HANDLERS, FlowStage.PLAN, fake_handler)
    result = engine.execute_stage(FlowStage.PLAN)
    assert result is custom
    assert seen == [engine]


def test_execute_stage_returns_failed_for_unsupported_stage(tmp_path: Path) -> None:
    engine = _make_engine(tmp_path)
    unsupported: Any = "nonexistent_stage"
    result = engine.execute_stage(unsupported)
    assert result.status == StageStatus.FAILED
    assert "Unsupported stage" in (result.error or "")
