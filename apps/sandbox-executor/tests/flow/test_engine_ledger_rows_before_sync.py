from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from sandbox_executor.entrypoint import ledger_commit_retry
from sandbox_executor.flow import (
    FlowContext,
    FlowStage,
    StageResult,
    StageStatus,
    at_stage_boundary,
    review_restart,
)
from sandbox_executor.flow.calibrate_sync import restore_starting_branch
from sandbox_executor.flow.calibrate_target_sync import sync_before_calibration
from sandbox_executor.flow.review import ledger_commit
from sandbox_executor.flow.review_restart import calibrate_with_review_restart
from sandbox_executor.flow.target_sync_result import SyncBoundary
from sandbox_executor.ledger.fragments import select_ledger_commit_paths

from tests.flow.helpers import _git
from tests.flow.sync_boundary_repos import (
    APP,
    BASE,
    CLEAN_TARGET_MOVE,
    FLOW_CODE,
    LEDGER,
    TARGET_CODE,
    assert_commit_changes,
    assert_flow_branch_pushed,
    sync_work,
)
from tests.ledger_conflict_repos import FLOW_BRANCH
from tests.shallow_wrapper_helpers import assert_log_lines

OTHER = "src/other.py"
FRAGMENT = "holon-knowledge/ledger/pending/executions/E-3-z.jsonl"
FRAGMENT_BASE_ROW = json.dumps({"execution_id": "E-3-z", "action": "execution"}) + "\n"
ROUTING_ROW = json.dumps({"execution_id": "E-3-z", "action": "ACT-CIROUTE", "classification": "ci_defect"}) + "\n"
ENGINE_BASE = {**BASE, OTHER: "z = 0\n", FRAGMENT: FRAGMENT_BASE_ROW}
LEDGER_COMMIT_SUBJECT = "chore(review): record review ledger rows (before target sync)"
CALIBRATE_LEDGER_SUBJECT = "chore(review): record review ledger rows (before calibration target sync)"
RUN_EXIT_SUBJECT = "chore(review): record review ledger rows (run exit)"
DIRTY_TREE_REFUSAL = "the worktree has uncommitted tracked changes; commit them before the target sync"
CARRIED_OVER = "they are carried over"
MERGED_RED = "b" * 40
APPROVED = "a" * 40
START = "2026-12-13T00:00:00Z"
DEFERRED_TO_MERGE_QUEUE = "the move is left to the merge queue"


def _context(work: Path, **flags: bool) -> FlowContext:
    return FlowContext(
        target_worktree=str(work),
        intent_data={"intent_id": "I-1", "slug": "x", "target_branch": "main", "scope": [APP]},
        intent_branch="I-1-x/_",
        plan_branch="I-1-x/P-2-y/_",
        execution_branch=FLOW_BRANCH,
        agent="claude-agent",
        model="claude-opus-5-5",
        token_reduce=False,
        **flags,
    )


def _append(work: Path, rel: str, text: str) -> None:
    path = work / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(text)


def _status(work: Path) -> list[str]:
    branch_line_then_entries = _git(work, "status", "--porcelain", "--branch", "--untracked-files=all").splitlines()
    return branch_line_then_entries[1:]


def _commits_with_subject(work: Path, since: str, subject: str, tip: str = "HEAD") -> list[str]:
    log = _git(work, "log", "--format=%H %s", f"{since}..{tip}").splitlines()
    return [line.split(" ", 1)[0] for line in log if line.split(" ", 1)[1] == subject]


def test_ci_defect_restart_stage_start_sync_commits_the_routing_row_and_merges(
    tmp_path_factory: pytest.TempPathFactory, tmp_path: Path
) -> None:
    work = sync_work(tmp_path_factory, tmp_path, (CLEAN_TARGET_MOVE,), ENGINE_BASE)
    context = _context(work)
    head_before = _git(work, "rev-parse", "HEAD")
    _append(work, FRAGMENT, ROUTING_ROW)

    failure = at_stage_boundary(context, FlowStage.REVIEW, SyncBoundary.STAGE_START)

    assert failure is None
    (ledger_sha,) = _commits_with_subject(work, head_before, LEDGER_COMMIT_SUBJECT)
    assert _git(work, "rev-parse", f"{ledger_sha}^") == head_before
    assert_commit_changes(work, ledger_sha, [FRAGMENT])
    _git(work, "merge-base", "--is-ancestor", ledger_sha, "HEAD")
    _git(work, "merge-base", "--is-ancestor", "origin/main", "HEAD")
    assert _git(work, "show", f"HEAD:{next(iter(CLEAN_TARGET_MOVE.files))}") == "clean"
    assert _status(work) == []
    assert_flow_branch_pushed(work, tmp_path / "origin.git")


