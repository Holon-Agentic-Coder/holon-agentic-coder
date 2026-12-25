from __future__ import annotations

import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Protocol

from sandbox_executor.flow.context import FlowContext, FlowStage, StageResult, StageStatus
from sandbox_executor.flow.telemetry import record_overhead_timing
from sandbox_executor.flow_limits import LIMIT_PARKED_EXIT_CODE, LIMIT_WAIT_MAX_SECONDS_ENV, active_flow_limits
from sandbox_executor.model_tiers import is_same_runner
from sandbox_executor.quota_park import PARKED_QUOTA, RECORD_TIME_FORMAT
from sandbox_executor.quota_park import PAYLOAD_KEY as QUOTA_PARK_KEY

LIMIT_WAIT_KEY = "limit_wait"
WAITING = "waiting"
BEYOND_WINDOW = "beyond_window"
NO_RESET_TIME = "no_reset_time"
REPEATED_RESET = "repeated_reset"
# why: a review park names a reviewer or resolver, not the flow runner, so only these stages restore the parked runner.
_FLOW_RUNNER_STAGES = frozenset({FlowStage.PLAN, FlowStage.EXECUTE})


@dataclass(frozen=True)
class LimitWaitDecision:
    kind: str
    seconds: float
    record: Mapping[str, Any]


@dataclass(frozen=True)
class LimitClock:
    now: Callable[[], datetime] = field(default=lambda: datetime.now(UTC))
    sleep: Callable[[float], None] = field(default=time.sleep)


class LimitWaitEngine(Protocol):
    context: FlowContext
    _resume_partial_pending: bool

    def _run_stage_once(self, stage: FlowStage) -> StageResult: ...

    def _record_stage(self, stage: FlowStage, result: StageResult) -> None: ...


def parked_quota_record(result: StageResult) -> dict[str, Any] | None:
    record = (result.payload or {}).get(QUOTA_PARK_KEY)
    if result.status != StageStatus.FAILED or not isinstance(record, dict):
        return None
    return record if record.get("status") == PARKED_QUOTA else None


def _resume_after(record: Mapping[str, Any]) -> datetime | None:
    stamp = record.get("resume_after")
    if not isinstance(stamp, str):
        return None
    try:
        return datetime.strptime(stamp, RECORD_TIME_FORMAT).replace(tzinfo=UTC)
    except ValueError:
        return None


def decide_limit_wait(record: Mapping[str, Any], now: datetime, max_wait_seconds: int) -> LimitWaitDecision:
    resume_after = _resume_after(record)
    if resume_after is None:
        return LimitWaitDecision(NO_RESET_TIME, 0.0, record)
    seconds = (resume_after - now).total_seconds()
    if seconds > max_wait_seconds:
        return LimitWaitDecision(BEYOND_WINDOW, seconds, record)
    return LimitWaitDecision(WAITING, max(0.0, seconds), record)


def check_repeated_reset(decision: LimitWaitDecision, waited_resets: set[str]) -> LimitWaitDecision:
    if decision.kind == WAITING and str(decision.record.get("resume_after")) in waited_resets:
        return LimitWaitDecision(REPEATED_RESET, 0.0, decision.record)
    return decision


def _runner_label(record: Mapping[str, Any]) -> str:
    return f"{record.get('exhausted_agent')} / {record.get('exhausted_model')}"


def format_limit_halt_line(stage: FlowStage, decision: LimitWaitDecision, max_wait_seconds: int) -> str:
    runner = _runner_label(decision.record)
    resume = f"resume with holon flow --checkpoint <the flow checkpoint> --from-stage {stage.value}"
    if decision.kind == BEYOND_WINDOW:
        return (
            f"Usage limit: {runner} is out of quota on stage {stage.value}; the reset at "
            f"{decision.record.get('resume_after')} lies {decision.seconds:.0f}s away, beyond "
            f"{LIMIT_WAIT_MAX_SECONDS_ENV}={max_wait_seconds}; recording the marker and exiting with code "
            f"{LIMIT_PARKED_EXIT_CODE}. After the reset, {resume}."
        )
    if decision.kind == REPEATED_RESET:
        return (
            f"Usage limit: {runner} is still out of quota on stage {stage.value} after waiting until "
            f"{decision.record.get('resume_after')}; halting instead of waiting again. Later, {resume}."
        )
    unknown_zone = decision.record.get("unknown_zone")
    if unknown_zone:
        return (
            f"Usage limit: {runner} is out of quota on stage {stage.value} and named an unknown timezone "
            f"'{unknown_zone}' (no reset time could be read); halting. When the quota is back, {resume}."
        )
    return (
        f"Usage limit: {runner} is out of quota on stage {stage.value} and named no reset time; halting. "
        f"When the quota is back, {resume}."
    )


