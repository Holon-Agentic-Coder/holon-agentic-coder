from __future__ import annotations

import os
import statistics
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sandbox_executor.ledger import parse_created_at, read_merged_rows
from sandbox_executor.ledger.fragments import LEDGER_DIR_REL
from sandbox_executor.plan_ev_sync import PlanMetrics, rounded_plan_ev

CALIBRATION_WINDOW = 20
MINIMUM_CALIBRATION_ROWS = 5
EXECUTIONS_LEDGER_REL = f"{LEDGER_DIR_REL}/executions.jsonl"

_EARLIEST = datetime.min.replace(tzinfo=UTC)
_PREDICTED_COMPONENTS = ("p_success", "impact", "learning_value", "entropy", "cost")


@dataclass(frozen=True)
class EvBiasCorrection:
    correction: float
    rows_used: int


def _number_or_none(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value)


def _predicted_plan_metrics(row: Mapping[str, Any]) -> PlanMetrics | None:
    predicted = row.get("predicted_metrics")
    if not isinstance(predicted, Mapping):
        return None
    components = [_number_or_none(predicted.get(name)) for name in _PREDICTED_COMPONENTS]
    numeric = [value for value in components if value is not None]
    if len(numeric) != len(_PREDICTED_COMPONENTS):
        return None
    return PlanMetrics(*numeric)


def _actual_clean_ev(row: Mapping[str, Any]) -> float | None:
    actual = row.get("actual_metrics")
    if not isinstance(actual, Mapping):
        return None
    clean = _number_or_none(actual.get("ev_clean"))
    return clean if clean is not None else _number_or_none(actual.get("ev"))


def calibration_residual(row: Mapping[str, Any], ev_lambda: float, ev_mu: float) -> float | None:
    if row.get("action_origin") != "calibration":
        return None
    predicted = _predicted_plan_metrics(row)
    actual = _actual_clean_ev(row)
    if predicted is None or actual is None:
        return None
    return actual - rounded_plan_ev(predicted, ev_lambda, ev_mu)


def ordered_calibration_residuals(rows: Iterable[Mapping[str, Any]], ev_lambda: float, ev_mu: float) -> list[float]:
    timed = [
        (parse_created_at(row.get("created_at")) or _EARLIEST, residual)
        for row in rows
        if (residual := calibration_residual(row, ev_lambda, ev_mu)) is not None
    ]
    return [residual for _instant, residual in sorted(timed, key=lambda entry: entry[0])]


def recent_calibration_residuals(repo_dir: str, ev_lambda: float, ev_mu: float) -> list[float]:
    try:
        rows = read_merged_rows(os.path.join(repo_dir, EXECUTIONS_LEDGER_REL))
    # why: Stage 2 must never fail on a missing or unreadable ledger; it plans without a correction instead
    except (OSError, ValueError):
        return []
    return ordered_calibration_residuals(rows, ev_lambda, ev_mu)[-CALIBRATION_WINDOW:]


def ev_bias_correction(repo_dir: str, ev_lambda: float, ev_mu: float) -> EvBiasCorrection:
    residuals = recent_calibration_residuals(repo_dir, ev_lambda, ev_mu)
    if len(residuals) < MINIMUM_CALIBRATION_ROWS:
        return EvBiasCorrection(0.0, len(residuals))
    return EvBiasCorrection(round(statistics.median(residuals), 4), len(residuals))