def test_resume_with_only_an_uncommitted_engine_ledger_row_passes_the_flow_start_sync(
    tmp_path_factory: pytest.TempPathFactory, tmp_path: Path
) -> None:
    work = sync_work(tmp_path_factory, tmp_path, (CLEAN_TARGET_MOVE,), ENGINE_BASE)
    context = _context(work)
    head_before = _git(work, "rev-parse", "HEAD")
    _append(work, LEDGER, json.dumps({"execution_id": "E-halted"}) + "\n")

    failure = at_stage_boundary(context, FlowStage.REVIEW, SyncBoundary.FLOW_START)

    assert failure is None
    (ledger_sha,) = _commits_with_subject(work, head_before, LEDGER_COMMIT_SUBJECT)
    assert_commit_changes(work, ledger_sha, [LEDGER])
    _git(work, "merge-base", "--is-ancestor", "origin/main", "HEAD")
    assert _status(work) == []
    assert_flow_branch_pushed(work, tmp_path / "origin.git")


def _stage_routing_row(work: Path) -> None:
    _append(work, FRAGMENT, ROUTING_ROW)
    _git(work, "add", "--", FRAGMENT)


def _assert_only_ledger_commits(work: Path, *revisions: str) -> None:
    for sha in _git(work, "rev-list", *revisions).splitlines():
        committed_paths = _git(work, "diff-tree", "--no-commit-id", "--name-only", "-r", sha).splitlines()
        assert select_ledger_commit_paths(committed_paths) == committed_paths


def _assert_staged_row_committed_and_merged(work: Path, head_before: str) -> None:
    (ledger_sha,) = _commits_with_subject(work, head_before, LEDGER_COMMIT_SUBJECT)
    assert_commit_changes(work, ledger_sha, [FRAGMENT])
    assert ROUTING_ROW.strip() in _git(work, "show", f"HEAD:{FRAGMENT}")
    _git(work, "merge-base", "--is-ancestor", "origin/main", "HEAD")
    _assert_only_ledger_commits(work, "--first-parent", "--no-merges", f"{head_before}..HEAD")
    assert _status(work) == []


def test_stage_end_sync_commits_a_staged_pending_executions_file_and_merges_the_target(
    tmp_path_factory: pytest.TempPathFactory, tmp_path: Path
) -> None:
    work = sync_work(tmp_path_factory, tmp_path, (CLEAN_TARGET_MOVE,), ENGINE_BASE)
    context = _context(work)
    head_before = _git(work, "rev-parse", "HEAD")
    _stage_routing_row(work)

    failure = at_stage_boundary(context, FlowStage.EXECUTE, SyncBoundary.STAGE_END)

    assert failure is None
    _assert_staged_row_committed_and_merged(work, head_before)


def test_execute_flow_start_resume_with_a_staged_pending_executions_file_reaches_review(
    tmp_path_factory: pytest.TempPathFactory, tmp_path: Path
) -> None:
    work = sync_work(tmp_path_factory, tmp_path, (CLEAN_TARGET_MOVE,), ENGINE_BASE)
    context = _context(work)
    head_before = _git(work, "rev-parse", "HEAD")
    _stage_routing_row(work)

    assert at_stage_boundary(context, FlowStage.EXECUTE, SyncBoundary.FLOW_START) is None
    assert at_stage_boundary(context, FlowStage.REVIEW, SyncBoundary.STAGE_START) is None

    _assert_staged_row_committed_and_merged(work, head_before)


