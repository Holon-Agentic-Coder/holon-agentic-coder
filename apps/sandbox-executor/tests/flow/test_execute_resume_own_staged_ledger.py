from __future__ import annotations

from pathlib import Path

import pytest
from sandbox_executor.flow import FlowStage, at_flow_start
from sandbox_executor.flow.target_sync_result import SyncBoundary

from tests.flow.helpers import _git
from tests.flow.test_execute_resume_salvage_before_sync import (
    BOUNDARIES,
    CHECKOUT_REFUSAL,
    OTHER,
    PLAN_BRANCH,
    _commit_paths,
    _execute_context,
    _head,
    _logged,
    _paths_committed_since,
    _reject_every_commit,
    _resumed_execution_work,
    _run_boundary,
    _status,
    _write,
)
from tests.ledger_conflict_repos import FLOW_BRANCH

FRAGMENT = "holon-knowledge/ledger/pending/executions/I-1-x.jsonl"
PLAN_SIDE_ROW = '{"execution_id": "E-0-plan", "status": "planned"}\n'
EXECUTION_SIDE_ROW = '{"execution_id": "E-3-z", "status": "running"}\n'
MODIFIED_ROW = '{"execution_id": "E-3-z", "status": "resumed"}\n'


def _work_with_plan_side_fragment(
    tmp_path_factory: pytest.TempPathFactory, tmp_path: Path, extra: dict[str, str] | None = None
) -> Path:
    work = _resumed_execution_work(tmp_path_factory, tmp_path)
    _git(work, "checkout", "-q", PLAN_BRANCH)
    for rel, text in {FRAGMENT: PLAN_SIDE_ROW, **(extra or {})}.items():
        _write(work, rel, text)
        _git(work, "add", "--", rel)
    _git(work, "commit", "-q", "-m", "plan-side pending fragment")
    _git(work, "push", "-q", "origin", f"HEAD:refs/heads/{PLAN_BRANCH}")
    _git(work, "checkout", "-q", FLOW_BRANCH)
    _git(work, "fetch", "-q", "origin")
    return work


def _stage(work: Path, rel: str, text: str) -> None:
    _write(work, rel, text)
    _git(work, "add", "--", rel)


def _fragment_at(work: Path, ref: str) -> str:
    return _git(work, "show", f"{ref}:{FRAGMENT}") + "\n"


def _commits_since(work: Path, since: str) -> list[str]:
    return _git(work, "rev-list", f"{since}..{FLOW_BRANCH}").splitlines()


def test_staged_own_pending_row_is_committed_and_the_flow_start_sync_proceeds(
    tmp_path_factory: pytest.TempPathFactory, tmp_path: Path
) -> None:
    work = _work_with_plan_side_fragment(tmp_path_factory, tmp_path)
    context = _execute_context(work)
    _stage(work, FRAGMENT, EXECUTION_SIDE_ROW)
    head_before = _head(work)

    failure = at_flow_start(context, FlowStage.EXECUTE)

    assert failure is None
    assert _git(work, "rev-parse", "--abbrev-ref", "HEAD") == FLOW_BRANCH
    assert _fragment_at(work, FLOW_BRANCH) == EXECUTION_SIDE_ROW
    (ledger_sha,) = _commits_since(work, head_before)
    assert _commit_paths(work, ledger_sha) == {FRAGMENT}
    assert _status(work) == []
    _git(tmp_path / "origin.git", "merge-base", "--is-ancestor", "refs/heads/main", f"refs/heads/{PLAN_BRANCH}")
    assert f"committed the flow's own pending ledger rows on {FLOW_BRANCH} ({ledger_sha[:12]}): {FRAGMENT}" in (
        _logged(context)
    )


