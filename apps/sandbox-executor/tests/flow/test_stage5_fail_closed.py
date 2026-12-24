from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import sandbox_executor.flow.pipeline as pipeline
import sandbox_executor.flow.review_restart as review_restart
import sandbox_executor.flow.stages.calibrate as calibrate_stage
from sandbox_executor.flow import FlowContext, FlowStage, PipelineEngine, StageResult, StageStatus
from sandbox_executor.flow.end_of_flow_sync import EndOfFlowSyncResult
from sandbox_executor.flow.github.ci_reverify import approved_head_of
from sandbox_executor.flow.review.merged_head_resume import resumed_restart
from sandbox_executor.flow_guard import SKIP_PUSH_DISPATCH_ERROR, calibrate_prerequisite_error, pre_run_guard_error

APPROVED_COMMIT = "a" * 40
REFUSAL_PREFIX = "Cannot start at stage 'calibrate':"
EXECUTE_CLAUSE = "the execute stage did not succeed"
REVIEW_CLAUSE = "the review stage did not reach consensus approval"
NO_COMMIT_CLAUSE = "the review consensus records no approved commit"
PENDING_RERUN_MARKERS = ("withdrawn", "pipeline_defect")
SENTINEL_CHECKPOINT = "checkpoint of the unreviewed run"
CLEAN_END_OF_FLOW = EndOfFlowSyncResult(clean=True)


def _context(tmp_path: Path, **overrides: Any) -> FlowContext:
    return FlowContext(
        repo_dir=str(tmp_path),
        intent_data={
            "slug": "stage5-fail-closed",
            "goal": "Refuse an unreviewed calibrate start",
            "target_branch": "main",
        },
        execution_branch="I-1-stage5/P-1/E-1/_",
        **overrides,
    )


def _review(status: StageStatus = StageStatus.APPROVED, **consensus_overrides: Any) -> StageResult:
    consensus = {
        "approved": status == StageStatus.APPROVED,
        "target_commit": APPROVED_COMMIT,
        "iterations": 1,
        **consensus_overrides,
    }
    return StageResult(stage=FlowStage.REVIEW, status=status, payload={"consensus": consensus})


def _reviewed_context(tmp_path: Path, **overrides: Any) -> FlowContext:
    context = _context(tmp_path, **overrides)
    context.stage_results["execute"] = StageResult(stage=FlowStage.EXECUTE, status=StageStatus.SUCCESS)
    context.stage_results["review"] = _review()
    return context


def _pending_rerun_context(tmp_path: Path, marker: str, execute_status: StageStatus) -> FlowContext:
    context = _context(tmp_path)
    context.stage_results["execute"] = StageResult(stage=FlowStage.EXECUTE, status=execute_status)
    context.stage_results["review"] = _review(approved=False, **{marker: {"merged_head": "b" * 40}})
    return context


@pytest.mark.parametrize("start_stage", ["calibrate", FlowStage.CALIBRATE])
def test_a_reviewed_flow_may_start_at_calibrate(tmp_path: Path, start_stage: str) -> None:
    context = _reviewed_context(tmp_path)

    assert calibrate_prerequisite_error(context, start_stage) is None
    assert approved_head_of(context) == APPROVED_COMMIT


@pytest.mark.parametrize("status", [StageStatus.FAILED, StageStatus.RUNNING, StageStatus.SKIPPED])
def test_an_execute_stage_that_did_not_succeed_is_named_with_its_status(tmp_path: Path, status: StageStatus) -> None:
    context = _reviewed_context(tmp_path)
    context.stage_results["execute"] = StageResult(stage=FlowStage.EXECUTE, status=status)

    error = calibrate_prerequisite_error(context, "calibrate")

    assert error is not None and error.startswith(REFUSAL_PREFIX)
    assert f"{EXECUTE_CLAUSE} (recorded status: {status.value})" in error
    assert REVIEW_CLAUSE not in error and NO_COMMIT_CLAUSE not in error


def test_a_flow_with_nothing_recorded_names_both_prerequisites(tmp_path: Path) -> None:
    error = calibrate_prerequisite_error(_context(tmp_path), "calibrate")

    assert error is not None and error.startswith(REFUSAL_PREFIX)
    assert f"{EXECUTE_CLAUSE} (recorded status: not recorded)" in error
    assert f"{REVIEW_CLAUSE} (recorded status: not recorded)" in error
    assert "--from-stage review" in error and "nothing was calibrated or pushed" in error.lower()


