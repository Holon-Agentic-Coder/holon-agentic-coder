from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.flow import FlowContext, FlowStage, PipelineEngine, StageResult, StageStatus
from sandbox_executor.flow import pipeline as pipeline_module
from sandbox_executor.flow.checkpoint import load_checkpoint, save_checkpoint
from sandbox_executor.flow.dispatch_retry import _dispatch_with_transient_retry
from sandbox_executor.flow.limit_wait import (
    DEFAULT_LIMIT_WAIT_MAX_SECONDS,
    LIMIT_DEFERRED_EXIT_CODE,
    MAX_LIMIT_WAITS_PER_STAGE,
    LimitDecision,
    LimitWaiter,
    decide_limit_wait,
    flow_exit_code,
    limit_wait_max_seconds,
)
from sandbox_executor.flow_limits import FlowLimits, apply_flow_limits, current_flow_limits
from sandbox_executor.quota_park import PAYLOAD_KEY, ExhaustedRunner, QuotaStop, build_record
from sandbox_executor.quota_step_down import step_down_for_quota

from tests.flow.sleep_patch import _RecordingSleep, scoped_sleep_patch
from tests.flow.test_dispatch_transient_retry import _make_past_repo

AGENT = "claude-agent"
MODEL = "claude-opus-5-5"
STEPPED_MODEL = "claude-sonnet-4-6"
SLUG = "limit-wait"
NOW = datetime(2026, 12, 4, 9, 0, tzinfo=UTC)
NEAR_RESET = NOW + timedelta(minutes=10)
FAR_RESET = NOW + timedelta(hours=2)
PARKED_KEYS = {"status", "resume_after", "reset_at", "stage"}


@pytest.fixture(autouse=True)
def isolated_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("HOLON_LIMIT_WAIT_MAX_SECONDS", raising=False)
    return tmp_path


def _park(reset_at: datetime | None, model: str = MODEL) -> dict[str, Any]:
    return build_record("execute", ExhaustedRunner(AGENT, model), QuotaStop(reset_at), "2026-12-04T08:59:00Z")


def _parked_result(reset_at: datetime | None) -> StageResult:
    return StageResult(stage=FlowStage.EXECUTE, status=StageStatus.FAILED, payload={PAYLOAD_KEY: _park(reset_at)})


class _ExecuteStub:
    def __init__(self, results: list[StageResult], checkpoint: Path) -> None:
        self.results = results
        self.checkpoint = checkpoint
        self.calls: list[dict[str, Any]] = []

    def __call__(self, context: FlowContext, **options: Any) -> StageResult:
        saved = json.loads(self.checkpoint.read_text(encoding="utf-8")) if self.calls else {}
        self.calls.append({"agent": context.agent, "model": context.model, "options": options, "saved": saved})
        context.model = STEPPED_MODEL
        return self.results.pop(0) if len(self.results) > 1 else self.results[0]


def _engine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, results: list[StageResult]) -> tuple[Any, ...]:
    context = FlowContext(
        target_worktree=str(tmp_path),
        intent_data={"slug": SLUG, "target_branch": "main"},
        intent_branch=f"I-1-{SLUG}/_",
        plan_branch=f"I-1-{SLUG}/P-2-CLA-CO5.5/_",
        execution_branch=f"I-1-{SLUG}/P-2-CLA-CO5.5/E-3-CLA-CO5.5/_",
        dry_run=True,
        agent=AGENT,
        model=MODEL,
    )
    for stage in (FlowStage.INTENT, FlowStage.PLAN):
        context.stage_results[stage.value] = StageResult(stage=stage, status=StageStatus.SUCCESS)
    path = tmp_path / "checkpoint.json"
    save_checkpoint(context, str(path))
    stub = _ExecuteStub(results, path)
    monkeypatch.setattr(pipeline_module, "run_execute_stage", stub)
    monkeypatch.setattr(
        pipeline_module, "run_review_stage", lambda ctx: StageResult(stage=FlowStage.REVIEW, status=StageStatus.FAILED)
    )
    resumed = load_checkpoint(str(path)).context
    engine = PipelineEngine(resumed, from_stage="execute", checkpoint_path=str(path))
    sleep = _RecordingSleep()
    engine.limit_waiter = LimitWaiter(sleep=sleep, now=lambda: NOW)
    return engine, stub, sleep, path


