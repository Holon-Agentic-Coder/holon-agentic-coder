from __future__ import annotations

import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_executor.flow import FlowContext, FlowStage, StageResult, StageStatus
from sandbox_executor.flow.review.merged_head_gate import MergedHeadSeams
from sandbox_executor.flow.review_restart import NO_APPROVAL, stage5_merged_head_gate
from sandbox_executor.flow.stages import calibrate as calibrate_stage

from tests.calibrate_scenarios import (
    SYNC_CALIBRATED,
    SYNC_EXEC,
    approve_execution_head,
    build_sync_repos,
    own_copy,
    run_sync_git,
)
from tests.repo_templates import shared_template

OLD_PASS_THROUGH = f"Merged-head CI gate skipped: {NO_APPROVAL}"
APPROVED = "a" * 40


@pytest.fixture(scope="session")
def execution_repos_template(tmp_path_factory: pytest.TempPathFactory, hermetic_git_config: str) -> SimpleNamespace:
    root, built = shared_template(tmp_path_factory, "stage5-no-approval-template", build_sync_repos)
    return SimpleNamespace(root=root, repos=built)


def _branch_heads(repos: SimpleNamespace) -> tuple[str, str]:
    local = run_sync_git(repos.host, "rev-parse", f"refs/heads/{SYNC_EXEC}")
    return local, run_sync_git(repos.origin, "rev-parse", f"refs/heads/{SYNC_EXEC}")


def _run_stage5(ctx: FlowContext, monkeypatch: pytest.MonkeyPatch) -> tuple[StageResult, list[tuple[Any, ...]]]:
    calibrated = StageResult(stage=FlowStage.CALIBRATE, status=StageStatus.SUCCESS)
    calls: list[tuple[Any, ...]] = []

    def record_calibrate(*args: Any, **_kwargs: Any) -> StageResult:
        calls.append(args)
        return calibrated

    monkeypatch.setattr(calibrate_stage, "_stage5_conflict_gate", lambda *_a, **_kw: None)
    monkeypatch.setattr(calibrate_stage, "_calibrate_execution_branch", record_calibrate)
    return calibrate_stage.run_calibrate_stage(ctx), calls


def test_stage5_without_an_approval_calibrates_commits_and_pushes_nothing(
    execution_repos_template: SimpleNamespace,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    caplog.set_level(logging.INFO)
    repos = own_copy(execution_repos_template, tmp_path)
    ctx = FlowContext(target_worktree=str(repos.host), execution_branch=SYNC_EXEC, agent="a", model="m")
    heads_before = _branch_heads(repos)

    result, calls = _run_stage5(ctx, monkeypatch)

    assert (result.status, result.stage) == (StageStatus.FAILED, FlowStage.CALIBRATE)
    assert "no Stage 4 approval recorded" in result.error and "nothing was calibrated or pushed" in result.error
    assert "Run the review stage first" in result.error
    assert result.payload["merged_head_ci"]["state"] != "skipped"
    assert calls == []
    assert _branch_heads(repos) == heads_before
    assert run_sync_git(repos.host, "branch", "--list", SYNC_CALIBRATED) == ""
    assert OLD_PASS_THROUGH not in caplog.text and OLD_PASS_THROUGH not in "\n".join(ctx.logs)


def test_stage5_with_an_approval_at_the_execution_head_still_calibrates(
    execution_repos_template: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repos = own_copy(execution_repos_template, tmp_path)
    ctx = FlowContext(target_worktree=str(repos.host), execution_branch=SYNC_EXEC, agent="a", model="m")
    approve_execution_head(ctx, repos.host, SYNC_EXEC)

    result, calls = _run_stage5(ctx, monkeypatch)

    assert result.status is StageStatus.SUCCESS
    assert len(calls) == 1
    assert calls[0][1]["state"] == "stage4"


@pytest.mark.parametrize(
    ("flags", "reason"),
    [
        ({"dry_run": True}, "dry run"),
        ({"skip_push": True}, "push skipped"),
        ({"execution_branch": None}, "no execution branch"),
    ],
)
def test_runs_that_publish_nothing_keep_the_skipped_record_without_an_approval(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, flags: dict[str, Any], reason: str
) -> None:
    caplog.set_level(logging.INFO)
    ctx = FlowContext(repo_dir=str(tmp_path), **{"execution_branch": SYNC_EXEC, **flags})

    stopped, record = stage5_merged_head_gate(ctx)

    assert stopped is None
    assert (record["state"], record["reason"]) == ("skipped", reason)
    assert OLD_PASS_THROUGH not in caplog.text and OLD_PASS_THROUGH not in "\n".join(ctx.logs)


@pytest.mark.parametrize(
    "consensus",
    [
        {"approved": False, "withdrawn": {"merged_head": "b" * 40, "approved_head": APPROVED}},
        {"approved": False, "pipeline_defect": {"head_sha": "b" * 40, "approved_head": APPROVED}},
    ],
)
def test_a_pending_withdrawal_or_scoped_restart_still_reenters_stage4(
    tmp_path: Path, consensus: dict[str, Any]
) -> None:
    ctx = FlowContext(repo_dir=str(tmp_path), execution_branch=SYNC_EXEC)
    ctx.stage_results["review"] = StageResult(
        stage=FlowStage.REVIEW, status=StageStatus.APPROVED, payload={"consensus": consensus}
    )

    stopped, _ = stage5_merged_head_gate(ctx)

    assert stopped is not None and stopped.status is StageStatus.SKIPPED
    assert stopped.payload["review_restart"] is True
    assert "no Stage 4 approval recorded" not in (stopped.error or "")


def test_an_approval_at_the_execution_head_relies_on_stage4_ci(tmp_path: Path) -> None:
    ctx = FlowContext(repo_dir=str(tmp_path), execution_branch=SYNC_EXEC)
    ctx.stage_results["review"] = StageResult(
        stage=FlowStage.REVIEW,
        status=StageStatus.APPROVED,
        payload={"consensus": {"approved": True, "target_commit": APPROVED}},
    )

    stopped, record = stage5_merged_head_gate(ctx, MergedHeadSeams(head_reader=lambda: APPROVED))

    assert stopped is None
    assert (record["state"], record["head_sha"]) == ("stage4", APPROVED)
