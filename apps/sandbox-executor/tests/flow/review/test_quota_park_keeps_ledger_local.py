from __future__ import annotations

from sandbox_executor.flow.context import FlowStage, StageResult, StageStatus
from sandbox_executor.flow.review import ledger_commit
from sandbox_executor.quota_park import PAYLOAD_KEY
from sandbox_executor.worktree_head import restore_branch

from tests.flow.helpers import _git
from tests.review_flow_repo import added_rows, append_row, flow_worktree_copy
from tests.review_loop_stubs import EXEC_REF, EXEC_TARGET, execution_context
from tests.shallow_wrapper_helpers import assert_log_lines

STAY_LOCAL_LINE = "Ledger rows stay local while Stage 4 waits for a quota reset."


def _parked_review_result() -> StageResult:
    payload = {PAYLOAD_KEY: {"stage": "review", "resume_after": "2026-12-10T00:00:00Z"}}
    return StageResult(stage=FlowStage.REVIEW, status=StageStatus.FAILED, payload=payload)


def test_a_quota_parked_stage_4_commits_the_rows_locally_and_the_next_push_carries_them(tmp_path, tmp_path_factory):
    origin, work = flow_worktree_copy(tmp_path_factory, tmp_path)
    before = _git(origin, "rev-parse", EXEC_REF)
    append_row(work, {"execution_id": "E-parked"})
    parked_context = execution_context(repo_dir=str(work))

    ledger_commit._close_review_stage(parked_context, [EXEC_TARGET], restore_branch, _parked_review_result())

    parked_sha = _git(work, "rev-parse", "HEAD")
    assert _git(work, "status", "--porcelain") == ""
    assert _git(work, "log", "-1", "--format=%s").startswith("chore(review): record review ledger rows")
    assert parked_sha != before
    assert _git(origin, "rev-parse", EXEC_REF) == before
    assert_log_lines(parked_context.logs, STAY_LOCAL_LINE)

    append_row(work, {"execution_id": "E-resumed"})
    commit = ledger_commit._commit_pending_ledger_rows(execution_context(repo_dir=str(work)), 2)

    assert commit is not None and commit.pushed
    assert _git(origin, "rev-parse", EXEC_REF) == commit.sha == _git(work, "rev-parse", "HEAD")
    assert _git(work, "rev-parse", "HEAD^") == parked_sha
    assert [row["execution_id"] for row in added_rows(work, "HEAD^")] == ["E-parked"]
    assert [row["execution_id"] for row in added_rows(work)] == ["E-resumed"]


def test_a_quota_parked_stage_4_still_pushes_an_approved_unpushed_resolver_head(tmp_path, tmp_path_factory):
    origin, work = flow_worktree_copy(tmp_path_factory, tmp_path)
    (work / "src" / "app.py").write_text("x = 4\n", encoding="utf-8")
    _git(work, "commit", "-q", "-am", "fix(review): apply approved fix")
    fix_sha = _git(work, "rev-parse", "HEAD")
    context = execution_context(repo_dir=str(work))
    ledger_commit._set_review_push_batching(context, True)
    ledger_commit._record_approved_unpushed_head(context, fix_sha)
    append_row(work, {"execution_id": "E-approved"})

    ledger_commit._close_review_stage(context, [EXEC_TARGET], restore_branch, _parked_review_result())

    assert _git(origin, "rev-parse", EXEC_REF) == _git(work, "rev-parse", "HEAD")
    assert _git(work, "rev-parse", "HEAD^") == fix_sha
    assert_log_lines(context.logs, absent=[STAY_LOCAL_LINE])