def _slept(sleep: _RecordingSleep) -> list[float]:
    return [args[0] for args, _ in sleep.calls]


def _limit_wait(engine: PipelineEngine) -> dict[str, Any]:
    return engine.context.stage_results["execute"].payload["limit_wait"]


def test_park_record_resumes_one_minute_after_the_named_reset() -> None:
    park = _park(NEAR_RESET)
    assert park["status"] == "parked_quota"
    assert park["reset_at"] == "2026-12-04T09:10:00Z"
    assert park["resume_after"] == "2026-12-04T09:11:00Z"


@pytest.mark.parametrize(
    ("env", "expected"),
    [
        ({}, DEFAULT_LIMIT_WAIT_MAX_SECONDS),
        ({"HOLON_LIMIT_WAIT_MAX_SECONDS": "abc"}, 3600),
        ({"HOLON_LIMIT_WAIT_MAX_SECONDS": "-5"}, 3600),
        ({"HOLON_LIMIT_WAIT_MAX_SECONDS": "120"}, 120),
    ],
)
def test_wait_window_defaults_to_an_hour_and_ignores_invalid_values(env: dict[str, str], expected: int) -> None:
    assert DEFAULT_LIMIT_WAIT_MAX_SECONDS == 3600
    assert limit_wait_max_seconds(env) == expected


def test_decision_waits_defers_or_halts_by_the_named_reset() -> None:
    near = decide_limit_wait(_park(NEAR_RESET), NOW, 3600)
    assert (near.decision, near.wait_seconds) == (LimitDecision.WAIT, 660.0)
    assert decide_limit_wait(_park(FAR_RESET), NOW, 3600).decision is LimitDecision.DEFER
    assert decide_limit_wait(_park(None), NOW, 3600).decision is LimitDecision.HALT_NO_RESET


def test_named_reset_inside_the_window_is_waited_out_and_the_stage_resumes(tmp_path, monkeypatch) -> None:
    success = StageResult(stage=FlowStage.EXECUTE, status=StageStatus.SUCCESS)
    engine, stub, sleep, path = _engine(tmp_path, monkeypatch, [_parked_result(NEAR_RESET), success])

    engine.run()

    assert _slept(sleep) == [660.0]
    assert len(stub.calls) == 2
    assert (stub.calls[1]["agent"], stub.calls[1]["model"]) == (AGENT, MODEL)
    assert stub.calls[1]["options"] == {"resume_partial": True}
    waiting = stub.calls[1]["saved"]["context"]["stage_results"]["execute"]["payload"]["limit_wait"]
    assert waiting["status"] == "waiting"
    assert stub.calls[1]["saved"]["resume_after"] == "2026-12-04T09:11:00Z"
    assert any("waiting 660s until 2026-12-04T09:11:00Z" in line for line in engine.context.logs)
    assert engine.context.stage_results["execute"].status == StageStatus.SUCCESS
    assert _limit_wait(engine)["status"] == "resumed"
    assert PARKED_KEYS.isdisjoint(json.loads(path.read_text(encoding="utf-8")))


def test_named_reset_beyond_the_window_records_the_marker_and_defers(tmp_path, monkeypatch) -> None:
    engine, stub, sleep, path = _engine(tmp_path, monkeypatch, [_parked_result(FAR_RESET)])

    results = engine.run()

    sleep.assert_not_called()
    assert len(stub.calls) == 1
    assert _limit_wait(engine)["status"] == "deferred"
    assert flow_exit_code(results.values()) == LIMIT_DEFERRED_EXIT_CODE == 3
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert (saved["reset_at"], saved["resume_after"]) == ("2026-12-04T11:00:00Z", "2026-12-04T11:01:00Z")
    assert any(f"holon flow --checkpoint {path}" in line for line in engine.context.logs)
    assert "review" not in results


