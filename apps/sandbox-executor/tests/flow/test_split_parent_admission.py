from __future__ import annotations

from typing import Any

import pytest
from sandbox_executor.decomposition_rule import DECISION_DECOMPOSED, DecompositionDecision
from sandbox_executor.flow import FlowContext, FlowStage, StageResult, StageStatus
from sandbox_executor.flow.stages.execute import ExecuteStage

EXECUTE = "sandbox_executor.flow.stages.execute"
PLAN = "I-1-test/_/P-1-test/_/_"


class _Recorder:
    def __init__(self, return_value: Any = None) -> None:
        self.return_value = return_value
        self.calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        self.calls.append((args, kwargs))
        return self.return_value


def _refusal() -> StageResult:
    return StageResult(
        stage=FlowStage.EXECUTE, status=StageStatus.FAILED, start_time="now", error="refused"
    )


@pytest.fixture
def ctx() -> FlowContext:
    return FlowContext(plan_branch=PLAN, intent_data={"slug": "x"})


@pytest.fixture(autouse=True)
def no_stage_conflicts(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(f"{EXECUTE}.at_stage_boundary", lambda *_a, **_kw: None)
    monkeypatch.setattr(f"{EXECUTE}._sub_intent_depth_error", lambda *_a, **_kw: None)


def test_split_plan_skips_parent_admission_but_still_refreshes(ctx, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        f"{EXECUTE}._plan_budget_decision",
        lambda *_a, **_kw: DecompositionDecision(DECISION_DECOMPOSED, sub_intents=[{"index": 1, "slug": "a"}]),
    )
    admission = _Recorder()
    refresh = _Recorder()
    monkeypatch.setattr(f"{EXECUTE}.admission_stage_failure", admission)
    monkeypatch.setattr(f"{EXECUTE}.plan_refresh_stage_failure", refresh)
    stage = ExecuteStage(ctx)
    assert stage.admit_and_refresh_plan() is None
    assert admission.calls == []
    assert len(refresh.calls) == 1


def test_non_split_plan_admits_and_its_refusal_propagates(ctx, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        f"{EXECUTE}._plan_budget_decision", lambda *_a, **_kw: DecompositionDecision("execute")
    )
    admission = _Recorder(_refusal())
    refresh = _Recorder()
    monkeypatch.setattr(f"{EXECUTE}.admission_stage_failure", admission)
    monkeypatch.setattr(f"{EXECUTE}.plan_refresh_stage_failure", refresh)
    result = ExecuteStage(ctx).admit_and_refresh_plan()
    assert result is admission.return_value
    assert len(admission.calls) == 1
    assert refresh.calls == []


def test_split_plan_refresh_refusal_still_fails_the_step(ctx, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        f"{EXECUTE}._plan_budget_decision",
        lambda *_a, **_kw: DecompositionDecision(DECISION_DECOMPOSED, sub_intents=[{"index": 1, "slug": "a"}]),
    )
    admission = _Recorder()
    refusal = _refusal()
    monkeypatch.setattr(f"{EXECUTE}.admission_stage_failure", admission)
    monkeypatch.setattr(f"{EXECUTE}.plan_refresh_stage_failure", _Recorder(refusal))
    result = ExecuteStage(ctx).admit_and_refresh_plan()
    assert result is refusal
    assert admission.calls == []