def test_a_transient_commit_failure_in_the_sync_hook_is_retried_and_the_sync_merges(
    tmp_path_factory: pytest.TempPathFactory, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    work = sync_work(tmp_path_factory, tmp_path, (CLEAN_TARGET_MOVE,), ENGINE_BASE)
    context = _context(work)
    head_before = _git(work, "rev-parse", "HEAD")
    _stage_routing_row(work)
    real_commit_rows = ledger_commit._commit_ledger_rows
    attempts: list[str] = []

    def commit_rows_failing_once(*args: object, **kwargs: object) -> object:
        attempts.append(str(args[1]))
        if len(attempts) == 1:
            raise subprocess.CalledProcessError(128, ["git", "commit"], stderr="EAGAIN")
        return real_commit_rows(*args, **kwargs)

    sleeps: list[float] = []
    monkeypatch.setattr(ledger_commit, "_commit_ledger_rows", commit_rows_failing_once)
    monkeypatch.setattr(ledger_commit_retry, "LEDGER_COMMIT_BACKOFF", ledger_commit_retry.Backoff(sleep=sleeps.append))

    failure = at_stage_boundary(context, FlowStage.EXECUTE, SyncBoundary.STAGE_END)

    assert failure is None
    assert len(attempts) == 2
    assert sleeps == [0.5]
    _assert_staged_row_committed_and_merged(work, head_before)


def test_a_suppressed_ledger_commit_is_not_retried_in_the_sync_hook(
    tmp_path_factory: pytest.TempPathFactory, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    work = sync_work(tmp_path_factory, tmp_path, (CLEAN_TARGET_MOVE,), ENGINE_BASE)
    context = _context(work)
    setattr(context, ledger_commit._SUPPRESS_COMMIT_ATTR, True)
    _append(work, FRAGMENT, ROUTING_ROW)
    sleeps: list[float] = []
    monkeypatch.setattr(ledger_commit_retry, "LEDGER_COMMIT_BACKOFF", ledger_commit_retry.Backoff(sleep=sleeps.append))

    at_stage_boundary(context, FlowStage.EXECUTE, SyncBoundary.STAGE_END)

    assert sleeps == []


def test_a_non_engine_tracked_edit_still_blocks_and_only_the_ledger_is_committed(
    tmp_path_factory: pytest.TempPathFactory, tmp_path: Path
) -> None:
    work = sync_work(tmp_path_factory, tmp_path, (CLEAN_TARGET_MOVE,), ENGINE_BASE)
    context = _context(work)
    head_before, origin_before = _git(work, "rev-parse", "HEAD"), _git(tmp_path / "origin.git", "for-each-ref")
    (work / OTHER).write_text("z = 1\n", encoding="utf-8")
    _append(work, FRAGMENT, ROUTING_ROW)

    failure = at_stage_boundary(context, FlowStage.REVIEW, SyncBoundary.FLOW_START)

    assert failure is not None
    assert DIRTY_TREE_REFUSAL in (failure.error or "")
    assert _status(work) == [f" M {OTHER}"]
    _assert_only_ledger_commits(work, f"{head_before}..HEAD")
    assert _git(tmp_path / "origin.git", "for-each-ref") == origin_before


def test_run_exit_commits_pending_engine_rows_unpushed_and_leaves_a_clean_tree(
    tmp_path_factory: pytest.TempPathFactory, tmp_path: Path
) -> None:
    work = sync_work(tmp_path_factory, tmp_path, (CLEAN_TARGET_MOVE,), ENGINE_BASE)
    _git(work, "branch", "parked")
    context = _context(work)
    context.starting_branch = "parked"
    flow_before, origin_before = _git(work, "rev-parse", FLOW_BRANCH), _git(tmp_path / "origin.git", "for-each-ref")
    _append(work, FRAGMENT, ROUTING_ROW)

    restore_starting_branch(context)

    assert _status(work) == []
    assert _git(work, "symbolic-ref", "--short", "HEAD") == "parked"
    (exit_sha,) = _commits_with_subject(work, flow_before, RUN_EXIT_SUBJECT, FLOW_BRANCH)
    assert exit_sha == _git(work, "rev-parse", FLOW_BRANCH)
    assert_commit_changes(work, exit_sha, [FRAGMENT])
    assert _git(tmp_path / "origin.git", "for-each-ref") == origin_before
    assert_log_lines(context.logs, absent=(CARRIED_OVER,))


def test_run_exit_without_the_ledger_commit_commits_nothing(
    tmp_path_factory: pytest.TempPathFactory, tmp_path: Path
) -> None:
    work = sync_work(tmp_path_factory, tmp_path, (CLEAN_TARGET_MOVE,), ENGINE_BASE)
    _git(work, "branch", "parked")
    context = _context(work)
    context.starting_branch = "parked"
    flow_before = _git(work, "rev-parse", FLOW_BRANCH)
    _append(work, FRAGMENT, ROUTING_ROW)

    restore_starting_branch(context, commit_ledger_rows=False)

    assert _git(work, "rev-parse", FLOW_BRANCH) == flow_before
    assert _status(work) == [f" M {FRAGMENT}"]
    assert_log_lines(context.logs, absent=(CARRIED_OVER,))


def test_stage5_restore_then_run_exit_names_the_uncommitted_engine_rows(
    tmp_path_factory: pytest.TempPathFactory, tmp_path: Path
) -> None:
    work = sync_work(tmp_path_factory, tmp_path, (CLEAN_TARGET_MOVE,), ENGINE_BASE)
    _git(work, "branch", "parked")
    context = _context(work)
    context.starting_branch = "parked"
    flow_before, origin_before = _git(work, "rev-parse", FLOW_BRANCH), _git(tmp_path / "origin.git", "for-each-ref")
    _append(work, FRAGMENT, ROUTING_ROW)

    restore_starting_branch(context, commit_ledger_rows=False)
    restore_starting_branch(context)

    assert _git(work, "symbolic-ref", "--short", "HEAD") == "parked"
    assert _git(work, "rev-parse", FLOW_BRANCH) == flow_before
    assert _status(work) == [f" M {FRAGMENT}"]
    assert _git(tmp_path / "origin.git", "for-each-ref") == origin_before
    assert_log_lines(context.logs, f"after Stage 5 ({FRAGMENT}); {CARRIED_OVER}")


def test_run_exit_warning_names_only_non_engine_paths(tmp_path_factory: pytest.TempPathFactory, tmp_path: Path) -> None:
    work = sync_work(tmp_path_factory, tmp_path, (CLEAN_TARGET_MOVE,), ENGINE_BASE)
    context = _context(work)
    context.starting_branch = FLOW_BRANCH
    (work / OTHER).write_text("z = 1\n", encoding="utf-8")
    _append(work, FRAGMENT, ROUTING_ROW)

    restore_starting_branch(context)

    assert _status(work) == [f" M {OTHER}"]
    assert_log_lines(context.logs, f"after Stage 5 ({OTHER}); {CARRIED_OVER}")


def test_calibrate_boundary_sync_commits_pending_engine_rows_before_merging(
    tmp_path_factory: pytest.TempPathFactory, tmp_path: Path
) -> None:
    work = sync_work(tmp_path_factory, tmp_path, (CLEAN_TARGET_MOVE,), ENGINE_BASE)
    context = _context(work)
    head_before = _git(work, "rev-parse", "HEAD")
    _append(work, FRAGMENT, ROUTING_ROW)

    failure = at_stage_boundary(context, FlowStage.CALIBRATE, SyncBoundary.CALIBRATE)

    assert failure is None
    (ledger_sha,) = _commits_with_subject(work, head_before, LEDGER_COMMIT_SUBJECT)
    assert _git(work, "rev-parse", f"{ledger_sha}^") == head_before
    assert_commit_changes(work, ledger_sha, [FRAGMENT])
    _git(work, "merge-base", "--is-ancestor", ledger_sha, "HEAD")
    _git(work, "merge-base", "--is-ancestor", "origin/main", "HEAD")
    assert _git(work, "show", f"HEAD:{next(iter(CLEAN_TARGET_MOVE.files))}") == "clean"
    assert _status(work) == []
    assert_flow_branch_pushed(work, tmp_path / "origin.git")


def test_calibrate_boundary_sync_still_blocks_on_non_engine_edits(
    tmp_path_factory: pytest.TempPathFactory, tmp_path: Path
) -> None:
    work = sync_work(tmp_path_factory, tmp_path, (CLEAN_TARGET_MOVE,), ENGINE_BASE)
    context = _context(work)
    head_before, origin_before = _git(work, "rev-parse", "HEAD"), _git(tmp_path / "origin.git", "for-each-ref")
    (work / OTHER).write_text("z = 1\n", encoding="utf-8")
    _append(work, FRAGMENT, ROUTING_ROW)

    failure = at_stage_boundary(context, FlowStage.CALIBRATE, SyncBoundary.CALIBRATE)

    assert failure is not None
    assert DIRTY_TREE_REFUSAL in (failure.error or "")
    (ledger_sha,) = _commits_with_subject(work, head_before, LEDGER_COMMIT_SUBJECT)
    assert_commit_changes(work, ledger_sha, [FRAGMENT])
    assert _status(work) == [f" M {OTHER}"]
    assert _git(tmp_path / "origin.git", "for-each-ref") == origin_before


def test_sync_before_calibration_commits_pending_rows_unpushed_when_target_is_deferred(
    tmp_path_factory: pytest.TempPathFactory, tmp_path: Path
) -> None:
    work = sync_work(tmp_path_factory, tmp_path, (CLEAN_TARGET_MOVE,), ENGINE_BASE)
    context = _context(work)
    head_before, origin_before = _git(work, "rev-parse", "HEAD"), _git(tmp_path / "origin.git", "for-each-ref")
    _append(work, FRAGMENT, ROUTING_ROW)

    assert sync_before_calibration(context, START) is None

    (ledger_sha,) = _commits_with_subject(work, head_before, CALIBRATE_LEDGER_SUBJECT)
    assert_commit_changes(work, ledger_sha, [FRAGMENT])
    assert _git(work, "rev-parse", "HEAD") == ledger_sha
    assert _git(tmp_path / "origin.git", "for-each-ref") == origin_before
    assert_log_lines(context.logs, DEFERRED_TO_MERGE_QUEUE)


def test_sync_before_calibration_commits_pending_rows_without_pushing_when_non_engine_edit_blocks(
    tmp_path_factory: pytest.TempPathFactory, tmp_path: Path
) -> None:
    work = sync_work(tmp_path_factory, tmp_path, (TARGET_CODE, FLOW_CODE), ENGINE_BASE)
    context = _context(work)
    head_before, origin_before = _git(work, "rev-parse", "HEAD"), _git(tmp_path / "origin.git", "for-each-ref")
    (work / OTHER).write_text("z = 1\n", encoding="utf-8")
    _append(work, FRAGMENT, ROUTING_ROW)

    failure = sync_before_calibration(context, START)

    assert failure is not None
    assert DIRTY_TREE_REFUSAL in (failure.error or "")
    (ledger_sha,) = _commits_with_subject(work, head_before, CALIBRATE_LEDGER_SUBJECT)
    assert_commit_changes(work, ledger_sha, [FRAGMENT])
    assert _status(work) == [f" M {OTHER}"]
    assert _git(tmp_path / "origin.git", "for-each-ref") == origin_before


def test_a_restarted_stage4_that_failed_at_its_stage_start_sync_is_reported_without_withdrawing(
    tmp_path_factory: pytest.TempPathFactory, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    work = sync_work(tmp_path_factory, tmp_path, (CLEAN_TARGET_MOVE,), ENGINE_BASE)
    context = _context(work)
    (work / OTHER).write_text("z = 1\n", encoding="utf-8")
    _append(work, FRAGMENT, ROUTING_ROW)
    sync_failure = at_stage_boundary(context, FlowStage.REVIEW, SyncBoundary.STAGE_START)
    assert sync_failure is not None
    withdrawals: list[tuple[object, ...]] = []
    monkeypatch.setattr(review_restart, "withdraw_after_rejected_restart", lambda *args: withdrawals.append(args))
    restart = StageResult(
        stage=FlowStage.CALIBRATE,
        status=StageStatus.SKIPPED,
        payload={
            "review_restart": True,
            "scoped_restart": True,
            "merged_head_ci": {"state": "failed", "head_sha": MERGED_RED},
            "approved_head": APPROVED,
        },
    )

    def run_stage(stage: FlowStage) -> StageResult:
        return sync_failure if stage is FlowStage.REVIEW else restart

    result = calibrate_with_review_restart(context, run_stage, lambda _stage, _result: None)

    assert result is sync_failure
    assert withdrawals == []
    assert_log_lines(
        context.logs, "Stage 4 failed at its stage_start target sync before any review ran; nothing withdrawn."
    )
    assert_log_lines(context.logs, absent=("did not approve",))
