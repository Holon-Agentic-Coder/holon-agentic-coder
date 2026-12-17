from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from sandbox_executor.cli.commands._flow_report import _report_flow_summary, _report_review_outcome
from sandbox_executor.flow import FlowStage, StageResult, StageStatus

APPROVED_BANNER = "[REVIEW APPROVED]"
WITHDRAWN_BANNER = "[APPROVAL WITHDRAWN]"
SAFETY_HALT_BANNER = "[SAFETY HALT]"
WITHDRAWN_LINE = (
    "[APPROVAL WITHDRAWN] The consensus approval no longer stands; the PR is not ready for the maintainer to merge."
)
WITHDRAWAL_RECORDS = {
    "withdrawn": {"withdrawal_reason": "ci_failed", "head_sha": "abc"},
    "pipeline_defect": {"head_sha": "abc", "failed_runs": []},
}


def _review_result(status: StageStatus = StageStatus.APPROVED, **consensus_extra: Any) -> StageResult:
    consensus = {"approved": not consensus_extra, "iterations": 1, **consensus_extra}
    return StageResult(stage=FlowStage.REVIEW, status=status, payload={"consensus": consensus})


def _flow_context(review: StageResult, calibrate_status: StageStatus = StageStatus.SUCCESS) -> SimpleNamespace:
    calibrate = StageResult(stage=FlowStage.CALIBRATE, status=calibrate_status, payload={"calibrated_head": "abc123"})
    return SimpleNamespace(target_worktree="/work/tree", stage_results={"review": review, "calibrate": calibrate})


def _summary_output(context: SimpleNamespace, capsys: pytest.CaptureFixture[str]) -> str:
    _report_flow_summary(context, {}, json_output=False)
    return capsys.readouterr().out


def test_still_approved_flow_keeps_the_approved_banner(capsys: pytest.CaptureFixture[str]) -> None:
    out = _summary_output(_flow_context(_review_result()), capsys)

    assert out.count(APPROVED_BANNER) == 1
    assert WITHDRAWN_BANNER not in out


@pytest.mark.parametrize("withdrawal_key", sorted(WITHDRAWAL_RECORDS))
def test_withdrawn_approval_replaces_the_approved_banner(
    withdrawal_key: str, capsys: pytest.CaptureFixture[str]
) -> None:
    review = _review_result(**{withdrawal_key: WITHDRAWAL_RECORDS[withdrawal_key]})

    out = _summary_output(_flow_context(review), capsys)

    assert out.splitlines().count(WITHDRAWN_LINE) == 1
    assert APPROVED_BANNER not in out


def test_withdrawal_after_failed_calibrate_still_prints_the_withdrawn_banner(
    capsys: pytest.CaptureFixture[str],
) -> None:
    review = _review_result(withdrawn=WITHDRAWAL_RECORDS["withdrawn"])

    out = _summary_output(_flow_context(review, calibrate_status=StageStatus.FAILED), capsys)

    assert out.splitlines().count(WITHDRAWN_LINE) == 1
    assert APPROVED_BANNER not in out


@pytest.mark.parametrize("has_failure", [False, True])
@pytest.mark.parametrize("status", [StageStatus.APPROVED, StageStatus.HALTED_FOR_HUMAN])
def test_approval_withdrawn_keyword_prints_only_the_withdrawn_line(
    status: StageStatus, has_failure: bool, capsys: pytest.CaptureFixture[str]
) -> None:
    review = StageResult(
        stage=FlowStage.REVIEW,
        status=status,
        payload={"consensus": {"approved": True}, "human_approval_command": "holon approve"},
    )

    _report_review_outcome(review, has_failure=has_failure, approval_withdrawn=True)

    out = capsys.readouterr().out
    assert out.splitlines() == [WITHDRAWN_LINE]
    assert APPROVED_BANNER not in out
    assert SAFETY_HALT_BANNER not in out


def test_default_keyword_keeps_the_approved_banner(capsys: pytest.CaptureFixture[str]) -> None:
    _report_review_outcome(_review_result())

    out = capsys.readouterr().out
    assert APPROVED_BANNER in out
    assert WITHDRAWN_BANNER not in out
