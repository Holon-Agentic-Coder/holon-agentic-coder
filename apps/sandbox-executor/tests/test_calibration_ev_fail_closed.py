from __future__ import annotations

import argparse
import logging
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

import pytest
from sandbox_executor.calibration import generate_calibration, run_calibrate
from sandbox_executor.calibration_predicted import MISMATCH_TOLERANCE, PredictedEvMismatchError
from sandbox_executor.cli.commands import calibrate as calibrate_command
from sandbox_executor.flow import FlowContext, FlowStage, StageResult, StageStatus
from sandbox_executor.flow.calibrate_retry import RetryKind, classify_calibrate_error
from sandbox_executor.flow.stages.calibrate import run_calibrate_stage
from sandbox_executor.ref_names import calibration_branch

from tests.test_calibration_evaluating_agent import (
    EXECUTION_BRANCH,
    EXECUTIONS_LEDGER,
    PLAN_FILE,
    REPORT_FILE,
    build_calibration_repository,
    execution_summary_row,
    jsonl,
    plan_markdown,
    plans_row,
)
from tests.test_calibration_regression_merge_main import Repo

PREDICTED_LOGGER = "sandbox_executor.calibration_predicted"
PLANS_ROW_EV = 31.4
PLAN_FILE_EV = 52.26
BOTH_VALUES = (f"ev={PLANS_ROW_EV}", f"ev={PLAN_FILE_EV}")


