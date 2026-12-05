from __future__ import annotations

import math
import os
import statistics
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sandbox_executor.ledger import parse_created_at, read_merged_rows
from sandbox_executor.ledger.fragments import LEDGER_DIR_REL
from sandbox_executor.plan_ev_sync import PlanMetrics, rounded_plan_ev

CALIBRATION_WINDOW = 20
MINIMUM_CALIBRATION_ROWS = 5
EXECUTIONS_LEDGER_REL = f"{LEDGER_DIR_REL}/executions.jsonl"
PREDICTED_COMPONENTS = ("p_success", "impact", "learning_value", "entropy", "cost")
_UNDATED = datetime.min.replace(tzinfo=UTC)


@dataclass(frozen=True)
class EvBiasCorrection:
    correction: float
    rows_used: int


def _is_number(value: object) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool) and math.isfinite(value)


def _actual_clean_ev(row: dict[str, Any]) -> float | None:
    actual = row.get("actual_metrics")
    if not isinstance(actual, dict):
        return None
    value = actual.get("ev_clean", actual.get("ev"))
    return float(value) if _is_number(value) else None


# why: the stored ev of an already corrected plan includes the correction, so residuals against it would decay to zero
def _uncorrected_ev(row: dict[str, Any], ev_lambda: float, ev_mu: float) -> float | None:
    predicted = row.get("predicted_metrics")
    if not isinstance(predicted, dict):
        return None
    components = [predicted.get(name) for name in PREDICTED_COMPONENTS]
    if not all(_is_number(value) for value in components):
        return None
    return rounded_plan_ev(PlanMetrics(*(float(value) for value in components)), ev_lambda, ev_mu)


def _calibration_order_key(row: dict[str, Any]) -> datetime:
    return parse_created_at(row.get("created_at")) or _UNDATED


def _residual(row: dict[str, Any], ev_lambda: float, ev_mu: float) -> float | None:
    if row.get("action_origin") != "calibration":
        return None
    actual = _actual_clean_ev(row)
    uncorrected = _uncorrected_ev(row, ev_lambda, ev_mu)
    if actual is None or uncorrected is None:
        return None
    return actual - uncorrected


def usable_calibration_residuals(repo_dir: str, ev_lambda: float, ev_mu: float) -> list[float]:
    rows = read_merged_rows(os.path.join(repo_dir, EXECUTIONS_LEDGER_REL))
    ordered = sorted(rows, key=_calibration_order_key)
    residuals = (_residual(row, ev_lambda, ev_mu) for row in ordered)
    return [residual for residual in residuals if residual is not None]


def calibration_residuals(repo_dir: str, ev_lambda: float, ev_mu: float) -> list[float]:
    return usable_calibration_residuals(repo_dir, ev_lambda, ev_mu)[-CALIBRATION_WINDOW:]


def ev_bias_correction(repo_dir: str, ev_lambda: float, ev_mu: float) -> EvBiasCorrection:
    residuals = calibration_residuals(repo_dir, ev_lambda, ev_mu)
    if len(residuals) < MINIMUM_CALIBRATION_ROWS:
        return EvBiasCorrection(0.0, len(residuals))
    return EvBiasCorrection(round(statistics.median(residuals), 4), len(residuals))