@pytest.mark.parametrize("status", [StageStatus.FAILED, StageStatus.HALTED_FOR_HUMAN])
def test_a_review_that_did_not_approve_is_named_with_its_status(tmp_path: Path, status: StageStatus) -> None:
    context = _reviewed_context(tmp_path)
    context.stage_results["review"] = _review(status)

    error = calibrate_prerequisite_error(context, "calibrate")

    assert error is not None and error.startswith(REFUSAL_PREFIX)
    assert f"{REVIEW_CLAUSE} (recorded status: {status.value})" in error
    assert EXECUTE_CLAUSE not in error


@pytest.mark.parametrize("target_commit", [None, "", "   ", "HEAD"])
def test_a_consensus_without_an_approved_commit_is_refused(tmp_path: Path, target_commit: str | None) -> None:
    context = _reviewed_context(tmp_path)
    context.stage_results["review"] = _review(target_commit=target_commit)

    error = calibrate_prerequisite_error(context, "calibrate")

    assert error is not None and f"{NO_COMMIT_CLAUSE} (recorded status: approved)" in error
    assert EXECUTE_CLAUSE not in error
    assert approved_head_of(context) is None


def test_an_approved_status_with_an_unapproved_consensus_is_refused(tmp_path: Path) -> None:
    context = _reviewed_context(tmp_path)
    context.stage_results["review"] = _review(approved=False)

    error = calibrate_prerequisite_error(context, "calibrate")

    assert error is not None and f"{REVIEW_CLAUSE} (recorded status: approved)" in error


@pytest.mark.parametrize("start_stage", [None, "intent", "plan", "execute", "review", FlowStage.REVIEW])
def test_other_start_stages_are_not_checked(tmp_path: Path, start_stage: str | None) -> None:
    assert calibrate_prerequisite_error(_context(tmp_path), start_stage) is None


def test_a_dry_run_calibrate_start_is_not_checked(tmp_path: Path) -> None:
    assert calibrate_prerequisite_error(_context(tmp_path, dry_run=True), "calibrate") is None


@pytest.mark.parametrize("marker", PENDING_RERUN_MARKERS)
def test_a_pending_stage4_rerun_keeps_the_calibrate_start_open(tmp_path: Path, marker: str) -> None:
    context = _pending_rerun_context(tmp_path, marker, StageStatus.SUCCESS)

    assert calibrate_prerequisite_error(context, "calibrate") is None


@pytest.mark.parametrize("marker", PENDING_RERUN_MARKERS)
def test_a_pending_stage4_rerun_still_needs_a_successful_execute_stage(tmp_path: Path, marker: str) -> None:
    context = _pending_rerun_context(tmp_path, marker, StageStatus.FAILED)

    error = calibrate_prerequisite_error(context, "calibrate")

    assert error is not None and f"{EXECUTE_CLAUSE} (recorded status: failed)" in error
    assert REVIEW_CLAUSE not in error and NO_COMMIT_CLAUSE not in error


@pytest.mark.parametrize("marker", PENDING_RERUN_MARKERS)
@pytest.mark.parametrize("value", [True, {}, [], "withdrawn"], ids=["flag", "empty record", "empty list", "text"])
def test_a_rerun_marker_that_is_not_a_record_does_not_open_the_calibrate_start(
    tmp_path: Path, marker: str, value: object
) -> None:
    context = _reviewed_context(tmp_path)
    context.stage_results["review"] = _review(approved=False, **{marker: value})

    error = calibrate_prerequisite_error(context, "calibrate")

    assert error is not None and REVIEW_CLAUSE in error
    assert resumed_restart(context, "calibrate") is None


def test_the_pre_run_guard_checks_calibrate_prerequisites_after_its_other_checks(tmp_path: Path) -> None:
    unreviewed = _context(tmp_path)

    assert pre_run_guard_error(unreviewed) is None
    assert pre_run_guard_error(unreviewed, None, "review") is None
    refusal = pre_run_guard_error(unreviewed, None, "calibrate")
    assert refusal is not None and refusal.startswith(REFUSAL_PREFIX)
    assert pre_run_guard_error(unreviewed, lambda _worktree: "worktree problem", "calibrate") == "worktree problem"
    assert pre_run_guard_error(_context(tmp_path, skip_push=True), None, "calibrate") == SKIP_PUSH_DISPATCH_ERROR


