from __future__ import annotations

import json
import random
import statistics
from pathlib import Path

from sandbox_executor.ledger import read_merged_rows
from sandbox_executor.plan_ev_calibration import (
    CALIBRATION_WINDOW,
    EXECUTIONS_LEDGER_REL,
    MINIMUM_CALIBRATION_ROWS,
    EvBiasCorrection,
    calibration_residual,
    ev_bias_correction,
    ordered_calibration_residuals,
    recent_calibration_residuals,
)
from sandbox_executor.plan_ev_sync import PlanMetrics, rounded_plan_ev

REPO_ROOT = Path(__file__).resolve().parents[3]
FIXTURE_PATH = Path(__file__).resolve().parent / "fixtures" / "plan_ev_calibration_rows.ndjson"
EV_LAMBDA = 0.3
EV_MU = 0.5


def _fixture_lines() -> list[str]:
    return FIXTURE_PATH.read_text(encoding="utf-8").splitlines(keepends=True)


def _write_ledger(repo_dir: Path, lines: list[str]) -> None:
    ledger_path = repo_dir / EXECUTIONS_LEDGER_REL
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    ledger_path.write_text("".join(lines), encoding="utf-8")


def _fixture_residuals(lines: list[str]) -> list[float]:
    return ordered_calibration_residuals([json.loads(line) for line in lines], EV_LAMBDA, EV_MU)


def test_fixture_holds_enough_usable_calibration_rows() -> None:
    assert len(_fixture_residuals(_fixture_lines())) >= 25


def test_residual_is_actual_clean_ev_minus_recomputed_formula_ev() -> None:
    row = json.loads(_fixture_lines()[0])
    predicted, actual = row["predicted_metrics"], row["actual_metrics"]
    formula_ev = rounded_plan_ev(
        PlanMetrics(
            predicted["p_success"],
            predicted["impact"],
            predicted["learning_value"],
            predicted["entropy"],
            predicted["cost"],
        ),
        EV_LAMBDA,
        EV_MU,
    )
    assert calibration_residual(row, EV_LAMBDA, EV_MU) == actual["ev_clean"] - formula_ev


def test_residual_skips_rows_that_are_not_calibrations() -> None:
    row = json.loads(_fixture_lines()[0])
    row["action_origin"] = "execution"
    assert calibration_residual(row, EV_LAMBDA, EV_MU) is None


def test_window_keeps_the_last_twenty_ordered_residuals(tmp_path: Path) -> None:
    lines = _fixture_lines()
    _write_ledger(tmp_path, lines)
    recent = recent_calibration_residuals(str(tmp_path), EV_LAMBDA, EV_MU)
    assert len(recent) == CALIBRATION_WINDOW
    assert recent == _fixture_residuals(lines)[-CALIBRATION_WINDOW:]


def test_window_follows_created_at_not_file_order(tmp_path: Path) -> None:
    lines = _fixture_lines()
    shuffled = list(lines)
    random.Random(7).shuffle(shuffled)
    _write_ledger(tmp_path, shuffled)
    assert (
        recent_calibration_residuals(str(tmp_path), EV_LAMBDA, EV_MU)
        == (_fixture_residuals(lines)[-CALIBRATION_WINDOW:])
    )


def test_fewer_than_minimum_rows_gives_no_correction(tmp_path: Path) -> None:
    _write_ledger(tmp_path, _fixture_lines()[: MINIMUM_CALIBRATION_ROWS - 1])
    assert ev_bias_correction(str(tmp_path), EV_LAMBDA, EV_MU) == EvBiasCorrection(0.0, MINIMUM_CALIBRATION_ROWS - 1)


def test_minimum_rows_give_the_median_residual(tmp_path: Path) -> None:
    lines = _fixture_lines()[:MINIMUM_CALIBRATION_ROWS]
    _write_ledger(tmp_path, lines)
    expected = round(statistics.median(_fixture_residuals(lines)), 4)
    assert ev_bias_correction(str(tmp_path), EV_LAMBDA, EV_MU) == EvBiasCorrection(expected, MINIMUM_CALIBRATION_ROWS)


def test_missing_ledger_gives_no_correction(tmp_path: Path) -> None:
    assert ev_bias_correction(str(tmp_path), EV_LAMBDA, EV_MU) == EvBiasCorrection(0.0, 0)


def test_unreadable_ledger_gives_no_correction(tmp_path: Path) -> None:
    (tmp_path / EXECUTIONS_LEDGER_REL).mkdir(parents=True)
    assert ev_bias_correction(str(tmp_path), EV_LAMBDA, EV_MU) == EvBiasCorrection(0.0, 0)


def _rolling_correction_errors(residuals: list[float]) -> list[float]:
    return [
        abs(residuals[index] - statistics.median(residuals[max(0, index - CALIBRATION_WINDOW) : index]))
        for index in range(MINIMUM_CALIBRATION_ROWS, len(residuals))
    ]


def test_live_ledger_backtest_rolling_correction_shrinks_ev_error() -> None:
    ev_config = json.loads((REPO_ROOT / "holon-config" / "metrics" / "ev_config.json").read_text(encoding="utf-8"))
    rows = read_merged_rows(str(REPO_ROOT / EXECUTIONS_LEDGER_REL))
    residuals = ordered_calibration_residuals(rows, ev_config["lambda"], ev_config["mu"])
    corrected_error = statistics.median(_rolling_correction_errors(residuals))
    uncorrected_error = statistics.median(abs(residual) for residual in residuals[MINIMUM_CALIBRATION_ROWS:])
    assert corrected_error < 5
    assert corrected_error < uncorrected_error
