from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import Any, Protocol, TypedDict, Unpack

from sandbox_executor.flow_observability_overhead import classify_overhead_bucket
from sandbox_executor.flow_observability_overhead import record_overhead_timing as record_overhead_timing
from sandbox_executor.flow_observability_overhead import record_overhead_to_dir as record_overhead_to_dir

TOKEN_KEYS: tuple[str, ...] = ("input_tokens", "output_tokens", "cached_tokens", "total_tokens")
TOTALS_SCOPE = "totals"


class _StageTelemetrySource(Protocol):
    start_time: str | None
    end_time: str | None
    payload: dict[str, Any]


class _StepOverhead(TypedDict, total=False):
    overhead_seconds: float


class _TelemetryContext(Protocol):
    step_timings: dict[str, Any]
    token_usage: dict[str, Any]

    @property
    def stage_results(self) -> Mapping[str, _StageTelemetrySource]: ...


def record_step_timing(
    context: _TelemetryContext,
    step_name: str,
    wall_seconds: float,
    *,
    stage: str | None = None,
    metadata: dict[str, Any] | None = None,
    # why: the keyword travels through Unpack because a sixth named parameter exceeds the ruff max-args limit of 5
    **overhead: Unpack[_StepOverhead],
) -> None:
    entry: dict[str, Any] = {"wall_seconds": wall_seconds}
    if stage is not None:
        entry["stage"] = stage
    if metadata is not None:
        entry["metadata"] = metadata
    context.step_timings[step_name] = entry
    bucket = classify_overhead_bucket(step_name)
    if bucket is not None:
        overhead_stage = stage if stage is not None else step_name
        seconds = overhead.get("overhead_seconds", wall_seconds)
        record_overhead_timing(context, overhead_stage, bucket, seconds, detail=step_name)


def record_token_usage(context: _TelemetryContext, scope_key: str, usage: dict[str, Any]) -> None:
    context.token_usage[scope_key] = _usage_with_token_keys_only(usage)


def summarize_stage_timings(stage_results: Mapping[str, _StageTelemetrySource]) -> dict[str, dict[str, Any]]:
    timings: dict[str, dict[str, Any]] = {}
    for stage_name in sorted(stage_results):
        wall_seconds = _wall_seconds_between(stage_results[stage_name])
        if wall_seconds is None:
            continue
        timings[stage_name] = {"stage": stage_name, "wall_seconds": wall_seconds}
    return timings


def sync_context_telemetry(context: _TelemetryContext) -> None:
    for stage_name, timing in summarize_stage_timings(context.stage_results).items():
        context.step_timings.setdefault(stage_name, timing)
    for stage_name in sorted(context.stage_results):
        usage = _usage_from_stage_payload(context.stage_results[stage_name].payload)
        if usage:
            context.token_usage.setdefault(stage_name, usage)
    # why: totals are recomputed, not incremented, so repeated save_checkpoint calls never double-count
    context.token_usage[TOTALS_SCOPE] = _summed_token_totals(context.token_usage)


def _wall_seconds_between(result: _StageTelemetrySource) -> float | None:
    started = _parse_iso_timestamp(result.start_time)
    ended = _parse_iso_timestamp(result.end_time)
    if started is None or ended is None:
        return None
    try:
        return (ended - started).total_seconds()
    except TypeError:
        return None


def _parse_iso_timestamp(value: str | None) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _usage_from_stage_payload(payload: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(payload, dict):
        return {}
    nested = payload.get("token_usage")
    if isinstance(nested, dict):
        return _usage_with_token_keys_only(nested)
    return _usage_with_token_keys_only(payload)


def _usage_with_token_keys_only(usage: dict[str, Any]) -> dict[str, Any]:
    return {
        key: usage[key]
        for key in TOKEN_KEYS
        if isinstance(count := usage.get(key), (int, float)) and not isinstance(count, bool)
    }


def _summed_token_totals(scopes: dict[str, Any]) -> dict[str, float]:
    totals: dict[str, float] = {}
    for scope_key in sorted(scopes):
        if scope_key == TOTALS_SCOPE:
            continue
        usage = scopes[scope_key]
        if not isinstance(usage, dict):
            continue
        for key in TOKEN_KEYS:
            if isinstance(count := usage.get(key), (int, float)) and not isinstance(count, bool):
                totals[key] = totals.get(key, 0.0) + usage[key]
    return totals