UNMET_STAGE_RESULTS = {
    "execute failed": {"execute": StageResult(stage=FlowStage.EXECUTE, status=StageStatus.FAILED), "review": _review()},
    "execute missing": {"review": _review()},
    "review failed": {
        "execute": StageResult(stage=FlowStage.EXECUTE, status=StageStatus.SUCCESS),
        "review": _review(StageStatus.FAILED),
    },
    "review missing": {"execute": StageResult(stage=FlowStage.EXECUTE, status=StageStatus.SUCCESS)},
    "no approved commit": {
        "execute": StageResult(stage=FlowStage.EXECUTE, status=StageStatus.SUCCESS),
        "review": _review(target_commit=""),
    },
}


@pytest.mark.parametrize("stage_results", UNMET_STAGE_RESULTS.values(), ids=UNMET_STAGE_RESULTS.keys())
def test_the_engine_refuses_an_unqualified_calibrate_start_without_side_effects(
    tmp_path: Path,
    stage_results: dict[str, StageResult],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    context = _context(tmp_path)
    context.stage_results.update(stage_results)
    checkpoint = tmp_path / "checkpoint.json"
    checkpoint.write_text(SENTINEL_CHECKPOINT)
    calls: list[str] = []

    monkeypatch.setattr(pipeline, "run_calibrate_stage", lambda *_args, **_kwargs: calls.append("calibrate"))
    monkeypatch.setattr(pipeline, "run_review_stage", lambda *_args, **_kwargs: calls.append("review"))
    monkeypatch.setattr(pipeline, "finish_flow", lambda *_args, **_kwargs: calls.append("finish"))
    PipelineEngine(context, from_stage="calibrate", checkpoint_path=str(checkpoint)).run()

    assert calls == []
    refused = context.stage_results["calibrate"]
    assert refused.status == StageStatus.FAILED
    assert REFUSAL_PREFIX in str(refused.error)
    assert checkpoint.read_text() == SENTINEL_CHECKPOINT
    assert any("Pipeline halted due to failure in stage 'calibrate'" in line for line in context.logs)
    assert not any("completed successfully" in line for line in context.logs)


def test_the_engine_calibrates_a_reviewed_flow_started_at_calibrate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    context = _reviewed_context(tmp_path)
    calibrated = StageResult(stage=FlowStage.CALIBRATE, status=StageStatus.SUCCESS)
    calibrate_calls = 0
    review_calls = 0

    def fake_calibrate(*_args: Any, **_kwargs: Any) -> StageResult:
        nonlocal calibrate_calls
        calibrate_calls += 1
        return calibrated

    def fake_review(*_args: Any, **_kwargs: Any) -> StageResult:
        nonlocal review_calls
        review_calls += 1
        return _review()

    monkeypatch.setattr(pipeline, "run_calibrate_stage", fake_calibrate)
    monkeypatch.setattr(pipeline, "run_review_stage", fake_review)
    monkeypatch.setattr(pipeline, "finish_flow", lambda *_args, **_kwargs: CLEAN_END_OF_FLOW)
    PipelineEngine(context, from_stage="calibrate", checkpoint_path=str(tmp_path / "checkpoint.json")).run()

    assert calibrate_calls == 1
    assert review_calls == 0
    assert context.stage_results["calibrate"].status == StageStatus.SUCCESS


@pytest.mark.parametrize("marker", PENDING_RERUN_MARKERS)
def test_the_engine_reruns_stage4_before_calibrating_a_pending_rerun(
    tmp_path: Path,
    marker: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    context = _pending_rerun_context(tmp_path, marker, StageStatus.SUCCESS)
    stages_run: list[str] = []

    def approve_again(_context: FlowContext) -> StageResult:
        stages_run.append("review")
        return _review()

    def calibrate(_context: FlowContext, _merged_head_ci: dict[str, Any] | None = None) -> StageResult:
        stages_run.append("calibrate")
        return StageResult(stage=FlowStage.CALIBRATE, status=StageStatus.SUCCESS)

    monkeypatch.setattr(pipeline, "run_review_stage", approve_again)
    monkeypatch.setattr(calibrate_stage, "_stage5_conflict_gate", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(calibrate_stage, "_calibrate_execution_branch", calibrate)
    monkeypatch.setattr(review_restart, "_execution_head", lambda *_args, **_kwargs: APPROVED_COMMIT)
    monkeypatch.setattr(pipeline, "finish_flow", lambda *_args, **_kwargs: CLEAN_END_OF_FLOW)
    PipelineEngine(context, from_stage="calibrate", checkpoint_path=str(tmp_path / "checkpoint.json")).run()

    assert stages_run == ["review", "calibrate"]
    assert context.stage_results["calibrate"].status == StageStatus.SUCCESS
