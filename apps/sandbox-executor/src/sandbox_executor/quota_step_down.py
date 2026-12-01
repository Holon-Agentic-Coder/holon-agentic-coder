from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any, Protocol

from sandbox_executor.model_tiers import is_same_runner, next_fallback_model
from sandbox_executor.preflight_cooldown import read_active_model_cooldown, record_model_cooldown
from sandbox_executor.quota_park import (
    RECORD_TIME_FORMAT,
    RENDERED_RESET_FORMAT,
    RESUME_MARGIN,
    ExhaustedRunner,
    QuotaStop,
    read_quota_stop,
)

PAYLOAD_KEY = "model_step_downs"


class StepDownTarget(Protocol):
    agent: str
    model: str

    def log(self, message: str) -> None: ...


def step_down_for_quota(
    context: StepDownTarget, exhausted: ExhaustedRunner, stop: QuotaStop, *, now: datetime | None = None
) -> dict[str, Any] | None:
    if not is_same_runner(exhausted.agent, context.agent):
        return None
    moment = now or datetime.now(UTC)
    _record_exhausted_model(exhausted, stop, moment)
    replacement = next_fallback_model(
        context.agent,
        exhausted.model,
        is_available=lambda rung: read_active_model_cooldown(context.agent, rung, now=moment.timestamp()) is None,
    )
    if replacement is None:
        return None
    record = _step_down_record(exhausted, stop, replacement, moment)
    context.model = replacement
    resume = f"resume after {record['resume_after']}" if record["resume_after"] else "no reset time was named"
    context.log(
        f"Quota step-down: {exhausted.agent} / {exhausted.model} is out of quota ({resume}); "
        f"continuing on {replacement}."
    )
    return record


def execution_step_down(context: StepDownTarget, summary_row: Mapping[str, Any] | None) -> dict[str, Any] | None:
    stop = read_quota_stop(summary_row.get("summary")) if summary_row is not None else None
    if summary_row is None or stop is None:
        return None
    runner = ExhaustedRunner(
        str(summary_row.get("agent") or context.agent), str(summary_row.get("model") or context.model)
    )
    return step_down_for_quota(context, runner, stop)


def _record_exhausted_model(exhausted: ExhaustedRunner, stop: QuotaStop, moment: datetime) -> None:
    seconds_to_reset = (stop.reset_at - moment).total_seconds() if stop.reset_at is not None else 0.0
    cause = f"quota (resets {stop.reset_at.strftime(RENDERED_RESET_FORMAT)})" if stop.reset_at else "quota"
    record_model_cooldown(
        exhausted.agent,
        exhausted.model,
        cause,
        now=moment.timestamp(),
        ttl_seconds=seconds_to_reset if seconds_to_reset > 0 else None,
    )


def _step_down_record(
    exhausted: ExhaustedRunner, stop: QuotaStop, replacement: str, moment: datetime
) -> dict[str, Any]:
    resume_after = stop.reset_at + RESUME_MARGIN if stop.reset_at is not None else None
    return {
        "exhausted_agent": exhausted.agent,
        "exhausted_model": exhausted.model,
        "reset_at": stop.reset_at.strftime(RECORD_TIME_FORMAT) if stop.reset_at is not None else None,
        "resume_after": resume_after.strftime(RECORD_TIME_FORMAT) if resume_after is not None else None,
        "replacement_model": replacement,
        "recorded_at": moment.strftime(RECORD_TIME_FORMAT),
    }
