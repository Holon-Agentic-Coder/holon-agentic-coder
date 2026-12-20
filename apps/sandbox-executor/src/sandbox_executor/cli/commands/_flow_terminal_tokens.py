from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.telemetry import TOTALS_SCOPE, sync_context_telemetry

_COUNTED_STAGES = ("intent", "plan", "execute", "review", "calibrate")


def _counted_stage_of(scope: str) -> str | None:
    stage = scope.split(":", 1)[0]
    return stage if stage in _COUNTED_STAGES else None


def _integer_count(usage: Mapping[str, Any], key: str) -> int:
    value = usage.get(key)
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _add_usage(totals: dict[str, dict[str, int]], stage: str, usage: Mapping[str, Any]) -> None:
    stage_totals = totals.setdefault(stage, {"tokens_in": 0, "tokens_out": 0})
    stage_totals["tokens_in"] += _integer_count(usage, "input_tokens")
    stage_totals["tokens_out"] += _integer_count(usage, "output_tokens")


def stage_token_totals(context: FlowContext) -> dict[str, dict[str, int]]:
    sync_context_telemetry(context)
    totals: dict[str, dict[str, int]] = {}
    for scope, usage in context.token_usage.items():
        stage = _counted_stage_of(scope) if scope != TOTALS_SCOPE else None
        if stage is not None and isinstance(usage, Mapping):
            _add_usage(totals, stage, usage)
    return totals
