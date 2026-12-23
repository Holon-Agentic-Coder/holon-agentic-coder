from __future__ import annotations

from pathlib import Path

import pytest
from sandbox_executor.flow import FlowContext, FlowStage, StageResult, at_stage_boundary
from sandbox_executor.flow.partial_salvage import _salvage_before_plan_checkout
from sandbox_executor.flow.target_sync_result import SyncBoundary

from tests.flow.helpers import _git
from tests.flow.sync_boundary_repos import APP, BASE, CLEAN_TARGET_MOVE, assert_commit_changes, sync_work
from tests.ledger_conflict_repos import FLOW_BRANCH
from tests.shallow_wrapper_helpers import assert_log_lines

NEW = "src/new.py"
OTHER = "src/other.py"
PLAN_BRANCH = "I-1-x/P-2-y/_"
INTENT_BRANCH = "I-1-x/_"
SCOPED_BASE = {**BASE, OTHER: "z = 0\n"}
CHECKOUT_REFUSAL = "would be overwritten by checkout"
SALVAGE_SUBJECT = "execute: E-3-z partial work (interrupted)"
BOUNDARIES = [
    pytest.param(SyncBoundary.FLOW_START, id="flow-start"),
    pytest.param(SyncBoundary.STAGE_START, id="stage-start"),
]


def _write(work: Path, rel: str, text: str) -> None:
    path = work / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _plan_branch_with_a_different_app(work: Path) -> None:
    _git(work, "checkout", "-q", "-b", PLAN_BRANCH, FLOW_BRANCH)
    _write(work, APP, "x = 5\n")
    _git(work, "commit", "-q", "-am", "plan-side app change")
    _git(work, "push", "-q", "origin", f"HEAD:refs/heads/{PLAN_BRANCH}")
    _git(work, "checkout", "-q", FLOW_BRANCH)
    _git(work, "fetch", "-q", "origin")


def _resumed_execution_work(tmp_path_factory: pytest.TempPathFactory, tmp_path: Path) -> Path:
    work = sync_work(tmp_path_factory, tmp_path, (CLEAN_TARGET_MOVE,), SCOPED_BASE)
    _plan_branch_with_a_different_app(work)
    return work


def _execute_context(work: Path) -> FlowContext:
    return FlowContext(
        target_worktree=str(work),
        intent_data={"intent_id": "I-1", "slug": "x", "target_branch": "main", "scope": [APP, NEW]},
        intent_branch=INTENT_BRANCH,
        plan_branch=PLAN_BRANCH,
        execution_branch=FLOW_BRANCH,
        agent="claude-agent",
        model="claude-opus-5-5",
        token_reduce=False,
    )


def _run_boundary(context: FlowContext, boundary: SyncBoundary) -> StageResult | None:
    if boundary is SyncBoundary.FLOW_START:
        return at_stage_boundary(context, FlowStage.EXECUTE, SyncBoundary.FLOW_START)
    return at_stage_boundary(context, FlowStage.EXECUTE, boundary)


def _status(work: Path) -> list[str]:
    # why: the git helper strips its output, which would eat the blank index column of the first entry
    branch_line_then_entries = _git(work, "status", "--porcelain", "--branch", "--untracked-files=all").splitlines()
    return branch_line_then_entries[1:]


def _salvage_commits(work: Path, since: str) -> list[str]:
    listed = _git(work, "log", "--format=%H %s", f"{since}..{FLOW_BRANCH}").splitlines()
    return [line.split(" ", 1)[0] for line in listed if line.split(" ", 1)[1].startswith(SALVAGE_SUBJECT)]


def _reject_every_commit(work: Path, tmp_path: Path) -> None:
    hooks = tmp_path / "rejecting-hooks"
    hooks.mkdir()
    pre_commit = hooks / "pre-commit"
    pre_commit.write_text("#!/bin/sh\necho 'commit rejected by the test hook' >&2\nexit 1\n", encoding="utf-8")
    pre_commit.chmod(0o755)
    _git(work, "config", "core.hooksPath", str(hooks))


@pytest.mark.parametrize("boundary", BOUNDARIES)
def test_execute_pre_dispatch_sync_salvages_tracked_and_untracked_partial_work(
    tmp_path_factory: pytest.TempPathFactory, tmp_path: Path, boundary: SyncBoundary
) -> None:
    work = _resumed_execution_work(tmp_path_factory, tmp_path)
    context = _execute_context(work)
    head_before = _git(work, "rev-parse", "HEAD")
    _write(work, APP, "x = 1\n")
    _write(work, NEW, "n = 1\n")

    failure = _run_boundary(context, boundary)

    assert failure is None
    (salvage_sha,) = _salvage_commits(work, head_before)
    assert_commit_changes(work, salvage_sha, [APP, NEW])
    assert _git(work, "rev-parse", "--abbrev-ref", "HEAD") == FLOW_BRANCH
    assert _status(work) == []
    _git(tmp_path / "origin.git", "merge-base", "--is-ancestor", "refs/heads/main", f"refs/heads/{PLAN_BRANCH}")
    assert_log_lines(
        context.logs, f"committed 2 leftover file(s) as partial work on {FLOW_BRANCH} ({salvage_sha[:12]})"
    )
    head_after_salvage = _git(work, "rev-parse", "HEAD")
    assert _salvage_before_plan_checkout(context, lambda: lambda _paths: []).sha is None
    assert _git(work, "rev-parse", "HEAD") == head_after_salvage


