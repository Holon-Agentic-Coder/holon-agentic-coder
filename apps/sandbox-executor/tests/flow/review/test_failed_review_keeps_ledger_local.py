from __future__ import annotations

import pytest
from sandbox_executor.flow.context import FlowStage, StageResult, StageStatus
from sandbox_executor.flow.review import ledger_commit
from sandbox_executor.quota_park import PAYLOAD_KEY
from sandbox_executor.worktree_head import restore_branch

from tests.flow.helpers import _git
from tests.review_flow_repo import added_rows, append_row, flow_worktree_copy
from tests.review_loop_stubs import EXEC_REF, EXEC_TARGET, execution_context
from tests.shallow_wrapper_helpers import assert_log_lines

FAILED_STAY_LOCAL_LINE = "Ledger rows stay local after a failed Stage 4 until the resumed run's next push."
QUOTA_STAY_LOCAL_LINE = "Ledger rows stay local while Stage 4 waits for a quota reset."
STAY_LOCAL_PREFIX = "Ledger rows stay local"


def _row_ids(work, rev: str = "HEAD") -> list[str]:
    return [row["execution_id"] for row in added_rows(work, rev)]


def test_a_failed_stage_4_commits_its_rows_locally_and_pushes_nothing(tmp_path, tmp_path_factory):
    origin, work = flow_worktree_copy(tmp_path_factory, tmp_path)
    before = _git(origin, "rev-parse", EXEC_REF)
    append_row(work, {"execution_id": "E-failed"})
    context = execution_context(repo_dir=str(work))

    failed = StageResult(stage=FlowStage.REVIEW, status=StageStatus.FAILED)
    ledger_commit._close_review_stage(context, [EXEC_TARGET], restore_branch, failed)

    assert _git(work, "status", "--porcelain") == ""
    assert _git(work, "log", "-1", "--format=%s").startswith("chore(review): record review ledger rows")
    assert _git(work, "rev-parse", "HEAD") != before
    assert _git(origin, "rev-parse", EXEC_REF) == before
    assert _row_ids(work) == ["E-failed"]
    assert_log_lines(context.logs, FAILED_STAY_LOCAL_LINE, absent=[QUOTA_STAY_LOCAL_LINE])


def test_the_resumed_runs_next_push_carries_the_failed_stage_rows(tmp_path, tmp_path_factory):
    origin, work = flow_worktree_copy(tmp_path_factory, tmp_path)
    append_row(work, {"execution_id": "E-failed"})
    failed = StageResult(stage=FlowStage.REVIEW, status=StageStatus.FAILED)
    ledger_commit._close_review_stage(execution_context(repo_dir=str(work)), [EXEC_TARGET], restore_branch, failed)
    stay_local_sha = _git(work, "rev-parse", "HEAD")

    append_row(work, {"execution_id": "E-resumed"})
    commit = ledger_commit._commit_pending_ledger_rows(execution_context(repo_dir=str(work)), 2)

    assert commit is not None and commit.pushed
    assert _git(origin, "rev-parse", EXEC_REF) == commit.sha == _git(work, "rev-parse", "HEAD")
    assert _git(work, "rev-parse", "HEAD^") == stay_local_sha
    assert _row_ids(work, "HEAD^") == ["E-failed"]
    assert _row_ids(work) == ["E-resumed"]


