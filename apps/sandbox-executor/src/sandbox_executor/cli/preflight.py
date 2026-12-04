import logging
import sys
import time
from collections.abc import Callable
from datetime import UTC, datetime

from sandbox_executor import preflight_cooldown, preflight_outage
from sandbox_executor.agent_defaults import (
    Resolution,
    resolve_agent_runner,
    resolve_model,
)
from sandbox_executor.flow import FlowStage
from sandbox_executor.preflight import (
    PreflightResult,
    PreflightStatus,
    preflight_skipped_by_env,
    resolve_timeout,
    run_preflight_probe,
)
from sandbox_executor.quota_park import RECORD_TIME_FORMAT, RESUME_MARGIN
from sandbox_executor.review_failure import parse_reset_time

logger = logging.getLogger(__name__)


def resolve_runner_and_model(agent: str | None, model: str | None) -> tuple[Resolution, Resolution]:
    agent_res = resolve_agent_runner(agent)
    model_res = resolve_model(agent_res.value, model)
    return agent_res, model_res


# why: review resumptions still dispatch reviewer turns through the runner, so only calibration skips the probe.
_AGENT_FLOW_STAGES = tuple(s.value for s in FlowStage if s not in (FlowStage.CALIBRATE, FlowStage.COMPLETED))


def flow_dispatches_agent(from_stage: str | None) -> bool:
    if not from_stage:
        return True
    return str(from_stage).strip().lower() in _AGENT_FLOW_STAGES


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _quota_line(agent: str, model: str, reset_at: datetime | None) -> str:
    runner = f"Quota exhausted: agent {agent} model {model}"
    if reset_at is None:
        return f"{runner}; no reset time was named."
    reset_utc = reset_at.astimezone(UTC)
    resume_utc = reset_utc + RESUME_MARGIN
    return (
        f"{runner} resets at {reset_utc.strftime(RECORD_TIME_FORMAT)}; "
        f"resume after {resume_utc.strftime(RECORD_TIME_FORMAT)}."
    )


def _named_reset_from_cooldown(agent: str, model: str) -> datetime | None:
    # why: the marker's expires_at is a clamped TTL that falls back to a default, so it is never printed as a reset
    marker = preflight_cooldown.read_active_cooldown(agent) or preflight_cooldown.read_active_model_cooldown(
        agent, model
    )
    if marker is None:
        return None
    return parse_reset_time(marker.output_excerpt, datetime.fromtimestamp(marker.recorded_at, UTC))


def _named_reset_from_probe(result: PreflightResult) -> datetime | None:
    return parse_reset_time(result.output_excerpt, _utc_now())


def _print_preflight_failure(
    result: PreflightResult,
    *,
    gave_up: bool = False,
    outage_seconds: float = 0.0,
    quota_reset: datetime | None = None,
) -> None:
    print(result.format_report(), file=sys.stderr)
    if result.status is PreflightStatus.QUOTA_EXHAUSTED:
        print(_quota_line(result.agent, result.model, quota_reset), file=sys.stderr)
    if gave_up:
        print(preflight_outage.format_outage_duration(outage_seconds), file=sys.stderr)
    print(
        "Aborting before any branch, checkpoint or ledger write. Use --skip-preflight to bypass this check.",
        file=sys.stderr,
    )


def preflight_gate(
    agent: str,
    model: str,
    skip: bool = False,
    *,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> PreflightResult | None:
    # why: must run before any branch, checkpoint or ledger write.
    if skip or preflight_skipped_by_env():
        logger.info("Pre-flight probe skipped (--skip-preflight or HOLON_SKIP_PREFLIGHT).")
        return None
    if cooldown := preflight_cooldown.active_cooldown_result(agent, model):
        _print_preflight_failure(cooldown, quota_reset=_named_reset_from_cooldown(agent, model))
        return cooldown
    started_at = clock()
    timeout = resolve_timeout()

    def probe() -> PreflightResult:
        return run_preflight_probe(agent, model, timeout=timeout)

    outcome = preflight_outage.wait_out_outage(probe, probe(), started_at, sleep=sleep, clock=clock)
    result = outcome.result
    preflight_cooldown.sync_cooldown_for_result(result)
    if not result.ok:
        quota_reset = _named_reset_from_probe(result) if result.status is PreflightStatus.QUOTA_EXHAUSTED else None
        _print_preflight_failure(
            result, gave_up=outcome.gave_up, outage_seconds=outcome.outage_seconds, quota_reset=quota_reset
        )
    return result
