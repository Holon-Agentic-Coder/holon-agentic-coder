from __future__ import annotations

from sandbox_executor.flow import FlowContext
from sandbox_executor.flow.context import FlowStage, StageResult, StageStatus
from sandbox_executor.flow.review import ledger_commit
from sandbox_executor.quota_park import PAYLOAD_KEY
from sandbox_executor.worktree_head import restore_branch

from tests.flow.helpers import _git
from tests.review_flow_repo import added_rows, append_row, flow_worktree_copy
from tests.review_loop_stubs import EXEC_TARGET

STAY_LOCAL_LINE = "Ledger rows stay local while Stage 4 waits for a quota reset."


def _context(work) -> FlowContext:
    return FlowContext(repo_dir=str(work), execution_branch=EXEC_TARGET)


def _origin_tip(origin) -> str:
    return _git(origin, "rev-parse", f"refs/heads/{EXEC_TARGET}")


def _review_result(parked: bool) -> StageResult:
    payload = {PAYLOAD_KEY: {"stage": "review", "resume_after": "2026-12-10T00:00:00Z"}} if parked else {}
    return StageResult(stage=FlowStage.REVIEW, status=StageStatus.FAILED, payload=payload)


def _logged_stay_local(context: FlowContext) -> bool:
    return any(STAY_LOCAL_LINE in line for line in context.logs)


def test_a_quota_parked_stage_4_commits_the_rows_locally_and_the_next_push_carries_them(tmp_path, tmp_path_factory):
    origin, work = flow_worktree_copy(tmp_path_factory, tmp_path)
    before = _origin_tip(origin)
    append_row(work, {"execution_id": "E-parked"})
    parked_context = _context(work)

    ledger_commit._close_review_stage(parked_context, [EXEC_TARGET], restore_branch, _review_result(parked=True))

    parked_sha = _git(work, "rev-parse", "HEAD")
    assert _git(work, "status", "--porcelain") == ""
    assert _git(work, "log", "-1", "--format=%s").startswith("chore(review): record review ledger rows")
    assert parked_sha != before
    assert _origin_tip(origin) == before
    assert _logged_stay_local(parked_context)

    append_row(work, {"execution_id": "E-resumed"})
    commit = ledger_commit._commit_pending_ledger_rows(_context(work), 2)

    assert commit is not None and commit.pushed
    assert _origin_tip(origin) == commit.sha == _git(work, "rev-parse", "HEAD")
    assert _git(work, "rev-parse", "HEAD^") == parked_sha
    assert [row["execution_id"] for row in added_rows(work, "HEAD^")] == ["E-parked"]
    assert [row["execution_id"] for row in added_rows(work)] == ["E-resumed"]


def test_a_failed_stage_4_without_a_quota_park_still_pushes_its_rows(tmp_path, tmp_path_factory):
    origin, work = flow_worktree_copy(tmp_path_factory, tmp_path)
    append_row(work, {"execution_id": "E-failed"})
    context = _context(work)

    ledger_commit._close_review_stage(context, [EXEC_TARGET], restore_branch, _review_result(parked=False))

    assert _origin_tip(origin) == _git(work, "rev-parse", "HEAD")
    assert [row["execution_id"] for row in added_rows(work)] == ["E-failed"]
    assert not _logged_stay_local(context)


def test_a_quota_parked_stage_4_still_pushes_an_approved_unpushed_resolver_head(tmp_path, tmp_path_factory):
    origin, work = flow_worktree_copy(tmp_path_factory, tmp_path)
    (work / "src" / "app.py").write_text("x = 4\n", encoding="utf-8")
    _git(work, "commit", "-q", "-am", "fix(review): apply approved fix")
    fix_sha = _git(work, "rev-parse", "HEAD")
    context = _context(work)
    ledger_commit._set_review_push_batching(context, True)
    ledger_commit._record_approved_unpushed_head(context, fix_sha)
    append_row(work, {"execution_id": "E-approved"})

    ledger_commit._close_review_stage(context, [EXEC_TARGET], restore_branch, _review_result(parked=True))

    assert _origin_tip(origin) == _git(work, "rev-parse", "HEAD")
    assert _git(work, "rev-parse", "HEAD^") == fix_sha
    assert not _logged_stay_local(context)
