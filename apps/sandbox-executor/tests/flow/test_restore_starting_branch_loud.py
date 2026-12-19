from __future__ import annotations

import json
from pathlib import Path

import pytest
from sandbox_executor.flow.calibrate_sync import StartingBranchRestoreError, restore_starting_branch

from tests.flow.helpers import _git
from tests.flow.test_engine_ledger_rows_before_sync import (
    FRAGMENT,
    RUN_EXIT_SUBJECT,
    _append,
    _commit_paths,
    _commits_with_subject,
    _context,
    _engine_work,
    _record_routing_row,
    _status,
)
from tests.ledger_conflict_repos import FLOW_BRANCH

PARKED = "parked"
PARKED_ROW = json.dumps({"execution_id": "E-3-parked", "action": "execution"}) + "\n"
SENTINEL = "sentinel failure"
ERROR_PREFIX = "ERROR: could not restore the starting branch"


def _starting_branch_with_a_differing_fragment(work: Path) -> None:
    # why: a committed fragment differing from the dirty flow-branch copy is what makes git checkout exit non-zero
    _git(work, "checkout", "-b", PARKED)
    _append(work, FRAGMENT, PARKED_ROW)
    _git(work, "add", FRAGMENT)
    _git(work, "commit", "-m", "parked pending fragment")
    _git(work, "checkout", FLOW_BRANCH)


def test_a_differing_pending_ledger_copy_restores_after_the_run_exit_commit(
    tmp_path_factory: pytest.TempPathFactory, tmp_path: Path
) -> None:
    work = _engine_work(tmp_path_factory, tmp_path)
    _starting_branch_with_a_differing_fragment(work)
    context = _context(work)
    context.starting_branch = PARKED
    flow_before = _git(work, "rev-parse", FLOW_BRANCH)
    _record_routing_row(work)

    restore_starting_branch(context)

    assert _git(work, "symbolic-ref", "--short", "HEAD") == PARKED
    assert _status(work) == []
    (exit_sha,) = _commits_with_subject(work, flow_before, RUN_EXIT_SUBJECT, FLOW_BRANCH)
    assert _commit_paths(work, exit_sha) == [FRAGMENT]
    assert _git(work, "rev-parse", FLOW_BRANCH) == exit_sha


def test_a_failed_checkout_raises_and_keeps_head_on_the_flow_branch(
    tmp_path_factory: pytest.TempPathFactory, tmp_path: Path
) -> None:
    work = _engine_work(tmp_path_factory, tmp_path)
    _starting_branch_with_a_differing_fragment(work)
    context = _context(work)
    context.starting_branch = PARKED
    flow_before = _git(work, "rev-parse", FLOW_BRANCH)
    _record_routing_row(work)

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
    work = _engine_work(tmp_path_factory, tmp_path)
    _starting_branch_with_a_differing_fragment(work)
    context = _context(work)
    context.starting_branch = PARKED
    _record_routing_row(work)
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