@pytest.mark.parametrize("boundary", BOUNDARIES)
def test_execute_pre_dispatch_salvage_leaves_a_path_outside_the_touch_set_unstaged(
    tmp_path_factory: pytest.TempPathFactory, tmp_path: Path, boundary: SyncBoundary
) -> None:
    work = _resumed_execution_work(tmp_path_factory, tmp_path)
    context = _execute_context(work)
    head_before = _git(work, "rev-parse", "HEAD")
    _write(work, APP, "x = 1\n")
    _write(work, OTHER, "z = 1\n")

    _run_boundary(context, boundary)

    (salvage_sha,) = _salvage_commits(work, head_before)
    assert_commit_changes(work, salvage_sha, [APP])
    assert OTHER not in _git(work, "log", "--format=", "--name-only", f"{head_before}..{FLOW_BRANCH}").split()
    assert _status(work) == [f" M {OTHER}"]
    assert_log_lines(context.logs, f"left 1 file(s) outside the plan touch set unstaged: {OTHER}")


def test_clean_worktree_makes_no_salvage_commit_and_the_sync_merges_as_before(
    tmp_path_factory: pytest.TempPathFactory, tmp_path: Path
) -> None:
    work = _resumed_execution_work(tmp_path_factory, tmp_path)
    context = _execute_context(work)
    head_before = _git(work, "rev-parse", "HEAD")

    failure = at_stage_boundary(context, FlowStage.EXECUTE, SyncBoundary.FLOW_START)

    assert failure is None
    assert _git(work, "rev-parse", "HEAD") == head_before
    assert _git(work, "rev-parse", "--abbrev-ref", "HEAD") == FLOW_BRANCH
    assert _salvage_commits(work, head_before) == []
    _git(tmp_path / "origin.git", "merge-base", "--is-ancestor", "refs/heads/main", f"refs/heads/{PLAN_BRANCH}")


def test_dirty_non_execution_branch_commits_nothing_and_keeps_the_checkout_refusal(
    tmp_path_factory: pytest.TempPathFactory, tmp_path: Path
) -> None:
    work = _resumed_execution_work(tmp_path_factory, tmp_path)
    context = _execute_context(work)
    _git(work, "checkout", "-q", "-b", "scratch")
    head_before = _git(work, "rev-parse", "HEAD")
    _write(work, APP, "x = 1\n")

    failure = at_stage_boundary(context, FlowStage.EXECUTE, SyncBoundary.FLOW_START)

    assert failure is not None
    assert CHECKOUT_REFUSAL in (failure.error or "")
    assert _git(work, "rev-parse", "HEAD") == head_before
    assert _git(work, "rev-parse", FLOW_BRANCH) == head_before
    assert _status(work) == [f" M {APP}"]


@pytest.mark.parametrize("boundary", BOUNDARIES)
def test_failed_execute_salvage_stops_the_sync_with_a_one_line_cause(
    tmp_path_factory: pytest.TempPathFactory, tmp_path: Path, boundary: SyncBoundary
) -> None:
    work = _resumed_execution_work(tmp_path_factory, tmp_path)
    context = _execute_context(work)
    head_before = _git(work, "rev-parse", "HEAD")
    _write(work, APP, "x = 1\n")
    _write(work, NEW, "n = 1\n")
    _reject_every_commit(work, tmp_path)

    failure = _run_boundary(context, boundary)

    assert failure is not None
    error = failure.error or ""
    assert "could not commit the partial work" in error
    assert "\n" not in error
    assert CHECKOUT_REFUSAL not in error
    assert _git(work, "rev-parse", "HEAD") == head_before


def test_execute_salvage_without_a_touch_set_is_skipped_with_an_accurate_log(
    tmp_path_factory: pytest.TempPathFactory, tmp_path: Path
) -> None:
    work = _resumed_execution_work(tmp_path_factory, tmp_path)
    context = _execute_context(work)
    context.intent_data = {"intent_id": "I-1", "slug": "x", "target_branch": "main"}
    head_before = _git(work, "rev-parse", "HEAD")
    _write(work, NEW, "n = 1\n")

    at_stage_boundary(context, FlowStage.EXECUTE, SyncBoundary.FLOW_START)

    assert _salvage_commits(work, head_before) == []
    assert_log_lines(context.logs, "no touch set resolved")
    assert_log_lines(context.logs, absent=("outside the plan touch set",))


def test_clean_worktree_without_a_touch_set_logs_no_salvage_skip(
    tmp_path_factory: pytest.TempPathFactory, tmp_path: Path
) -> None:
    work = _resumed_execution_work(tmp_path_factory, tmp_path)
    context = _execute_context(work)
    context.intent_data = {"intent_id": "I-1", "slug": "x", "target_branch": "main"}

    at_stage_boundary(context, FlowStage.EXECUTE, SyncBoundary.FLOW_START)

    assert_log_lines(context.logs, absent=("no touch set resolved",))
