from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from sandbox_executor.flow.calibrate_sync import StartingBranchRestoreError, restore_starting_branch

from tests.flow.helpers import _git
from tests.flow.sync_boundary_repos import APP, CLEAN_TARGET_MOVE, assert_commit_changes, sync_work
from tests.flow.test_engine_ledger_rows_before_sync import (
    CARRIED_OVER,
    ENGINE_BASE,
    FRAGMENT,
    OTHER,
    ROUTING_ROW,
    RUN_EXIT_SUBJECT,
    _append,
    _commits_with_subject,
    _context,
    _status,
)
from tests.ledger_conflict_repos import FLOW_BRANCH

PARKED = "parked"
PARKED_ROW = json.dumps({"execution_id": "E-3-parked", "action": "execution"}) + "\n"
SENTINEL = "sentinel failure"
ERROR_PREFIX = "ERROR: could not restore the starting branch"
HAND_EDIT = "z = 'edited by hand'\n"
PARKED_CONTENT = "z = 'committed on the parked branch'\n"
NO_LONGER_UNCOMMITTED = "were in the worktree before the Stage 5 restore and are no longer uncommitted after it."
TRACKED_SIBLING = "pkg/tracked.py"
UNTRACKED = "pkg/hand.py"


def _starting_branch_with_a_differing_fragment(work: Path) -> None:
    # why: a committed fragment differing from the dirty flow-branch copy is what makes git checkout exit non-zero
    _git(work, "checkout", "-b", PARKED)
    _append(work, FRAGMENT, PARKED_ROW)
    _git(work, "add", FRAGMENT)
    _git(work, "commit", "-m", "parked pending fragment")
    _git(work, "checkout", FLOW_BRANCH)


def _starting_branch_committing_file_content(work: Path, rel: str, content: str) -> None:
    _git(work, "checkout", "-b", PARKED)
    (work / rel).write_text(content, encoding="utf-8")
    _git(work, "add", "--", rel)
    _git(work, "commit", "-m", "parked file content")
    _git(work, "checkout", FLOW_BRANCH)


def _starting_branch_with_a_directory_tracked_on_one_branch_only(work: Path, tracking_branch: str) -> None:
    # why: git status collapses a directory holding no tracked file to one entry unless every untracked file is listed
    _git(work, "branch", PARKED)
    _git(work, "checkout", tracking_branch)
    _append(work, TRACKED_SIBLING, PARKED_CONTENT)
    _git(work, "add", "--", TRACKED_SIBLING)
    _git(work, "commit", "-m", "tracked sibling")
    _git(work, "checkout", FLOW_BRANCH)


def test_a_differing_pending_ledger_copy_restores_after_the_run_exit_commit(
    tmp_path_factory: pytest.TempPathFactory, tmp_path: Path
) -> None:
    work = sync_work(tmp_path_factory, tmp_path, (CLEAN_TARGET_MOVE,), ENGINE_BASE)
    _starting_branch_with_a_differing_fragment(work)
    context = _context(work)
    context.starting_branch = PARKED
    flow_before = _git(work, "rev-parse", FLOW_BRANCH)
    _append(work, FRAGMENT, ROUTING_ROW)

    restore_starting_branch(context)

    assert _git(work, "symbolic-ref", "--short", "HEAD") == PARKED
    assert _status(work) == []
    (exit_sha,) = _commits_with_subject(work, flow_before, RUN_EXIT_SUBJECT, FLOW_BRANCH)
    assert_commit_changes(work, exit_sha, [FRAGMENT])
    assert _git(work, "rev-parse", FLOW_BRANCH) == exit_sha


def test_a_failed_checkout_raises_and_keeps_head_on_the_flow_branch(
    tmp_path_factory: pytest.TempPathFactory, tmp_path: Path
) -> None:
    work = sync_work(tmp_path_factory, tmp_path, (CLEAN_TARGET_MOVE,), ENGINE_BASE)
    _starting_branch_with_a_differing_fragment(work)
    context = _context(work)
    context.starting_branch = PARKED
    flow_before = _git(work, "rev-parse", FLOW_BRANCH)
    _append(work, FRAGMENT, ROUTING_ROW)

    with pytest.raises(StartingBranchRestoreError) as raised:
        restore_starting_branch(context, commit_ledger_rows=False)

    assert raised.value.branch == PARKED
    assert PARKED in str(raised.value)
    assert FRAGMENT in str(raised.value)
    assert _git(work, "symbolic-ref", "--short", "HEAD") == FLOW_BRANCH
    assert _git(work, "rev-parse", FLOW_BRANCH) == flow_before


def test_a_restore_failure_during_an_unwinding_exception_logs_without_raising(
    tmp_path_factory: pytest.TempPathFactory, tmp_path: Path
) -> None:
    work = sync_work(tmp_path_factory, tmp_path, (CLEAN_TARGET_MOVE,), ENGINE_BASE)
    _starting_branch_with_a_differing_fragment(work)
    context = _context(work)
    context.starting_branch = PARKED
    _append(work, FRAGMENT, ROUTING_ROW)
    propagated: list[BaseException] = []

    try:
        try:
            raise RuntimeError(SENTINEL)
        except RuntimeError:
            restore_starting_branch(context, commit_ledger_rows=False)
            raise
    except RuntimeError as exc:
        propagated.append(exc)

    assert [str(exc) for exc in propagated] == [SENTINEL]
    assert sum(ERROR_PREFIX in line for line in context.logs) == 1
    assert _git(work, "symbolic-ref", "--short", "HEAD") == FLOW_BRANCH


