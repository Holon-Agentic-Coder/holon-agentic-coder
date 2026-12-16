from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.flow import FlowContext, FlowStage, PipelineEngine, StageResult, StageStatus
from sandbox_executor.flow import pipeline as pipeline_module
from sandbox_executor.flow.limit_wait import (
    BEYOND_WINDOW,
    NO_RESET_TIME,
    WAITING,
    LimitClock,
    decide_limit_wait,
    limit_parked_exit_code,
    parked_quota_record,
    run_stage_waiting_out_limits,
)
from sandbox_executor.flow_limits import (
    DEFAULT_LIMIT_WAIT_MAX_SECONDS,
    DEFAULT_MAX_TRANSIENT_RETRIES,
    LIMIT_WAIT_MAX_SECONDS_ENV,
    FlowLimits,
    active_flow_limits,
    flow_limits_scope,
    limit_wait_max_seconds_from_env,
)
from sandbox_executor.quota_park import PAYLOAD_KEY, ExhaustedRunner, QuotaStop, build_record

AGENT = "claude-agent"
PARKED_MODEL = "claude-opus-5-5"
SLUG = "limit-wait"
NOW = datetime(2026, 12, 16, 22, 0, 0, tzinfo=UTC)
NEAR_RESET = NOW + timedelta(minutes=20)
NEAR_RESUME_SECONDS = 20 * 60 + 60


@pytest.fixture(autouse=True)
def isolated_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("HOME", str(tmp_path))
    return tmp_path


def _park_record(stage: str, reset_at: datetime | None) -> dict[str, Any]:
    return build_record(stage, ExhaustedRunner(AGENT, PARKED_MODEL), QuotaStop(reset_at), "2026-12-16T21:59:00Z")


def _parked(stage: FlowStage, reset_at: datetime | None) -> StageResult:
    return StageResult(
        stage=stage, status=StageStatus.FAILED, payload={PAYLOAD_KEY: _park_record(stage.value, reset_at)}
    )


def _context(worktree: Path) -> FlowContext:
    context = FlowContext(
        target_worktree=str(worktree),
        intent_data={"slug": SLUG, "target_branch": "main"},
        intent_branch=f"I-1-{SLUG}/_",
        plan_branch=f"I-1-{SLUG}/P-2-CLA-CO5.5/_",
        execution_branch=f"I-1-{SLUG}/P-2-CLA-CO5.5/E-3-CLA-CO5.5/_",
        dry_run=True,
        agent=AGENT,
        model="claude-sonnet-4-6",
    )
    context.stage_results["intent"] = StageResult(stage=FlowStage.INTENT, status=StageStatus.SUCCESS)
    return context


class _RecordingSleep:
    def __init__(self, checkpoint: Path) -> None:
        self.checkpoint = checkpoint
        self.seconds: list[float] = []
        self.checkpoints: list[dict[str, Any]] = []

    def __call__(self, seconds: float) -> None:
        self.seconds.append(seconds)
        self.checkpoints.append(json.loads(self.checkpoint.read_text(encoding="utf-8")))


class _ScriptedStage:
    def __init__(self, *results: StageResult) -> None:
        self.results = list(results)
        self.models: list[str | None] = []
        self.options: list[dict[str, Any]] = []

    def __call__(self, context: FlowContext, **options: Any) -> StageResult:
        self.models.append(context.model)
        self.options.append(options)
        return self.results.pop(0)


def _engine(context: FlowContext, checkpoint: Path, from_stage: str = "plan") -> tuple[PipelineEngine, _RecordingSleep]:
    engine = PipelineEngine(context, from_stage=from_stage, checkpoint_path=str(checkpoint))
    sleep = _RecordingSleep(checkpoint)
    engine.limit_clock = LimitClock(now=lambda: NOW, sleep=sleep)
    return engine, sleep


def _stop_at_execute(monkeypatch: pytest.MonkeyPatch) -> None:
    failed = StageResult(stage=FlowStage.EXECUTE, status=StageStatus.FAILED, error="stop here")
    monkeypatch.setattr(pipeline_module, "run_execute_stage", lambda context, **_options: failed)


def test_flow_limit_defaults_are_3600_seconds_and_3_retries() -> None:
    assert active_flow_limits() == FlowLimits(False, DEFAULT_MAX_TRANSIENT_RETRIES, DEFAULT_LIMIT_WAIT_MAX_SECONDS)
    assert (DEFAULT_LIMIT_WAIT_MAX_SECONDS, DEFAULT_MAX_TRANSIENT_RETRIES) == (3600, 3)
    assert limit_wait_max_seconds_from_env({}) == 3600


