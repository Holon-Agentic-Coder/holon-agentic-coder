from __future__ import annotations

from typing import Any

import pytest
from sandbox_executor.budgets import MAX_REPLAN_ATTEMPTS
from sandbox_executor.flow import FlowContext, FlowStage, PipelineEngine, StageResult, StageStatus, pipeline
from sandbox_executor.flow.admission_decision import AdmissionConflict, AdmissionDecision
from sandbox_executor.flow.stages import touch_set_guard, touch_set_widening
from sandbox_executor.flow.stages.touch_set_guard import (
    _TOUCH_SET_WIDENING_EXCLUDED,
    TOUCH_SET_VIOLATION,
    touch_set_violation_result,
)
from sandbox_executor.flow.stages.touch_set_widening import (
    _MAX_BOUNDED_COMPANION_FILES,
    _are_bounded_companions,
)
from sandbox_executor.module_budget_guard import MODULE_BUDGET_CHANGE_REFUSED, MODULE_BUDGET_CONFIG
from sandbox_executor.touch_set import TouchSet, TouchSetEntry

DECLARED_SRC = "apps/sandbox-executor/src/sandbox_executor/flow/stages/touch_set_guard.py"
COMPANION_SIBLING = "apps/sandbox-executor/src/sandbox_executor/flow/stages/touch_set_helper.py"
COMPANION_TEST_MIRROR = "apps/sandbox-executor/tests/flow/stages/test_touch_set_guard_extra.py"
UNRELATED_PATH = "apps/other-app/src/other_app/unrelated.py"
EXEC_BRANCH = "I-1-slug/P-1-a-b/E-1-a-b/_"
PLAN_BRANCH = "I-1-slug/P-1-a-b/_"
START_TIME = "2026-12-20T00:00:00Z"


def _make_context(scope: list[str], **intent_extra: Any) -> FlowContext:
    return FlowContext(
        token_reduce=False,
        plan_branch=PLAN_BRANCH,
        execution_branch=EXEC_BRANCH,
        skip_calibrate=True,
        intent_data={"slug": "slug", "scope": scope, **intent_extra},
    )