def test_a_refused_checkout_prints_no_carried_over_warning_and_its_error_names_the_hand_edit(
    tmp_path_factory: pytest.TempPathFactory, tmp_path: Path
) -> None:
    work = sync_work(tmp_path_factory, tmp_path, (CLEAN_TARGET_MOVE,), ENGINE_BASE)
    _starting_branch_committing_file_content(work, OTHER, PARKED_CONTENT)
    context = _context(work)
    context.starting_branch = PARKED
    (work / OTHER).write_text(HAND_EDIT, encoding="utf-8")

    with pytest.raises(StartingBranchRestoreError) as raised:
        restore_starting_branch(context)

    assert raised.value.dirty_paths == [OTHER]
    assert OTHER in str(raised.value)
    assert not any(CARRIED_OVER in line for line in context.logs)
    assert _git(work, "symbolic-ref", "--short", "HEAD") == FLOW_BRANCH
    assert (work / OTHER).read_text(encoding="utf-8") == HAND_EDIT


def test_a_hand_edit_the_checkout_carries_is_reported_as_carried_over(
    tmp_path_factory: pytest.TempPathFactory, tmp_path: Path
) -> None:
    work = sync_work(tmp_path_factory, tmp_path, (CLEAN_TARGET_MOVE,), ENGINE_BASE)
    _git(work, "branch", PARKED)
    context = _context(work)
    context.starting_branch = PARKED
    (work / OTHER).write_text(HAND_EDIT, encoding="utf-8")

    restore_starting_branch(context)

    assert _git(work, "symbolic-ref", "--short", "HEAD") == PARKED
    assert (work / OTHER).read_text(encoding="utf-8") == HAND_EDIT
    (carried_over_line,) = [line for line in context.logs if CARRIED_OVER in line]
    assert f"uncommitted changes remain in the worktree after Stage 5 ({OTHER})" in carried_over_line
    assert not any(NO_LONGER_UNCOMMITTED in line for line in context.logs)


@pytest.mark.parametrize("tracking_branch", [FLOW_BRANCH, PARKED], ids=["flow branch", "starting branch"])
def test_an_untracked_file_in_a_directory_one_branch_tracks_is_reported_as_carried_over(
    tmp_path_factory: pytest.TempPathFactory, tmp_path: Path, tracking_branch: str
) -> None:
    work = sync_work(tmp_path_factory, tmp_path, (CLEAN_TARGET_MOVE,), ENGINE_BASE)
    _starting_branch_with_a_directory_tracked_on_one_branch_only(work, tracking_branch)
    context = _context(work)
    context.starting_branch = PARKED
    _append(work, UNTRACKED, HAND_EDIT)

    restore_starting_branch(context)

    assert _git(work, "symbolic-ref", "--short", "HEAD") == PARKED
    assert (work / UNTRACKED).read_text(encoding="utf-8") == HAND_EDIT
    (carried_over_line,) = [line for line in context.logs if CARRIED_OVER in line]
    assert f"uncommitted changes remain in the worktree after Stage 5 ({UNTRACKED})" in carried_over_line
    assert not any(NO_LONGER_UNCOMMITTED in line for line in context.logs)


def test_a_path_the_restore_leaves_committed_is_named_apart_from_the_carried_over_ones(
    tmp_path_factory: pytest.TempPathFactory, tmp_path: Path
) -> None:
    work = sync_work(tmp_path_factory, tmp_path, (CLEAN_TARGET_MOVE,), ENGINE_BASE)
    _starting_branch_committing_file_content(work, OTHER, PARKED_CONTENT)
    context = _context(work)
    context.starting_branch = PARKED
    (work / OTHER).write_text(PARKED_CONTENT, encoding="utf-8")
    _git(work, "add", "--", OTHER)
    (work / APP).write_text(HAND_EDIT, encoding="utf-8")

    restore_starting_branch(context)

    assert _git(work, "symbolic-ref", "--short", "HEAD") == PARKED
    assert _status(work) == [f" M {APP}"]
    (carried_over_line,) = [line for line in context.logs if CARRIED_OVER in line]
    assert f"({APP})" in carried_over_line
    assert OTHER not in carried_over_line
    (no_longer_uncommitted_line,) = [line for line in context.logs if NO_LONGER_UNCOMMITTED in line]
    assert f"uncommitted changes to {OTHER} {NO_LONGER_UNCOMMITTED}" in no_longer_uncommitted_line
    assert APP not in no_longer_uncommitted_line


@pytest.mark.parametrize("status_exit_after_the_checkout", [0, 1], ids=["readable status", "unreadable status"])
def test_the_carried_over_warning_is_logged_only_after_the_checkout_returned(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status_exit_after_the_checkout: int
) -> None:
    context = _context(tmp_path)
    context.starting_branch = PARKED
    logs_at_each_checkout: list[list[str]] = []

    def fake_run_git(args: list[str], **_kwargs: object) -> SimpleNamespace:
        if args[0] == "checkout":
            logs_at_each_checkout.append(list(context.logs))
        if args[0] != "status":
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        exit_code = status_exit_after_the_checkout if logs_at_each_checkout else 0
        return SimpleNamespace(returncode=exit_code, stdout=f" M {OTHER}\n", stderr="")

    monkeypatch.setattr("sandbox_executor.flow.calibrate_sync.run_git", fake_run_git)

    restore_starting_branch(context, commit_ledger_rows=False)

    (logs_at_the_checkout,) = logs_at_each_checkout
    assert not any(CARRIED_OVER in line for line in logs_at_the_checkout)
    (carried_over_line,) = [line for line in context.logs if CARRIED_OVER in line]
    assert f"({OTHER})" in carried_over_line
    assert not any(NO_LONGER_UNCOMMITTED in line for line in context.logs)