@pytest.mark.parametrize(("raw", "expected"), [("120", 120), ("0", 0), ("-5", 3600), ("soon", 3600)])
def test_limit_wait_window_reads_the_environment(raw: str, expected: int) -> None:
    assert limit_wait_max_seconds_from_env({LIMIT_WAIT_MAX_SECONDS_ENV: raw}) == expected


def test_park_record_resumes_one_minute_after_the_reset() -> None:
    record = _park_record("plan", NEAR_RESET)
    assert record["status"] == "parked_quota"
    assert record["reset_at"] == "2026-12-16T22:20:00Z"
    assert record["resume_after"] == "2026-12-16T22:21:00Z"


@pytest.mark.parametrize(
    ("reset_at", "kind", "seconds"),
    [
        (NEAR_RESET, WAITING, NEAR_RESUME_SECONDS),
        (NOW + timedelta(hours=2), BEYOND_WINDOW, 2 * 3600 + 60),
        (None, NO_RESET_TIME, 0.0),
        (NOW - timedelta(minutes=5), WAITING, 0.0),
    ],
)
def test_decision_table(reset_at: datetime | None, kind: str, seconds: float) -> None:
    decision = decide_limit_wait(_park_record("plan", reset_at), NOW, 3600)
    assert (decision.kind, decision.seconds) == (kind, seconds)


def test_only_a_failed_result_with_a_parked_record_is_parked() -> None:
    parked = _parked(FlowStage.PLAN, NEAR_RESET)
    assert parked_quota_record(parked) == parked.payload[PAYLOAD_KEY]
    succeeded = StageResult(stage=FlowStage.PLAN, status=StageStatus.SUCCESS, payload=dict(parked.payload))
    assert parked_quota_record(succeeded) is None
    assert parked_quota_record(StageResult(stage=FlowStage.PLAN, status=StageStatus.FAILED)) is None


def test_named_reset_inside_the_window_is_waited_out_and_the_stage_resumes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    context = _context(tmp_path)
    checkpoint = tmp_path / "checkpoint.json"
    plan = _ScriptedStage(
        _parked(FlowStage.PLAN, NEAR_RESET), StageResult(stage=FlowStage.PLAN, status=StageStatus.SUCCESS)
    )
    _stop_at_execute(monkeypatch)
    engine, sleep = _engine(context, checkpoint)

    def park_then_drift(ctx: FlowContext, **options: Any) -> StageResult:
        result = plan(ctx, **options)
        ctx.model = "claude-haiku-4-5"
        return result

    monkeypatch.setattr(pipeline_module, "run_plan_stage", park_then_drift)
    engine.run()

    assert sleep.seconds == [NEAR_RESUME_SECONDS]
    waiting = sleep.checkpoints[0]
    assert waiting["context"]["stage_results"]["plan"]["status"] == "waiting-for-limit"
    assert (waiting["status"], waiting["stage"], waiting["resume_after"]) == (
        "parked_quota",
        "plan",
        "2026-12-16T22:21:00Z",
    )
    limit_wait = waiting["context"]["stage_results"]["plan"]["payload"]["limit_wait"]
    assert limit_wait == {
        "status": "waiting",
        "resume_after": "2026-12-16T22:21:00Z",
        "seconds": NEAR_RESUME_SECONDS,
        "agent": AGENT,
        "model": PARKED_MODEL,
    }
    assert plan.models[1] == PARKED_MODEL
    assert any(
        f"Usage limit: {AGENT} / {PARKED_MODEL} is out of quota on stage plan; waiting 1260s" in line
        for line in context.logs
    )
    final = json.loads(checkpoint.read_text(encoding="utf-8"))
    assert {"status", "resume_after", "reset_at", "stage"}.isdisjoint(final)
    assert final["context"]["stage_results"]["plan"]["status"] == "success"
    assert limit_parked_exit_code(context.stage_results.values()) is None