def test_a_failed_stage_4_still_pushes_an_approved_unpushed_resolver_head(tmp_path, tmp_path_factory):
    origin, work = flow_worktree_copy(tmp_path_factory, tmp_path)
    (work / "src" / "app.py").write_text("x = 4\n", encoding="utf-8")
    _git(work, "commit", "-q", "-am", "fix(review): apply approved fix")
    fix_sha = _git(work, "rev-parse", "HEAD")
    context = execution_context(repo_dir=str(work))
    ledger_commit._set_review_push_batching(context, True)
    ledger_commit._record_approved_unpushed_head(context, fix_sha)
    append_row(work, {"execution_id": "E-approved"})

    failed = StageResult(stage=FlowStage.REVIEW, status=StageStatus.FAILED)
    ledger_commit._close_review_stage(context, [EXEC_TARGET], restore_branch, failed)

    assert _git(origin, "rev-parse", EXEC_REF) == _git(work, "rev-parse", "HEAD")
    assert _git(work, "rev-parse", "HEAD^") == fix_sha
    assert_log_lines(context.logs, absent=[STAY_LOCAL_PREFIX])


def test_a_quota_parked_stage_4_keeps_the_quota_wording(tmp_path, tmp_path_factory):
    origin, work = flow_worktree_copy(tmp_path_factory, tmp_path)
    before = _git(origin, "rev-parse", EXEC_REF)
    append_row(work, {"execution_id": "E-parked"})
    context = execution_context(repo_dir=str(work))
    parked = StageResult(
        stage=FlowStage.REVIEW,
        status=StageStatus.FAILED,
        payload={PAYLOAD_KEY: {"stage": "review", "resume_after": "2026-12-10T00:00:00Z"}},
    )

    ledger_commit._close_review_stage(context, [EXEC_TARGET], restore_branch, parked)

    assert _git(origin, "rev-parse", EXEC_REF) == before
    assert any(line.endswith(f"] [Review Loop] {QUOTA_STAY_LOCAL_LINE}") for line in context.logs)
    assert_log_lines(context.logs, absent=[FAILED_STAY_LOCAL_LINE])


@pytest.mark.parametrize(
    ("review_result", "context_kwargs"),
    [
        (StageResult(stage=FlowStage.REVIEW, status=StageStatus.HALTED_FOR_HUMAN), {}),
        (StageResult(stage=FlowStage.REVIEW, status=StageStatus.SKIPPED), {}),
        (None, {}),
        (StageResult(stage=FlowStage.REVIEW, status=StageStatus.APPROVED), {"skip_calibrate": True}),
        (StageResult(stage=FlowStage.REVIEW, status=StageStatus.APPROVED), {"auto_calibrate": False}),
    ],
    ids=["halted", "skipped", "missing-result", "approved-skip-calibrate", "approved-no-auto-calibrate"],
)
def test_a_stage_4_exit_that_is_not_failed_still_pushes_its_rows(
    tmp_path, tmp_path_factory, review_result, context_kwargs
):
    origin, work = flow_worktree_copy(tmp_path_factory, tmp_path)
    before = _git(origin, "rev-parse", EXEC_REF)
    append_row(work, {"execution_id": "E-exit"})
    context = execution_context(repo_dir=str(work), **context_kwargs)

    ledger_commit._close_review_stage(context, [EXEC_TARGET], restore_branch, review_result)

    assert _git(origin, "rev-parse", EXEC_REF) == _git(work, "rev-parse", "HEAD") != before
    assert _row_ids(work) == ["E-exit"]
    assert_log_lines(context.logs, absent=[STAY_LOCAL_PREFIX])


def test_an_approved_stage_4_that_stage_5_follows_defers_its_rows(tmp_path, tmp_path_factory):
    origin, work = flow_worktree_copy(tmp_path_factory, tmp_path)
    before = _git(origin, "rev-parse", EXEC_REF)
    append_row(work, {"execution_id": "E-approved"})
    context = execution_context(repo_dir=str(work))

    approved = StageResult(stage=FlowStage.REVIEW, status=StageStatus.APPROVED)
    ledger_commit._close_review_stage(context, [EXEC_TARGET], restore_branch, approved)

    assert _git(origin, "rev-parse", EXEC_REF) == before
    assert _git(work, "status", "--porcelain") == ""
    assert _row_ids(work) == ["E-approved"]
    assert_log_lines(context.logs, absent=[STAY_LOCAL_PREFIX])