@pytest.fixture(autouse=True)
def no_prettier_and_no_pr_head(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("HOLON_PR_HEAD_SHA", raising=False)
    with patch("sandbox_executor.calibration.run.format_calibration_report"):
        yield


@pytest.fixture
def mismatched_repository(tmp_path: Path) -> Path:
    return build_calibration_repository(tmp_path, plan_text=plan_markdown(ev_pred=PLAN_FILE_EV))


def predicted_warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [record.getMessage() for record in caplog.records if record.name == PREDICTED_LOGGER]


def calibrated_commit_count(repository: Path) -> int:
    calibrated = f"refs/heads/{calibration_branch(EXECUTION_BRANCH)}"
    exists = subprocess.run(["git", "rev-parse", "--verify", "--quiet", calibrated], cwd=repository, check=False)
    if exists.returncode != 0:
        return 0
    return int(Repo(repository).git("rev-list", "--count", f"refs/heads/{EXECUTION_BRANCH}..{calibrated}"))


def run_flow_calibrate_stage(repository: Path) -> StageResult:
    context = FlowContext(
        target_worktree=str(repository), execution_branch=EXECUTION_BRANCH, agent="a", model="m", skip_push=True
    )
    context.stage_results["execute"] = StageResult(stage=FlowStage.EXECUTE, status=StageStatus.SUCCESS, start_time="t")
    with (
        patch("sandbox_executor.flow.stages.calibrate.sync_before_calibration", return_value=None),
        patch("sandbox_executor.flow.stages.calibrate.check_final_head_ci", return_value={"state": "success"}),
    ):
        return run_calibrate_stage(context)


def test_report_generation_stops_naming_both_values_and_the_plan_file(mismatched_repository: Path) -> None:
    with pytest.raises(PredictedEvMismatchError) as stopped:
        generate_calibration(EXECUTION_BRANCH, target_worktree=str(mismatched_repository))

    message = str(stopped.value)
    assert all(value in message for value in BOTH_VALUES)
    assert PLAN_FILE in message
    assert "plans correction row" in message
    assert "docs/ledger_schema.md" in message
    assert (stopped.value.plans_row_ev, stopped.value.plan_file_ev) == (PLANS_ROW_EV, PLAN_FILE_EV)
    assert (stopped.value.plan_file, stopped.value.ledger_revision) == (PLAN_FILE, 1)
    assert not (mismatched_repository / REPORT_FILE).exists()


def test_a_no_commit_calibration_run_stops_and_writes_no_report(mismatched_repository: Path) -> None:
    with pytest.raises(PredictedEvMismatchError) as stopped:
        run_calibrate(EXECUTION_BRANCH, target_worktree=str(mismatched_repository), skip_commit=True)

    assert all(value in str(stopped.value) for value in BOTH_VALUES)
    assert not (mismatched_repository / REPORT_FILE).exists()
    assert calibrated_commit_count(mismatched_repository) == 0


def test_the_standalone_command_exits_non_zero_naming_both_values(
    mismatched_repository: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    args = argparse.Namespace(
        execution_branch=EXECUTION_BRANCH,
        target_worktree=str(mismatched_repository),
        json=False,
        skip_commit=True,
        report_only=True,
    )

    assert calibrate_command.run(args) == 1

    error_output = capsys.readouterr().err
    assert all(value in error_output for value in BOTH_VALUES)
    assert PLAN_FILE in error_output
    assert not (mismatched_repository / REPORT_FILE).exists()


def test_the_flow_calibrate_stage_fails_without_a_report_or_a_calibrated_commit(mismatched_repository: Path) -> None:
    result = run_flow_calibrate_stage(mismatched_repository)

    assert result.status == StageStatus.FAILED
    assert result.error is not None
    assert all(value in result.error for value in BOTH_VALUES)
    assert PLAN_FILE in result.error
    assert "after 1 attempt(s)" in result.error
    assert not (mismatched_repository / REPORT_FILE).exists()
    assert calibrated_commit_count(mismatched_repository) == 0


def test_a_correction_row_carrying_the_plan_file_ev_lets_calibration_run(tmp_path: Path) -> None:
    repository = build_calibration_repository(tmp_path, plan_text=plan_markdown(ev_pred=PLAN_FILE_EV))
    correction = plans_row(ev=PLAN_FILE_EV, ledger_revision=2, corrects_revision=1, corrected_by="operator")
    Repo(repository).commit("correct", {"holon-knowledge/ledger/plans.jsonl": jsonl(correction)}, append=True)

    report = generate_calibration(EXECUTION_BRANCH, target_worktree=str(repository))

    assert report.predicted.ev == PLAN_FILE_EV


@pytest.mark.parametrize("plan_file_ev", [PLANS_ROW_EV, 31.405, 31.395, 31.409])
def test_an_ev_difference_within_the_tolerance_stops_nothing(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, plan_file_ev: float
) -> None:
    caplog.set_level(logging.WARNING, logger=PREDICTED_LOGGER)
    repository = build_calibration_repository(tmp_path, plan_text=plan_markdown(ev_pred=plan_file_ev))

    report = generate_calibration(EXECUTION_BRANCH, target_worktree=str(repository))

    assert abs(plan_file_ev - PLANS_ROW_EV) <= MISMATCH_TOLERANCE
    assert report.predicted.ev == PLANS_ROW_EV
    assert predicted_warnings(caplog) == []


def test_a_difference_in_another_field_only_logs_the_warning(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING, logger=PREDICTED_LOGGER)
    repository = build_calibration_repository(tmp_path, plan_text=plan_markdown(cost_pred=12.5))

    report = generate_calibration(EXECUTION_BRANCH, target_worktree=str(repository))

    assert report.predicted.cost == 5.0
    warnings = predicted_warnings(caplog)
    assert len(warnings) == 1
    assert all(text in warnings[0] for text in ("cost=5", "cost=12.5", PLAN_FILE))


def test_an_execution_summary_ev_difference_only_logs_the_warning(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING, logger=PREDICTED_LOGGER)
    repository = build_calibration_repository(tmp_path)
    summary_with_another_ev = execution_summary_row(predicted_metrics={"ev": PLAN_FILE_EV, "cost": 5.0})
    Repo(repository).commit("summary", {EXECUTIONS_LEDGER: jsonl(summary_with_another_ev)})

    report = generate_calibration(EXECUTION_BRANCH, target_worktree=str(repository))

    assert report.predicted.ev == PLANS_ROW_EV
    warnings = predicted_warnings(caplog)
    assert len(warnings) == 1
    assert all(text in warnings[0] for text in ("ev=31.4", "ev=52.26", "predicted_metrics"))


@pytest.mark.parametrize(
    ("plans_row_ev", "plan_file_ev", "ledger_revision"),
    [(PLANS_ROW_EV, PLAN_FILE_EV, 1), (500.0, 503.0, 1), (7.38, 529.0, 499), (-502.5, 0.0, 2)],
)
def test_the_retry_classifier_never_retries_an_ev_mismatch(
    plans_row_ev: float, plan_file_ev: float, ledger_revision: int
) -> None:
    mismatch = PredictedEvMismatchError(PLAN_FILE, plans_row_ev, plan_file_ev, ledger_revision)

    failure = classify_calibrate_error(mismatch, datetime.now(UTC), 3600.0)

    assert failure.kind is RetryKind.PERMANENT
    assert f"ev={plans_row_ev}" in failure.cause
    assert f"ev={plan_file_ev}" in failure.cause
    assert f"ledger_revision {ledger_revision + 1} or higher" in failure.cause
