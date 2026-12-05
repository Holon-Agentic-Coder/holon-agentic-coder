from __future__ import annotations

import json
import statistics
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.plan_ev_calibration import (
    CALIBRATION_WINDOW,
    EXECUTIONS_LEDGER_REL,
    MINIMUM_CALIBRATION_ROWS,
    EvBiasCorrection,
    calibration_residuals,
    ev_bias_correction,
    usable_calibration_residuals,
)
from sandbox_executor.plan_ev_sync import PlanMetrics, rounded_plan_ev

FIXTURE = Path(__file__).parent / "fixtures" / "plan_ev_calibration_rows.ndjson"
REPO_ROOT = Path(__file__).resolve().parents[3]
LAMBDA, MU = 0.3, 0.5


def _fixture_lines() -> list[str]:
    return FIXTURE.read_text(encoding="utf-8").splitlines(keepends=True)


def _fixture_rows() -> list[dict[str, Any]]:
    return [json.loads(line) for line in _fixture_lines()]


def _install_ledger(repo_dir: Path, line_count: int | None = None) -> None:
    ledger = repo_dir / EXECUTIONS_LEDGER_REL
    ledger.parent.mkdir(parents=True)
    ledger.write_text("".join(_fixture_lines()[:line_count]), encoding="utf-8")


def _formula_residual(row: dict[str, Any]) -> float:
    predicted = row["predicted_metrics"]
    metrics = PlanMetrics(
        predicted["p_success"], predicted["impact"], predicted["learning_value"], predicted["entropy"], predicted["cost"]
    )
    return row["actual_metrics"]["ev_clean"] - rounded_plan_ev(metrics, LAMBDA, MU)


def test_residual_is_actual_clean_ev_minus_recomputed_formula(tmp_path: Path) -> None:
    _install_ledger(tmp_path, 1)
    row = _fixture_rows()[0]

    residuals = calibration_residuals(str(tmp_path), LAMBDA, MU)

    assert residuals == [pytest.approx(_formula_residual(row))]
    assert residuals == [pytest.approx(-54.65)]
    assert ev_bias_correction(str(tmp_path), LAMBDA, MU) == EvBiasCorrection(0.0, 1)


def test_window_keeps_last_twenty_rows_by_created_at(tmp_path: Path) -> None:
    _install_ledger(tmp_path)
    rows = sorted(_fixture_rows(), key=lambda row: row["created_at"])

    residuals = calibration_residuals(str(tmp_path), LAMBDA, MU)

    assert len(residuals) == CALIBRATION_WINDOW
    assert residuals == pytest.approx([_formula_residual(row) for row in rows[-CALIBRATION_WINDOW:]])
    assert ev_bias_correction(str(tmp_path), LAMBDA, MU) == EvBiasCorrection(14.685, 20)


def test_minimum_rows_gate_the_correction(tmp_path: Path) -> None:
    below_minimum = tmp_path / "below"
    at_minimum = tmp_path / "at"
    _install_ledger(below_minimum, MINIMUM_CALIBRATION_ROWS - 1)
    _install_ledger(at_minimum, MINIMUM_CALIBRATION_ROWS)

    assert ev_bias_correction(str(below_minimum), LAMBDA, MU) == EvBiasCorrection(0.0, 4)
    assert ev_bias_correction(str(at_minimum), LAMBDA, MU) == EvBiasCorrection(-54.65, 5)


def test_residual_ignores_the_stored_predicted_ev(tmp_path: Path) -> None:
    _install_ledger(tmp_path, 5)
    mismatched = _fixture_rows()[4]

    residual = calibration_residuals(str(tmp_path), LAMBDA, MU)[4]

    assert mismatched["predicted_metrics"]["ev"] == 46.8
    assert residual == pytest.approx(_formula_residual(mismatched))
    assert residual == pytest.approx(54.94 - 45.8)
    assert residual != pytest.approx(54.94 - 46.8)


def test_missing_or_unreadable_ledger_gives_no_correction(tmp_path: Path) -> None:
    unreadable = tmp_path / "unreadable"
    (unreadable / EXECUTIONS_LEDGER_REL).mkdir(parents=True)

    assert ev_bias_correction(str(tmp_path / "empty"), LAMBDA, MU) == EvBiasCorrection(0.0, 0)
    assert ev_bias_correction(str(unreadable), LAMBDA, MU) == EvBiasCorrection(0.0, 0)


def _rolling_errors(residuals: list[float]) -> tuple[list[float], list[float]]:
    indexes = range(MINIMUM_CALIBRATION_ROWS, len(residuals))
    corrected = [
        abs(residuals[i] - statistics.median(residuals[max(0, i - CALIBRATION_WINDOW) : i])) for i in indexes
    ]
    uncorrected = [abs(residuals[i]) for i in indexes]
    return corrected, uncorrected


def test_live_ledger_backtest_correction_shrinks_ev_error() -> None:
    ev_config = json.loads((REPO_ROOT / "holon-config" / "metrics" / "ev_config.json").read_text(encoding="utf-8"))
    residuals = usable_calibration_residuals(str(REPO_ROOT), ev_config["lambda"], ev_config["mu"])

    corrected, uncorrected = _rolling_errors(residuals)

    assert len(residuals) >= 25
    assert statistics.median(corrected) < 5
    assert statistics.median(corrected) < statistics.median(uncorrected)