def _stub_no_refusal_write(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(touch_set_guard, "_append_superseding_execution_row", lambda *_args, **_kwargs: None)


def _run_pipeline(
    monkeypatch: pytest.MonkeyPatch,
    context: FlowContext,
    execute_results: list[StageResult],
) -> tuple[dict[str, StageResult], int, int]:
    plan_calls = 0
    execute_calls = 0
    results_iter = iter(execute_results)
    intent_result = StageResult(stage=FlowStage.INTENT, status=StageStatus.SUCCESS)

    def run_plan(ctx: FlowContext) -> StageResult:
        nonlocal plan_calls
        plan_calls += 1
        ctx.plan_branch = f"I-1-slug/P-{plan_calls}-a-b/_"
        return StageResult(stage=FlowStage.PLAN, status=StageStatus.SUCCESS)

    def run_execute(_ctx: FlowContext) -> StageResult:
        nonlocal execute_calls
        execute_calls += 1
        return next(results_iter)

    monkeypatch.setattr(pipeline, "run_intent_stage", lambda _c: intent_result)
    monkeypatch.setattr(pipeline, "run_plan_stage", run_plan)
    monkeypatch.setattr(pipeline, "run_execute_stage", run_execute)
    monkeypatch.setattr(pipeline, "save_checkpoint", lambda *_args, **_kwargs: "checkpoint.json")
    results = PipelineEngine(context).run()
    return results, plan_calls, execute_calls


@pytest.mark.parametrize("extra_path", [COMPANION_SIBLING, COMPANION_TEST_MIRROR])
def test_guard_preserves_passing_execution_with_bounded_companion(
    monkeypatch: pytest.MonkeyPatch, extra_path: str
) -> None:
    ctx = _make_context([DECLARED_SRC])
    seen_widened: list[TouchSet] = []

    def fake_readmit(_ctx: FlowContext, widened: TouchSet) -> AdmissionDecision:
        seen_widened.append(widened)
        return AdmissionDecision(admitted=True)

    monkeypatch.setattr(touch_set_widening, "_readmit_widened_touch_set", fake_readmit)
    base_payload: dict[str, Any] = {"execution_branch": EXEC_BRANCH, "status": "success"}
    summary_row = {"execution_id": "E-1", "test_pass_rate": 1.0}

    result = touch_set_violation_result(ctx, START_TIME, summary_row, [DECLARED_SRC, extra_path], base_payload)

    assert result is None
    assert len(seen_widened) == 1
    assert [entry.path for entry in seen_widened[0].entries] == [DECLARED_SRC, extra_path]
    assert base_payload["touch_set_widened"] is True
    assert base_payload["widened_touch_set_paths"] == [extra_path]
    assert base_payload["execution_branch"] == EXEC_BRANCH
    assert ctx.execution_branch == EXEC_BRANCH
    assert any(item.get("path") == extra_path for item in ctx.intent_data["scope_expansion"])


@pytest.mark.parametrize(
    "expansion_signal",
    [
        {"touch_set_expansion_requested": True},
        {"touch_set_expansion": [UNRELATED_PATH]},
    ],
)
def test_guard_preserves_passing_execution_with_explicit_expansion_request(
    monkeypatch: pytest.MonkeyPatch, expansion_signal: dict[str, Any]
) -> None:
    ctx = _make_context([DECLARED_SRC])
    seen_widened: list[TouchSet] = []

    def fake_readmit(_ctx: FlowContext, widened: TouchSet) -> AdmissionDecision:
        seen_widened.append(widened)
        return AdmissionDecision(admitted=True)

    monkeypatch.setattr(touch_set_widening, "_readmit_widened_touch_set", fake_readmit)
    base_payload: dict[str, Any] = {"execution_branch": EXEC_BRANCH, "status": "success"}
    summary_row = {"execution_id": "E-1", "test_pass_rate": 1.0, **expansion_signal}

    result = touch_set_violation_result(ctx, START_TIME, summary_row, [DECLARED_SRC, UNRELATED_PATH], base_payload)

    assert result is None
    assert len(seen_widened) == 1
    assert [entry.path for entry in seen_widened[0].entries] == [DECLARED_SRC, UNRELATED_PATH]
    assert base_payload["touch_set_widened"] is True
    assert base_payload["widened_touch_set_paths"] == [UNRELATED_PATH]
    assert ctx.execution_branch == EXEC_BRANCH


def test_pipeline_preserves_passing_execution_branch_without_rerunning_stage_2_or_3(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = _make_context([DECLARED_SRC])
    ctx.execution_branch = None
    seen_widened: list[TouchSet] = []

    def fake_readmit(_ctx: FlowContext, widened: TouchSet) -> AdmissionDecision:
        seen_widened.append(widened)
        return AdmissionDecision(admitted=True)

    monkeypatch.setattr(touch_set_widening, "_readmit_widened_touch_set", fake_readmit)
    violation = StageResult(
        stage=FlowStage.EXECUTE,
        status=StageStatus.FAILED,
        start_time=START_TIME,
        end_time=START_TIME,
        error="Execute stage failed: outside the touch set",
        payload={
            TOUCH_SET_VIOLATION: [COMPANION_SIBLING],
            "replan_requested": True,
            "failure_reason": TOUCH_SET_VIOLATION,
            "execution_branch": EXEC_BRANCH,
            "test_pass_rate": 1.0,
        },
    )

    results, plan_calls, execute_calls = _run_pipeline(monkeypatch, ctx, [violation])

    assert results["execute"].status == StageStatus.SUCCESS
    assert results["execute"].error is None
    assert results["execute"].payload["touch_set_widened"] is True
    assert results["execute"].payload["execution_branch_preserved"] is True
    assert results["execute"].payload["execution_branch"] == EXEC_BRANCH
    assert TOUCH_SET_VIOLATION not in results["execute"].payload
    assert ctx.execution_branch == EXEC_BRANCH
    assert ctx.replan_attempts == 0
    assert plan_calls == 1
    assert execute_calls == 1
    assert len(seen_widened) == 1
    assert [entry.path for entry in seen_widened[0].entries] == [DECLARED_SRC, COMPANION_SIBLING]


def test_guard_falls_back_to_replan_when_widened_admission_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    _stub_no_refusal_write(monkeypatch)
    ctx = _make_context([DECLARED_SRC])
    conflict = AdmissionConflict("pull request #9", (COMPANION_SIBLING,))
    monkeypatch.setattr(
        touch_set_widening,
        "_readmit_widened_touch_set",
        lambda _ctx, _widened: AdmissionDecision(admitted=False, conflicts=(conflict,)),
    )
    base_payload: dict[str, Any] = {"execution_branch": EXEC_BRANCH, "status": "success"}
    summary_row = {"execution_id": "E-1", "test_pass_rate": 1.0}

    result = touch_set_violation_result(ctx, START_TIME, summary_row, [DECLARED_SRC, COMPANION_SIBLING], base_payload)

    assert result is not None
    assert result.status == StageStatus.FAILED
    assert result.payload["replan_requested"] is True
    assert result.payload[TOUCH_SET_VIOLATION] == [COMPANION_SIBLING]
    assert "touch_set_widened" not in base_payload


def test_pipeline_falls_back_to_max_replan_attempts_when_admission_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    ctx = _make_context([DECLARED_SRC])
    conflict = AdmissionConflict("pull request #9", (COMPANION_SIBLING,))
    monkeypatch.setattr(
        touch_set_widening,
        "_readmit_widened_touch_set",
        lambda _ctx, _widened: AdmissionDecision(admitted=False, conflicts=(conflict,)),
    )
    violations = [
        StageResult(
            stage=FlowStage.EXECUTE,
            status=StageStatus.FAILED,
            error="Execute stage failed: outside the touch set",
            payload={
                TOUCH_SET_VIOLATION: [COMPANION_SIBLING],
                "replan_requested": True,
                "execution_branch": EXEC_BRANCH,
                "test_pass_rate": 1.0,
            },
        )
        for _ in range(MAX_REPLAN_ATTEMPTS + 1)
    ]

    results, plan_calls, execute_calls = _run_pipeline(monkeypatch, ctx, violations)

    assert results["execute"].status == StageStatus.FAILED
    assert ctx.replan_attempts == MAX_REPLAN_ATTEMPTS
    assert plan_calls == 1 + MAX_REPLAN_ATTEMPTS
    assert execute_calls == 1 + MAX_REPLAN_ATTEMPTS


def test_non_companion_without_explicit_request_keeps_replan_behaviour(monkeypatch: pytest.MonkeyPatch) -> None:
    _stub_no_refusal_write(monkeypatch)
    ctx = _make_context([DECLARED_SRC])
    readmit_calls = 0

    def fail_if_called(_ctx: FlowContext, _widened: TouchSet) -> AdmissionDecision:
        nonlocal readmit_calls
        readmit_calls += 1
        return AdmissionDecision(admitted=True)

    monkeypatch.setattr(touch_set_widening, "_readmit_widened_touch_set", fail_if_called)
    base_payload: dict[str, Any] = {"execution_branch": EXEC_BRANCH, "status": "success"}
    summary_row = {"execution_id": "E-1", "test_pass_rate": 1.0}

    result = touch_set_violation_result(ctx, START_TIME, summary_row, [DECLARED_SRC, UNRELATED_PATH], base_payload)

    assert result is not None
    assert result.status == StageStatus.FAILED
    assert result.payload["replan_requested"] is True
    assert readmit_calls == 0


@pytest.mark.parametrize("pass_rate", [None, 0.0, 0.99])
def test_non_passing_execution_does_not_preserve_bounded_companion(
    monkeypatch: pytest.MonkeyPatch, pass_rate: float | None
) -> None:
    _stub_no_refusal_write(monkeypatch)
    ctx = _make_context([DECLARED_SRC])
    readmit_calls = 0

    def fail_if_called(_ctx: FlowContext, _widened: TouchSet) -> AdmissionDecision:
        nonlocal readmit_calls
        readmit_calls += 1
        return AdmissionDecision(admitted=True)

    monkeypatch.setattr(touch_set_widening, "_readmit_widened_touch_set", fail_if_called)
    base_payload: dict[str, Any] = {"execution_branch": EXEC_BRANCH, "status": "success"}
    summary_row: dict[str, Any] = {"execution_id": "E-1", "test_pass_rate": pass_rate}

    result = touch_set_violation_result(ctx, START_TIME, summary_row, [DECLARED_SRC, COMPANION_SIBLING], base_payload)

    assert result is not None
    assert result.status == StageStatus.FAILED
    assert result.payload["replan_requested"] is True
    assert readmit_calls == 0


def test_excluded_paths_and_budget_config_still_refuse_on_passing_run(monkeypatch: pytest.MonkeyPatch) -> None:
    _stub_no_refusal_write(monkeypatch)
    readmit_calls = 0

    def fail_if_called(_ctx: FlowContext, _widened: TouchSet) -> AdmissionDecision:
        nonlocal readmit_calls
        readmit_calls += 1
        return AdmissionDecision(admitted=True)

    monkeypatch.setattr(touch_set_widening, "_readmit_widened_touch_set", fail_if_called)

    excluded_ctx = _make_context([DECLARED_SRC], out_of_scope=[COMPANION_SIBLING])
    summary_row = {"execution_id": "E-1", "test_pass_rate": 1.0, "touch_set_expansion_requested": True}
    excluded_result = touch_set_violation_result(
        excluded_ctx,
        START_TIME,
        summary_row,
        [DECLARED_SRC, COMPANION_SIBLING],
        {"execution_branch": EXEC_BRANCH, "status": "success"},
    )
    assert excluded_result is not None
    assert excluded_result.status == StageStatus.FAILED
    assert excluded_result.payload[_TOUCH_SET_WIDENING_EXCLUDED] == [COMPANION_SIBLING]

    budget_ctx = _make_context([DECLARED_SRC])
    budget_result = touch_set_violation_result(
        budget_ctx,
        START_TIME,
        summary_row,
        [DECLARED_SRC, MODULE_BUDGET_CONFIG],
        {"execution_branch": EXEC_BRANCH, "status": "success"},
    )
    assert budget_result is not None
    assert budget_result.status == StageStatus.FAILED
    assert budget_result.payload[MODULE_BUDGET_CHANGE_REFUSED] == [MODULE_BUDGET_CONFIG]
    assert readmit_calls == 0


def test_bounded_companion_allow_list_enforces_count_and_root_tests_boundary() -> None:
    declared = TouchSet((TouchSetEntry(DECLARED_SRC),))
    too_many = [
        f"apps/sandbox-executor/src/sandbox_executor/flow/stages/extra_{idx}.py"
        for idx in range(_MAX_BOUNDED_COMPANION_FILES + 1)
    ]
    assert not _are_bounded_companions(declared, too_many)

    top_level_test_declared = TouchSet((TouchSetEntry("apps/sandbox-executor/tests/test_top.py"),))
    assert not _are_bounded_companions(top_level_test_declared, ["apps/sandbox-executor/tests/test_other.py"])
