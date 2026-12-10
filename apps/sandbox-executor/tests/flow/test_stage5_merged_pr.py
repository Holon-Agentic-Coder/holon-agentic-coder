from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from sandbox_executor.flow import FlowContext, StageStatus, calibrate_sync
from sandbox_executor.flow.calibrate_sync import _MERGED_FOLLOW_UP_ATTR, publish_calibration
from sandbox_executor.flow.stages import calibrate as calibrate_stage

BRANCH = "I-1-merged/P-2-agent-model/E-3-agent-model/_"
CALIBRATED = f"{BRANCH}calibrated"
REPORT_PATH = calibrate_sync._calibration_report_rel(BRANCH)
FOLLOW_UP_LINE = (
    f"Stage 5: PR #573 was merged before calibration was published; the report is on '{CALIBRATED}' only and needs "
    "a calibration-only follow-up PR to reach main."
)
OPEN_PUBLISH_SEQUENCE = [
    ["push", "-u", "origin", CALIBRATED],
    ["checkout", BRANCH],
    ["merge", "--ff-only", f"refs/heads/{CALIBRATED}"],
    ["push", "origin", BRANCH],
]


def _context(tmp_path: Path) -> FlowContext:
    context = FlowContext(
        repo_dir=str(tmp_path),
        intent_data={"slug": "merged", "goal": "Stage 5 on a merged PR", "target_branch": "main"},
        execution_branch=BRANCH,
    )
    context.calibrated_branch = CALIBRATED
    return context


@pytest.fixture
def git_calls(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    calls: list[list[str]] = []

    def record(args: list[str], **_kwargs: object) -> SimpleNamespace:
        calls.append(list(args))
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(calibrate_sync, "run_git", record)
    return calls


def _pr_state(state: str):
    return lambda _context: (state, 573)


def test_a_merged_pr_publishes_only_the_calibrated_branch(tmp_path, monkeypatch, git_calls):
    monkeypatch.setattr(calibrate_sync, "_read_pr_state", _pr_state("MERGED"))
    context = _context(tmp_path)

    assert publish_calibration(context) is True

    assert git_calls == [["push", "-u", "origin", CALIBRATED]]
    assert [line for line in context.logs if line.endswith(FOLLOW_UP_LINE)] != []
    assert getattr(context, _MERGED_FOLLOW_UP_ATTR, None) == {
        "pr_number": 573,
        "calibrated_branch": CALIBRATED,
        "report_path": REPORT_PATH,
    }


def test_an_open_pr_keeps_the_existing_publish_sequence(tmp_path, monkeypatch, git_calls):
    monkeypatch.setattr(calibrate_sync, "_read_pr_state", _pr_state("OPEN"))
    context = _context(tmp_path)

    assert publish_calibration(context) is True

    assert git_calls == OPEN_PUBLISH_SEQUENCE
    assert getattr(context, _MERGED_FOLLOW_UP_ATTR, None) is None


def test_a_failed_pr_state_read_keeps_the_existing_publish_sequence(tmp_path, monkeypatch, git_calls):
    def failing_read(*_args: object, **_kwargs: object) -> dict:
        raise RuntimeError("gh exploded")

    monkeypatch.setattr(calibrate_sync, "check_pr_mergeability", failing_read)
    context = _context(tmp_path)

    assert publish_calibration(context) is True

    assert git_calls == OPEN_PUBLISH_SEQUENCE
    assert getattr(context, _MERGED_FOLLOW_UP_ATTR, None) is None
    assert any("could not read the PR state" in line for line in context.logs)


def _run_stage(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state: str) -> tuple[object, dict[str, list]]:
    calls: dict[str, list] = {
        "final_head_ci": [],
        "deferred_ledger_push": [],
        "reverify_pushed": [],
        "superseded": [],
    }
    outcome = SimpleNamespace(report_dict={}, promoted_candidates=[], reconciliation=None)
    green = {"state": "success", "failed_checks": [], "ci_wait": None}

    def reverify(_context, _repo, _record, pushed):
        calls["reverify_pushed"].append(pushed)
        return {"verdict": "green"}

    monkeypatch.setattr(calibrate_sync, "_read_pr_state", _pr_state(state))
    monkeypatch.setattr(calibrate_stage, "_stage5_conflict_gate", lambda _context: None)
    monkeypatch.setattr(calibrate_stage, "stage5_merged_head_gate", lambda _context, **_keywords: (None, None))
    monkeypatch.setattr(calibrate_stage, "_prepare_execution_branch", lambda *_args: (None, "a" * 40, False))
    monkeypatch.setattr(calibrate_stage, "run_stage5", lambda *_args: outcome)
    monkeypatch.setattr(
        calibrate_stage, "_supersede_stale_warning", lambda *_args: calls["superseded"].append(_args) or {}
    )
    monkeypatch.setattr(
        calibrate_stage, "check_final_head_ci", lambda *args: calls["final_head_ci"].append(args) or green
    )
    monkeypatch.setattr(calibrate_stage, "reverify_and_report", reverify)
    monkeypatch.setattr(
        calibrate_stage, "_push_deferred_ledger_commits", lambda context: calls["deferred_ledger_push"].append(context)
    )
    return calibrate_stage.run_calibrate_stage(_context(tmp_path)), calls


def test_stage5_on_a_merged_pr_is_a_clean_finish_with_a_follow_up(tmp_path, monkeypatch, git_calls):
    result, calls = _run_stage(tmp_path, monkeypatch, "MERGED")

    assert result.status == StageStatus.SUCCESS
    assert result.payload["pr_merged"] is True
    assert result.payload["calibration_follow_up"] == {
        "pr_number": 573,
        "calibrated_branch": CALIBRATED,
        "report_path": REPORT_PATH,
    }
    assert result.payload["final_head_ci"]["state"] == "skipped"
    assert result.payload["final_head_ci"]["reason"] == "PR already merged; the execution branch was not pushed"
    assert result.payload["stale_warning"] is None
    assert calls == {"final_head_ci": [], "deferred_ledger_push": [], "reverify_pushed": [False], "superseded": []}
    assert git_calls == [["push", "-u", "origin", CALIBRATED]]


def test_stage5_on_an_open_pr_checks_final_head_ci_and_pushes_deferred_ledger_commits(tmp_path, monkeypatch, git_calls):
    result, calls = _run_stage(tmp_path, monkeypatch, "OPEN")

    assert result.status == StageStatus.SUCCESS
    assert result.payload["pr_merged"] is False
    assert result.payload["calibration_follow_up"] is None
    assert len(calls["final_head_ci"]) == 1
    assert len(calls["deferred_ledger_push"]) == 1
    assert calls["reverify_pushed"] == [True]
    assert len(calls["superseded"]) == 1
    assert git_calls == OPEN_PUBLISH_SEQUENCE