def build_limit_marker(decision: LimitWaitDecision, max_wait_seconds: int) -> dict[str, Any]:
    marker: dict[str, Any] = {"status": decision.kind, "resume_after": decision.record.get("resume_after")}
    if decision.kind == BEYOND_WINDOW:
        marker["max_wait_seconds"] = max_wait_seconds
    return marker


def _halt_on_limit(
    engine: LimitWaitEngine, stage: FlowStage, result: StageResult, decision: LimitWaitDecision, max_wait: int
) -> StageResult:
    result.payload = {**result.payload, LIMIT_WAIT_KEY: build_limit_marker(decision, max_wait)}
    engine._record_stage(stage, result)
    engine.context.log(format_limit_halt_line(stage, decision, max_wait))
    return result


def _restore_parked_runner(context: FlowContext, stage: FlowStage, agent: str, model: str) -> None:
    if stage in _FLOW_RUNNER_STAGES and agent and is_same_runner(agent, context.agent):
        context.model = model or context.model


def _wait_for_reset(
    engine: LimitWaitEngine, stage: FlowStage, result: StageResult, decision: LimitWaitDecision, clock: LimitClock
) -> None:
    record = decision.record
    agent, model = str(record.get("exhausted_agent") or ""), str(record.get("exhausted_model") or "")
    result.status = StageStatus.WAITING_FOR_LIMIT
    waiting = {"status": WAITING, "resume_after": record.get("resume_after"), "seconds": round(decision.seconds)}
    result.payload = {**result.payload, LIMIT_WAIT_KEY: {**waiting, "agent": agent, "model": model}}
    engine._record_stage(stage, result)
    engine.context.log(
        f"Usage limit: {agent} / {model} is out of quota on stage {stage.value}; waiting {decision.seconds:.0f}s "
        f"until {record.get('resume_after')} ({LIMIT_WAIT_MAX_SECONDS_ENV}="
        f"{active_flow_limits().limit_wait_max_seconds}), then resuming {stage.value} from the checkpoint on the "
        "same runner and model."
    )
    started = time.monotonic()
    try:
        clock.sleep(decision.seconds)
    finally:
        elapsed = time.monotonic() - started
        record_overhead_timing(engine.context, stage.value, "quota_wait", elapsed, detail=f"{agent}/{model}")
    _restore_parked_runner(engine.context, stage, agent, model)
    if stage == FlowStage.EXECUTE:
        engine._resume_partial_pending = True
    engine.context.log(f"Usage limit reset passed; resuming stage {stage.value} on {agent} / {model}.")


def run_stage_waiting_out_limits(engine: LimitWaitEngine, stage: FlowStage, clock: LimitClock) -> StageResult:
    waited_resets: set[str] = set()
    while True:
        result = engine._run_stage_once(stage)
        record = parked_quota_record(result)
        if record is None:
            engine._record_stage(stage, result)
            return result
        max_wait = active_flow_limits().limit_wait_max_seconds
        decision = check_repeated_reset(decide_limit_wait(record, clock.now(), max_wait), waited_resets)
        if decision.kind != WAITING:
            return _halt_on_limit(engine, stage, result, decision, max_wait)
        waited_resets.add(str(record.get("resume_after")))
        _wait_for_reset(engine, stage, result, decision, clock)


def limit_parked_exit_code(stage_results: Iterable[StageResult]) -> int | None:
    for result in stage_results:
        marker = (result.payload or {}).get(LIMIT_WAIT_KEY)
        if isinstance(marker, dict) and marker.get("status") == BEYOND_WINDOW:
            return LIMIT_PARKED_EXIT_CODE
    return None
