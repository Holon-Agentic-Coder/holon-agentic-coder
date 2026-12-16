from __future__ import annotations

import logging
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import TYPE_CHECKING, Any

from sandbox_executor.env_resolve import env_value
from sandbox_executor.flow.stage_status import _PIPELINE_STOP_STATUSES, StageStatus
from sandbox_executor.quota_park import PARKED_QUOTA, RECORD_TIME_FORMAT, RESUME_MARGIN
from sandbox_executor.quota_park import PAYLOAD_KEY as QUOTA_PARK_KEY

if TYPE_CHECKING:
    from sandbox_executor.flow.context import StageResult

logger = logging.getLogger(__name__)

LIMIT_WAIT_MAX_SECONDS_ENV = "HOLON_LIMIT_WAIT_MAX_SECONDS"
DEFAULT_LIMIT_WAIT_MAX_SECONDS = 3600
# why: an external scheduler reads 3 as "come back after the reset", unlike a failure's 1
LIMIT_DEFERRED_EXIT_CODE = 3
# why: a reset that moves later on every retry must not keep the flow sleeping forever
MAX_LIMIT_WAITS_PER_STAGE = 3
PAYLOAD_KEY = "limit_wait"


class LimitDecision(StrEnum):
    WAIT = "waiting"
    DEFER = "deferred"
    HALT_NO_RESET = "no_reset"


RESUMED = "resumed"
PERSISTED = "persisted"


@dataclass(frozen=True)
class LimitPlan:
    decision: LimitDecision
    wait_seconds: float = 0.0
    resume_after: datetime | None = None


def _utc_now() -> datetime:
    return datetime.now(UTC)


@dataclass
class LimitWaiter:
    sleep: Callable[[float], None] = field(default=time.sleep)
    now: Callable[[], datetime] = field(default=_utc_now)


def limit_wait_max_seconds(env: Mapping[str, str] | None = None) -> int:
    raw = env_value(LIMIT_WAIT_MAX_SECONDS_ENV, env=env)
    if raw is None:
        return DEFAULT_LIMIT_WAIT_MAX_SECONDS
    try:
        seconds = int(raw.strip())
    except ValueError:
        seconds = -1
    if seconds < 0:
        logger.warning(
            "%s=%r is not a non-negative number of seconds; keeping %d.",
            LIMIT_WAIT_MAX_SECONDS_ENV,
            raw,
            DEFAULT_LIMIT_WAIT_MAX_SECONDS,
        )
        return DEFAULT_LIMIT_WAIT_MAX_SECONDS
    return seconds


def _record_moment(stamp: object) -> datetime | None:
    if not isinstance(stamp, str) or not stamp:
        return None
    try:
        return datetime.strptime(stamp, RECORD_TIME_FORMAT).replace(tzinfo=UTC)
    except ValueError:
        return None


def decide_limit_wait(park: Mapping[str, Any], now: datetime, max_seconds: int) -> LimitPlan:
    reset_at = _record_moment(park.get("reset_at"))
    resume_after = _record_moment(park.get("resume_after"))
    if resume_after is None and reset_at is not None:
        resume_after = reset_at + RESUME_MARGIN
    if resume_after is None:
        return LimitPlan(LimitDecision.HALT_NO_RESET)
    reset_at = reset_at or resume_after - RESUME_MARGIN
    wait_seconds = max(0.0, (resume_after - now).total_seconds())
    within_window = reset_at - now <= timedelta(seconds=max_seconds)
    return LimitPlan(LimitDecision.WAIT if within_window else LimitDecision.DEFER, wait_seconds, resume_after)


def parked_quota_record(result: StageResult) -> dict[str, Any] | None:
    if result.status != StageStatus.FAILED:
        return None
    park = (result.payload or {}).get(QUOTA_PARK_KEY)
    if isinstance(park, dict) and park.get("status") == PARKED_QUOTA:
        return park
    return None


def limit_wait_record(plan: LimitPlan, park: Mapping[str, Any], status: str) -> dict[str, Any]:
    return {
        "status": status,
        "stage": park.get("stage"),
        "exhausted_agent": park.get("exhausted_agent"),
        "exhausted_model": park.get("exhausted_model"),
        "reset_at": park.get("reset_at"),
        "resume_after": plan.resume_after.strftime(RECORD_TIME_FORMAT) if plan.resume_after else None,
        "wait_seconds": round(plan.wait_seconds, 3),
        "recorded_at": _utc_now().strftime(RECORD_TIME_FORMAT),
    }


def record_limit_decision(
    result: StageResult, plan: LimitPlan, park: Mapping[str, Any], status: str | None = None
) -> None:
    record = limit_wait_record(plan, park, status or plan.decision.value)
    result.payload = {**result.payload, PAYLOAD_KEY: record}


def carry_limit_resumed(parked: StageResult, resumed: StageResult) -> None:
    if parked_quota_record(resumed) is not None:
        return
    if isinstance(record := parked.payload.get(PAYLOAD_KEY), dict):
        resumed.payload = {**resumed.payload, PAYLOAD_KEY: {**record, "status": RESUMED}}


def _runner(park: Mapping[str, Any]) -> str:
    return f"{park.get('exhausted_agent')} / {park.get('exhausted_model')}"


def wait_message(plan: LimitPlan, park: Mapping[str, Any]) -> str:
    return (
        f"Usage limit: {_runner(park)} resets at {park.get('reset_at')}; waiting {plan.wait_seconds:.0f}s until "
        f"{_resume_stamp(plan)}, then resuming stage {park.get('stage')} from the checkpoint."
    )


def resumed_message(park: Mapping[str, Any]) -> str:
    return f"Usage limit: the wait is over; resuming stage {park.get('stage')} on {_runner(park)}."


def deferred_message(park: Mapping[str, Any], max_seconds: int, checkpoint_path: str) -> str:
    return (
        f"Usage limit: {_runner(park)} resets at {park.get('reset_at')}, beyond the {max_seconds}s window "
        f"({LIMIT_WAIT_MAX_SECONDS_ENV}); deferring with exit code {LIMIT_DEFERRED_EXIT_CODE}. Resume after "
        f"{park.get('resume_after')} with: holon flow --checkpoint {checkpoint_path}"
    )


def no_reset_message(park: Mapping[str, Any]) -> str:
    return (
        f"Usage limit: {_runner(park)} quota exhausted with no named reset time; halting. "
        "Resume with --checkpoint once the quota is restored."
    )


def persisted_limit_message(stage: str, waits: int) -> str:
    return f"Usage limit: stage {stage} is still out of quota after {waits} waits; halting."


def limit_decision_message(plan: LimitPlan, park: Mapping[str, Any], max_seconds: int, checkpoint_path: str) -> str:
    if plan.decision is LimitDecision.WAIT:
        return wait_message(plan, park)
    if plan.decision is LimitDecision.DEFER:
        return deferred_message(park, max_seconds, checkpoint_path)
    return no_reset_message(park)


def _resume_stamp(plan: LimitPlan) -> str | None:
    return plan.resume_after.strftime(RECORD_TIME_FORMAT) if plan.resume_after else None


def _limit_wait_status(result: StageResult) -> object:
    record = (result.payload or {}).get(PAYLOAD_KEY)
    return record.get("status") if isinstance(record, dict) else None


def flow_exit_code(stage_results: Iterable[StageResult]) -> int:
    results = list(stage_results)
    if any(_limit_wait_status(result) == LimitDecision.DEFER.value for result in results):
        return LIMIT_DEFERRED_EXIT_CODE
    return 1 if any(result.status in _PIPELINE_STOP_STATUSES for result in results) else 0
