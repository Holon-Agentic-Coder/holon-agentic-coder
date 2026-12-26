from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from typing import Any, Protocol

from sandbox_executor.flow_limits import active_flow_limits
from sandbox_executor.model_tiers import is_same_runner, next_fallback_model
from sandbox_executor.preflight_cooldown import model_marker_path, read_active_marker, record_model_cooldown
from sandbox_executor.preflight_model_error import UNKNOWN_MODEL_CAUSE, UNKNOWN_MODEL_SUMMARY_RE
from sandbox_executor.quota_park import (
    RECORD_TIME_FORMAT,
    RENDERED_RESET_FORMAT,
    RESUME_MARGIN,
    ExhaustedRunner,
    QuotaStop,
    read_quota_stop,
    resume_wording,
)

PAYLOAD_KEY = "model_step_downs"
# why: test_quota_step_down pins this module's imports to five neighbours and no `re`, so the stall text is parsed.
STALL_TEXT_PREFIX = "stall budget of "
STALL_TEXT_SUFFIX = " s exceeded"


class StepDownTarget(Protocol):
    agent: str
    model: str

    def log(self, message: str) -> None: ...


def step_down_for_quota(
    context: StepDownTarget, exhausted: ExhaustedRunner, stop: QuotaStop, *, now: datetime | None = None
) -> dict[str, Any] | None:
    if not is_same_runner(exhausted.agent, context.agent):
        return None
    if stop.account_wide:
        resume = resume_wording(_resume_after(stop), stop.unknown_zone)
        context.log(
            f"Account limit: {exhausted.agent} / {exhausted.model} is stopped by a limit that covers the whole "
            f"account ({resume}); no other model is tried."
        )
        return None
    moment = now or datetime.now(UTC)
    _record_exhausted_model(exhausted, stop, moment)
    return continue_on_next_rung(context, exhausted, stop, moment)


def continue_on_next_rung(
    context: StepDownTarget, exhausted: ExhaustedRunner, stop: QuotaStop, moment: datetime
) -> dict[str, Any] | None:
    if active_flow_limits().no_fallback:
        context.log(
            f"Quota step-down disabled by --no-fallback: {exhausted.agent} / {exhausted.model} is out of quota; "
            "stopping at the first quota failure."
        )
        return None
    replacement = next_fallback_model(context.agent, exhausted.model, is_available=_out_of_cooldown(context, moment))
    if replacement is None:
        return None
    record = _step_down_record(exhausted, stop, replacement, moment)
    context.model = replacement
    resume = resume_wording(record["resume_after"], stop.unknown_zone)
    context.log(
        f"Quota step-down: {exhausted.agent} / {exhausted.model} is out of quota ({resume}); "
        f"continuing on {replacement}."
    )
    return record


def is_stall_text(text: object) -> bool:
    if not isinstance(text, str):
        return False
    _, prefix, after_prefix = text.partition(STALL_TEXT_PREFIX)
    seconds, suffix, _ = after_prefix.partition(STALL_TEXT_SUFFIX)
    return bool(prefix and suffix) and _is_seconds_figure(seconds)


def _is_seconds_figure(seconds: str) -> bool:
    whole, _, fraction = seconds.partition(".")
    return whole.isdigit() and (fraction == "" or fraction.isdigit())


def step_down_for_stall(
    context: StepDownTarget, stalled: ExhaustedRunner, *, now: datetime | None = None
) -> dict[str, Any] | None:
    if not is_same_runner(stalled.agent, context.agent):
        return None
    moment = now or datetime.now(UTC)
    record_model_cooldown(stalled.agent, stalled.model, "stall", now=moment.timestamp())
    if active_flow_limits().no_fallback:
        context.log(
            f"Stall step-down disabled by --no-fallback: {stalled.agent} / {stalled.model} stalled; "
            "stopping at the first stall."
        )
        return None
    replacement = next_fallback_model(context.agent, stalled.model, is_available=_out_of_cooldown(context, moment))
    if replacement is None:
        return None
    context.model = replacement
    context.log(f"Stall step-down: {stalled.agent} / {stalled.model} stalled; continuing on {replacement}.")
    return {**_step_down_record(stalled, QuotaStop(), replacement, moment), "cause": "stall"}


def execution_step_down(context: StepDownTarget, summary_row: Mapping[str, Any] | None) -> dict[str, Any] | None:
    if summary_row is None:
        return None
    runner = ExhaustedRunner(
        str(summary_row.get("agent") or context.agent), str(summary_row.get("model") or context.model)
    )
    summary = summary_row.get("summary")
    if isinstance(summary, str) and UNKNOWN_MODEL_SUMMARY_RE.search(summary):
        return _skip_unknown_model(context, runner, datetime.now(UTC))
    stop = read_quota_stop(summary)
    if stop is not None:
        return step_down_for_quota(context, runner, stop)
    return step_down_for_stall(context, runner) if is_stall_text(summary) else None


def _skip_unknown_model(context: StepDownTarget, unknown: ExhaustedRunner, moment: datetime) -> dict[str, Any] | None:
    if not is_same_runner(unknown.agent, context.agent):
        return None
    record_model_cooldown(unknown.agent, unknown.model, UNKNOWN_MODEL_CAUSE, now=moment.timestamp())
    replacement = next_fallback_model(context.agent, unknown.model, is_available=_out_of_cooldown(context, moment))
    if replacement is None:
        return None
    context.model = replacement
    context.log(
        f"Quota step-down: {unknown.agent} / {unknown.model} is not recognised by the runner; "
        f"continuing on {replacement}."
    )
    return _step_down_record(unknown, QuotaStop(), replacement, moment)


def _out_of_cooldown(context: StepDownTarget, moment: datetime) -> Callable[[str], bool]:
    return lambda rung: read_active_marker(model_marker_path(context.agent, rung), now=moment.timestamp()) is None


def _record_exhausted_model(exhausted: ExhaustedRunner, stop: QuotaStop, moment: datetime) -> None:
    seconds_to_reset = (stop.reset_at - moment).total_seconds() if stop.reset_at is not None else 0.0
    cause = "quota"
    if stop.reset_at is not None:
        cause = f"quota (resets {stop.reset_at.strftime(RENDERED_RESET_FORMAT)})"
    elif stop.unknown_zone is not None:
        cause = f"quota (unknown timezone: {stop.unknown_zone})"
    record_model_cooldown(
        exhausted.agent,
        exhausted.model,
        cause,
        now=moment.timestamp(),
        ttl_seconds=seconds_to_reset if seconds_to_reset > 0 else None,
    )


def _resume_after(stop: QuotaStop) -> str | None:
    if stop.reset_at is None:
        return None
    return (stop.reset_at + RESUME_MARGIN).strftime(RECORD_TIME_FORMAT)


def _step_down_record(
    exhausted: ExhaustedRunner, stop: QuotaStop, replacement: str, moment: datetime
) -> dict[str, Any]:
    return {
        "exhausted_agent": exhausted.agent,
        "exhausted_model": exhausted.model,
        "reset_at": stop.reset_at.strftime(RECORD_TIME_FORMAT) if stop.reset_at is not None else None,
        "resume_after": _resume_after(stop),
        "replacement_model": replacement,
        "recorded_at": moment.strftime(RECORD_TIME_FORMAT),
    }
