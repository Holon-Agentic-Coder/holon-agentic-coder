from __future__ import annotations

from collections.abc import Mapping
from typing import Any

PLAN_METRIC_FIELDS = (
    "model",
    "p_success",
    "entropy",
    "impact",
    "cost",
    "learning_value",
    "ev",
    "ev_uncorrected",
    "ev_bias_correction",
    "ev_bias_rows",
)


def with_plan_metrics(current: dict[str, Any], metrics_row: Mapping[str, Any] | None) -> dict[str, Any]:
    if metrics_row is None or metrics_row is current:
        return current
    return {**current, **{field: metrics_row[field] for field in PLAN_METRIC_FIELDS if field in metrics_row}}