def test_quota_failure_without_a_named_reset_halts_with_a_report(tmp_path, monkeypatch) -> None:
    engine, stub, sleep, _ = _engine(tmp_path, monkeypatch, [_parked_result(None)])

    results = engine.run()

    sleep.assert_not_called()
    assert len(stub.calls) == 1
    assert _limit_wait(engine)["status"] == "no_reset"
    assert any("no named reset time; halting" in line for line in engine.context.logs)
    assert flow_exit_code(results.values()) == 1


def test_a_reset_that_keeps_moving_stops_after_the_wait_bound(tmp_path, monkeypatch) -> None:
    engine, stub, sleep, _ = _engine(tmp_path, monkeypatch, [_parked_result(NEAR_RESET)])

    results = engine.run()

    assert _slept(sleep) == [660.0] * MAX_LIMIT_WAITS_PER_STAGE
    assert len(stub.calls) == MAX_LIMIT_WAITS_PER_STAGE + 1
    assert any(f"after {MAX_LIMIT_WAITS_PER_STAGE} waits; halting" in line for line in engine.context.logs)
    assert _limit_wait(engine)["status"] == "persisted"
    assert flow_exit_code(results.values()) == 1


def test_a_reset_moved_beyond_the_window_after_a_wait_defers(tmp_path, monkeypatch) -> None:
    engine, stub, sleep, _ = _engine(tmp_path, monkeypatch, [_parked_result(NEAR_RESET), _parked_result(FAR_RESET)])

    results = engine.run()

    assert _slept(sleep) == [660.0]
    assert len(stub.calls) == 2
    assert _limit_wait(engine)["status"] == "deferred"
    assert flow_exit_code(results.values()) == LIMIT_DEFERRED_EXIT_CODE


def test_success_and_plain_failure_keep_their_exit_codes() -> None:
    success = StageResult(stage=FlowStage.EXECUTE, status=StageStatus.SUCCESS)
    failure = StageResult(stage=FlowStage.EXECUTE, status=StageStatus.FAILED)
    assert flow_exit_code([success]) == 0
    assert flow_exit_code([success, failure]) == 1


class _StepDownContext:
    def __init__(self) -> None:
        self.agent, self.model = AGENT, MODEL
        self.lines: list[str] = []

    def log(self, message: str) -> None:
        self.lines.append(message)


def test_quota_failure_steps_down_the_ladder_by_default() -> None:
    context = _StepDownContext()
    record = step_down_for_quota(context, ExhaustedRunner(AGENT, MODEL), QuotaStop(NEAR_RESET), now=NOW)
    assert record is not None
    assert context.model == STEPPED_MODEL


def test_no_fallback_stops_at_the_first_quota_failure() -> None:
    context = _StepDownContext()
    with apply_flow_limits(FlowLimits(no_fallback=True)):
        record = step_down_for_quota(context, ExhaustedRunner(AGENT, MODEL), QuotaStop(NEAR_RESET), now=NOW)
    assert record is None
    assert context.model == MODEL
    assert any("disabled by --no-fallback" in line for line in context.lines)
    assert current_flow_limits() == FlowLimits()


def _transient_tries(tmp_path: Path, limits: FlowLimits) -> tuple[int, list[str]]:
    repo = _make_past_repo(tmp_path / "repo")
    calls: list[int] = []
    lines: list[str] = []

    def dispatch() -> int:
        calls.append(125)
        return 125

    with apply_flow_limits(limits), scoped_sleep_patch("sandbox_executor.flow.dispatch_retry"):
        _dispatch_with_transient_retry(dispatch, "reviewer", str(tmp_path / "review.json"), str(repo), lines.append)
    return len(calls), lines


@pytest.mark.parametrize("retries", [0, 1, 4])
def test_transient_failure_retries_up_to_the_cap_then_halts(tmp_path: Path, retries: int) -> None:
    tries, lines = _transient_tries(tmp_path, FlowLimits(max_transient_retries=retries))
    assert tries == retries + 1
    assert f"Halting the stage at the --max-transient-retries cap of {retries}." in lines[-1]


def test_default_limits_keep_the_previous_three_tries(tmp_path: Path) -> None:
    tries, lines = _transient_tries(tmp_path, FlowLimits())
    assert tries == 3
    assert "on all 3 tries; giving up." in lines[-1]