def test_execute_resumes_its_partial_work_after_the_wait(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    context = _context(tmp_path)
    context.stage_results["plan"] = StageResult(stage=FlowStage.PLAN, status=StageStatus.SUCCESS)
    execute = _ScriptedStage(
        _parked(FlowStage.EXECUTE, NEAR_RESET), StageResult(stage=FlowStage.EXECUTE, status=StageStatus.FAILED)
    )
    monkeypatch.setattr(pipeline_module, "run_execute_stage", execute)
    engine, sleep = _engine(context, tmp_path / "checkpoint.json", from_stage="execute")

    engine.run()

    assert sleep.seconds == [NEAR_RESUME_SECONDS]
    assert execute.options == [{"resume_partial": True}, {"resume_partial": True}]
    assert execute.models[1] == PARKED_MODEL


def test_reset_beyond_the_window_records_the_marker_without_sleeping(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    context = _context(tmp_path)
    checkpoint = tmp_path / "checkpoint.json"
    monkeypatch.setattr(
        pipeline_module, "run_plan_stage", _ScriptedStage(_parked(FlowStage.PLAN, NOW + timedelta(hours=2)))
    )
    engine, sleep = _engine(context, checkpoint)

    with flow_limits_scope(FlowLimits(limit_wait_max_seconds=1800)):
        engine.run()

    assert sleep.seconds == []
    plan = json.loads(checkpoint.read_text(encoding="utf-8"))["context"]["stage_results"]["plan"]
    assert plan["status"] == "failed"
    assert plan["payload"]["limit_wait"] == {
        "status": "beyond_window",
        "resume_after": "2026-12-17T00:01:00Z",
        "max_wait_seconds": 1800,
    }
    assert limit_parked_exit_code(context.stage_results.values()) == 3
    assert any(
        "beyond HOLON_LIMIT_WAIT_MAX_SECONDS=1800" in line and "exiting with code 3" in line for line in context.logs
    )


def test_quota_failure_without_a_reset_halts_with_a_report(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    context = _context(tmp_path)
    monkeypatch.setattr(pipeline_module, "run_plan_stage", _ScriptedStage(_parked(FlowStage.PLAN, None)))
    engine, sleep = _engine(context, tmp_path / "checkpoint.json")

    engine.run()

    assert sleep.seconds == []
    assert context.stage_results["plan"].payload["limit_wait"] == {"status": "no_reset_time", "resume_after": None}
    assert limit_parked_exit_code(context.stage_results.values()) is None
    report = [line for line in context.logs if "named no reset time; halting" in line]
    assert len(report) == 1
    assert "--from-stage plan" in report[0]


def test_a_second_park_on_the_same_reset_halts_instead_of_waiting_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    context = _context(tmp_path)
    plan = _ScriptedStage(_parked(FlowStage.PLAN, NEAR_RESET), _parked(FlowStage.PLAN, NEAR_RESET))
    monkeypatch.setattr(pipeline_module, "run_plan_stage", plan)
    engine, sleep = _engine(context, tmp_path / "checkpoint.json")

    engine.run()

    assert sleep.seconds == [NEAR_RESUME_SECONDS]
    assert plan.results == []
    assert context.stage_results["plan"].payload["limit_wait"]["status"] == "repeated_reset"
    assert any("halting instead of waiting again" in line for line in context.logs)


class _FakeEngine:
    def __init__(self, context: FlowContext, *results: StageResult) -> None:
        self.context = context
        self._resume_partial_pending = False
        self.results = list(results)
        self.runners: list[tuple[str, str | None]] = []

    def _run_stage_once(self, stage: FlowStage) -> StageResult:
        self.runners.append((self.context.agent, self.context.model))
        return self.results.pop(0)

    def _record_stage(self, stage: FlowStage, result: StageResult) -> None:
        self.context.stage_results[stage.value] = result


def _parked_by(stage: FlowStage, agent: str) -> StageResult:
    record = build_record(
        stage.value, ExhaustedRunner(agent, PARKED_MODEL), QuotaStop(NEAR_RESET), "2026-12-16T21:59:00Z"
    )
    return StageResult(stage=stage, status=StageStatus.FAILED, payload={PAYLOAD_KEY: record})


@pytest.mark.parametrize("parked_agent", [AGENT, "codex-agent"])
def test_a_review_wait_keeps_the_flow_runner(tmp_path: Path, parked_agent: str) -> None:
    context = _context(tmp_path)
    engine = _FakeEngine(
        context,
        _parked_by(FlowStage.REVIEW, parked_agent),
        StageResult(stage=FlowStage.REVIEW, status=StageStatus.SUCCESS),
    )

    result = run_stage_waiting_out_limits(engine, FlowStage.REVIEW, LimitClock(now=lambda: NOW, sleep=lambda _s: None))

    assert result.status == StageStatus.SUCCESS
    assert engine.runners == [(AGENT, "claude-sonnet-4-6")] * 2
    assert (context.agent, context.model) == (AGENT, "claude-sonnet-4-6")


def test_a_plan_park_naming_another_runner_keeps_the_flow_runner(tmp_path: Path) -> None:
    context = _context(tmp_path)
    engine = _FakeEngine(
        context,
        _parked_by(FlowStage.PLAN, "codex-agent"),
        StageResult(stage=FlowStage.PLAN, status=StageStatus.SUCCESS),
    )

    run_stage_waiting_out_limits(engine, FlowStage.PLAN, LimitClock(now=lambda: NOW, sleep=lambda _s: None))

    assert (context.agent, context.model) == (AGENT, "claude-sonnet-4-6")