@pytest.mark.parametrize("boundary", BOUNDARIES)
def test_staged_own_pending_row_is_committed_at_each_pre_dispatch_boundary(
    tmp_path_factory: pytest.TempPathFactory, tmp_path: Path, boundary: SyncBoundary
) -> None:
    work = _work_with_plan_side_fragment(tmp_path_factory, tmp_path)
    context = _execute_context(work)
    _stage(work, FRAGMENT, EXECUTION_SIDE_ROW)

    failure = _run_boundary(context, boundary)

    assert failure is None
    assert _fragment_at(work, FLOW_BRANCH) == EXECUTION_SIDE_ROW
    assert _status(work) == []


def test_modified_unstaged_own_pending_row_is_committed_too(
    tmp_path_factory: pytest.TempPathFactory, tmp_path: Path
) -> None:
    work = _work_with_plan_side_fragment(tmp_path_factory, tmp_path)
    context = _execute_context(work)
    _stage(work, FRAGMENT, EXECUTION_SIDE_ROW)
    _git(work, "commit", "-q", "-m", "execution-side pending fragment")
    _write(work, FRAGMENT, MODIFIED_ROW)

    failure = at_flow_start(context, FlowStage.EXECUTE)

    assert failure is None
    assert _fragment_at(work, FLOW_BRANCH) == MODIFIED_ROW
    assert _status(work) == []


def test_other_staged_file_still_refuses_the_sync_naming_it(
    tmp_path_factory: pytest.TempPathFactory, tmp_path: Path
) -> None:
    work = _work_with_plan_side_fragment(tmp_path_factory, tmp_path, {OTHER: "z = 5\n"})
    context = _execute_context(work)
    _stage(work, OTHER, "z = 1\n")
    head_before = _head(work)

    failure = at_flow_start(context, FlowStage.EXECUTE)

    assert failure is not None
    error = failure.error or ""
    assert CHECKOUT_REFUSAL in error
    assert OTHER in error
    assert _head(work) == head_before
    assert _commits_since(work, head_before) == []


def test_own_staged_row_and_other_dirty_file_refuses_but_row_commit_stays_scoped(
    tmp_path_factory: pytest.TempPathFactory, tmp_path: Path
) -> None:
    work = _work_with_plan_side_fragment(tmp_path_factory, tmp_path, {OTHER: "z = 5\n"})
    context = _execute_context(work)
    _stage(work, FRAGMENT, EXECUTION_SIDE_ROW)
    _stage(work, OTHER, "z = 1\n")
    head_before = _head(work)

    failure = at_flow_start(context, FlowStage.EXECUTE)

    assert failure is not None
    assert OTHER in (failure.error or "")
    assert OTHER not in _paths_committed_since(work, head_before)
    assert f"M  {OTHER}" in _status(work)
    assert all(_commit_paths(work, sha) == {FRAGMENT} for sha in _commits_since(work, head_before))


def test_clean_worktree_creates_no_commit(tmp_path_factory: pytest.TempPathFactory, tmp_path: Path) -> None:
    work = _work_with_plan_side_fragment(tmp_path_factory, tmp_path)
    context = _execute_context(work)
    head_before = _head(work)

    failure = at_flow_start(context, FlowStage.EXECUTE)

    assert failure is None
    assert _head(work, FLOW_BRANCH) == head_before


def test_failed_own_row_commit_stops_the_sync_with_a_one_line_cause(
    tmp_path_factory: pytest.TempPathFactory, tmp_path: Path
) -> None:
    work = _work_with_plan_side_fragment(tmp_path_factory, tmp_path)
    context = _execute_context(work)
    _stage(work, FRAGMENT, EXECUTION_SIDE_ROW)
    head_before = _head(work)
    _reject_every_commit(work, tmp_path)

    failure = at_flow_start(context, FlowStage.EXECUTE)

    assert failure is not None
    error = failure.error or ""
    assert "could not commit the flow's own pending ledger rows before the target sync" in error
    assert "\n" not in error
    assert CHECKOUT_REFUSAL not in error
    assert _head(work) == head_before
