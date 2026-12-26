import logging
import sys
import time
from collections.abc import Callable, Generator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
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
from sandbox_executor.provider_limits import ResetTime, parse_reset_time_detail
from sandbox_executor.quota_park import RECORD_TIME_FORMAT, RESUME_MARGIN, recorded_unknown_zone, resume_wording

logger = logging.getLogger(__name__)

QuotaReplacementChooser = Callable[[str, PreflightResult, ResetTime], str | None]
# why: a flow launch reaches the gate through a caller that passes only the agent and the model, and the gate runs
# why: synchronously in the calling thread, so a context variable carries the launch's chooser to it.
_quota_replacement_chooser: ContextVar[QuotaReplacementChooser | None] = ContextVar(
    "quota_replacement_chooser", default=None
)


@contextmanager
def quota_replacement_scope(chooser: QuotaReplacementChooser) -> Generator[None]:
    installed = _quota_replacement_chooser.set(chooser)
    try:
        yield
    finally:
        _quota_replacement_chooser.reset(installed)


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


def _quota_line(agent: str, model: str, reset: ResetTime) -> str:
    runner = f"Quota exhausted: agent {agent} model {model}"
    if reset.reset_at is None:
        return f"{runner}; {resume_wording(None, reset.unknown_zone)}."
    reset_utc = reset.reset_at.astimezone(UTC)
    resume_utc = reset_utc + RESUME_MARGIN
    return (
        f"{runner} resets at {reset_utc.strftime(RECORD_TIME_FORMAT)}; "
        f"resume after {resume_utc.strftime(RECORD_TIME_FORMAT)}."
    )


def _named_reset_from_cooldown(agent: str, model: str) -> ResetTime:
    # why: the marker's expires_at is a clamped TTL that falls back to a default, so it is never printed as a reset
    marker = preflight_cooldown.read_active_marker(
        preflight_cooldown.marker_path(agent)
    ) or preflight_cooldown.read_active_marker(preflight_cooldown.model_marker_path(agent, model))
    if marker is None:
        return ResetTime()
    if (unknown_zone := recorded_unknown_zone(marker.output_excerpt)) is not None:
        return ResetTime(unknown_zone=unknown_zone)
    return parse_reset_time_detail(marker.output_excerpt, datetime.fromtimestamp(marker.recorded_at, UTC))


def _print_preflight_failure(
    result: PreflightResult,
    *,
    gave_up: bool = False,
    outage_seconds: float = 0.0,
    quota_reset: ResetTime | None = None,
) -> None:
    print(result.format_report(), file=sys.stderr)
    if result.status is PreflightStatus.QUOTA_EXHAUSTED:
        print(_quota_line(result.agent, result.model, quota_reset or ResetTime()), file=sys.stderr)
    if gave_up:
        print(preflight_outage.format_outage_duration(outage_seconds), file=sys.stderr)
    print(
        "Aborting before any branch, checkpoint or ledger write. Use --skip-preflight to bypass this check.",
        file=sys.stderr,
    )


@dataclass(frozen=True)
class _ModelJudgement:
    result: PreflightResult
    quota_reset: ResetTime = field(default_factory=ResetTime)
    probed: bool = False
    gave_up: bool = False
    outage_seconds: float = 0.0


def _judge_model(agent: str, model: str, sleep: Callable[[float], None], clock: Callable[[], float]) -> _ModelJudgement:
    if cooldown := preflight_cooldown.active_cooldown_result(agent, model):
        return _ModelJudgement(cooldown, _named_reset_from_cooldown(agent, model))
    started_at = clock()
    timeout = resolve_timeout()
    outcome = preflight_outage.wait_out_outage(
        lambda: run_preflight_probe(agent, model, timeout=timeout),
        run_preflight_probe(agent, model, timeout=timeout),
        started_at,
        sleep=sleep,
        clock=clock,
    )
    result = outcome.result
    quota_reset = (
        parse_reset_time_detail(result.output_excerpt, datetime.now(UTC))
        if result.status is PreflightStatus.QUOTA_EXHAUSTED
        else ResetTime()
    )
    return _ModelJudgement(
        result, quota_reset, probed=True, gave_up=outcome.gave_up, outage_seconds=outcome.outage_seconds
    )


def _quota_replacement(model: str, judgement: _ModelJudgement) -> str | None:
    chooser = _quota_replacement_chooser.get()
    if chooser is None or judgement.result.status is not PreflightStatus.QUOTA_EXHAUSTED:
        return None
    return chooser(model, judgement.result, judgement.quota_reset)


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
    judged_model = model
    judgement = _judge_model(agent, judged_model, sleep, clock)
    while (replacement := _quota_replacement(judged_model, judgement)) is not None:
        judged_model = replacement
        judgement = _judge_model(agent, judged_model, sleep, clock)
    result = judgement.result
    if judgement.probed:
        preflight_cooldown.sync_cooldown_for_result(result)
    if not result.ok:
        _print_preflight_failure(
            result,
            gave_up=judgement.gave_up,
            outage_seconds=judgement.outage_seconds,
            quota_reset=judgement.quota_reset,
        )
    return result
