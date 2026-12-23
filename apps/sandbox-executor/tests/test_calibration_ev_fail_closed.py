from __future__ import annotations

import logging
from dataclasses import asdict
from pathlib import Path

import pytest
from sandbox_executor.calibration import generate_calibration, run_calibrate
from sandbox_executor.calibration import run as calibration_run
from sandbox_executor.calibration_predicted import PlanEvMismatchError
from sandbox_executor.flow import FlowContext, StageStatus
from sandbox_executor.flow.stages.calibrate import _calibrate_execution_branch
from sandbox_executor.ledger import read_merged_rows

from tests.test_calibration_evaluating_agent import EXEC_BRANCH, PLAN_FILE, PLAN_METRICS, build_planned_repo

PREDICTED_LOGGER = "sandbox_executor.calibration_predicted"
REPORT_REL = "plans/I-1-cal/P-2_calibration.md"
LEDGER_REL = "holon-knowledge/ledger/executions.jsonl"
LEDGER_EV, PLAN_FILE_EV = 7.38, 52.26


def calibration_success_rows(repo: Path) -> list[dict]:
    rows = read_merged_rows(str(repo / LEDGER_REL))
    return [row for row in rows if row.get("action_origin") == "calibration" and row.get("outcome") == "success"]


def test_generate_calibration_raises_naming_both_values_and_the_plan_file(tmp_path: Path) -> None:
    mismatched_repo = build_planned_repo(tmp_path, LEDGER_EV, PLAN_FILE_EV)
    with pytest.raises(PlanEvMismatchError) as raised:
        generate_calibration(EXEC_BRANCH, target_worktree=str(mismatched_repo))

    assert all(text in str(raised.value) for text in ("7.38", "52.26", PLAN_FILE))


def test_run_calibrate_writes_no_report_and_no_act_cal_row_on_a_mismatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mismatched_repo = build_planned_repo(tmp_path, LEDGER_EV, PLAN_FILE_EV)
    monkeypatch.setattr(calibration_run, "format_calibration_report", lambda *args, **kwargs: "")
    with pytest.raises(PlanEvMismatchError):
        run_calibrate(EXEC_BRANCH, target_worktree=str(mismatched_repo), skip_commit=False)

    assert not (mismatched_repo / REPORT_REL).exists()
    assert calibration_success_rows(mismatched_repo) == []


def test_the_calibrate_stage_fails_closed_with_both_values_and_no_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mismatched_repo = build_planned_repo(tmp_path, LEDGER_EV, PLAN_FILE_EV)
    context = FlowContext(
        target_worktree=str(mismatched_repo), execution_branch=EXEC_BRANCH, dry_run=True, token_reduce=False
    )
    monkeypatch.setattr(calibration_run, "format_calibration_report", lambda *args, **kwargs: "")
    result = _calibrate_execution_branch(context)

    assert result.status == StageStatus.FAILED
    assert all(text in str(result.error) for text in ("7.38", "52.26", PLAN_FILE))
    assert not (mismatched_repo / REPORT_REL).exists()
    assert calibration_success_rows(mismatched_repo) == []


def test_a_non_ev_mismatch_only_warns_and_calibrates(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING, logger=PREDICTED_LOGGER)
    repo = build_planned_repo(tmp_path, PLAN_METRICS["ev"], PLAN_METRICS["ev"])
    plan = repo / PLAN_FILE
    plan.write_text(plan.read_text(encoding="utf-8") + "| cost_pred | 9.0 |\n", encoding="utf-8")

    report = generate_calibration(EXEC_BRANCH, target_worktree=str(repo))

    assert (report.predicted.ev, report.predicted.cost) == (PLAN_METRICS["ev"], PLAN_METRICS["cost"])
    warnings = [r.getMessage() for r in caplog.records if r.name == PREDICTED_LOGGER]
    assert len(warnings) == 1
    assert "cost=5 vs cost=9" in warnings[0] and "ev=" not in warnings[0]


def test_values_within_the_tolerance_calibrate_unchanged(tmp_path: Path) -> None:
    exact = generate_calibration(EXEC_BRANCH, target_worktree=str(build_planned_repo(tmp_path / "exact", 27.4, 27.4)))
    noisy_repo = build_planned_repo(tmp_path / "noisy", 27.400000000000002, 27.405)

    noisy = generate_calibration(EXEC_BRANCH, target_worktree=str(noisy_repo))

    assert asdict(noisy.predicted) == asdict(exact.predicted) | {"ev": 27.400000000000002}
    assert asdict(noisy.actual) == asdict(exact.actual)
