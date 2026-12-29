from __future__ import annotations

import json
import os
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.review.acceptance_gate import _acceptance_criteria_of
from sandbox_executor.flow.review.background_verdict import _PASSED_WITH_FLAKY
from sandbox_executor.ledger.fragments import iter_fragment_files
from sandbox_executor.plan_ev_calibration import EXECUTIONS_LEDGER_REL
from sandbox_executor.ref_names import execution_id_of

_LOCAL_TESTS_CHECK = "local_tests"
_TEST_RUN_EVENT = "test_run"
_BACKGROUND_RUN = "background"
_SUMMARY_RUN_KEYS = frozenset({"test_source", "tests_failed"})


@dataclass(frozen=True)
class RecordedTestRun:
    state: Literal["passed", "failed", "unmeasured"]
    test_source: str
    head: str


def _local_test_check_failed(ci_status: Mapping[str, Any]) -> bool:
    checks = [check for check in ci_status.get("checks") or [] if isinstance(check, Mapping)]
    return any(check.get("name") == _LOCAL_TESTS_CHECK and check.get("bucket") == "fail" for check in checks)


def recorded_test_run(head: str, ci_green: bool | None, ci_status: Mapping[str, Any]) -> RecordedTestRun:
    source = str(ci_status.get("test_source") or "")
    if not source or not head or ci_status.get("test_head_sha") != head:
        return RecordedTestRun("unmeasured", source, head)
    # why: the CI rule turns a status whose checks all passed red only for the flow's own test verdict.
    red_by_test_verdict = ci_green is False and ci_status.get("all_passed") is True
    if red_by_test_verdict or _local_test_check_failed(ci_status):
        return RecordedTestRun("failed", source, head)
    return RecordedTestRun("passed" if ci_green is True else "unmeasured", source, head)


def _ledger_lines(path: str) -> list[str]:
    try:
        # why: a JSON string may hold a Unicode line separator, which splitlines would count as a line of the file.
        return Path(path).read_text(encoding="utf-8", errors="replace").split("\n")
    except OSError:
        return []


def _ledger_row(line: str) -> dict[str, Any]:
    try:
        row = json.loads(line)
    except json.JSONDecodeError:
        return {}
    return row if isinstance(row, dict) else {}


def _numbered_ledger_rows(worktree: str) -> Iterator[tuple[str, int, dict[str, Any]]]:
    ledger = os.path.join(worktree, EXECUTIONS_LEDGER_REL)
    for path in (ledger, *iter_fragment_files(ledger)):
        ledger_rel = Path(path).relative_to(worktree).as_posix()
        for number, line in enumerate(_ledger_lines(path), start=1):
            yield ledger_rel, number, _ledger_row(line)


def _records_a_failed_run(row: Mapping[str, Any]) -> bool:
    if row.get("event_type") == _TEST_RUN_EVENT:
        return True
    if row.get("test_measurement") != _BACKGROUND_RUN and not row.keys() >= _SUMMARY_RUN_KEYS:
        return False
    # why: a blocker must never name the row of a run that passed as the record of the failed run.
    return row.get("test_exit_code") != 0 and row.get("test_outcome") != _PASSED_WITH_FLAKY


def _failure_row_ids(ci_status: Mapping[str, Any]) -> list[str]:
    failure = ci_status.get("test_failure")
    rows = failure.get("rows") if isinstance(failure, Mapping) else None
    return [row_id for row_id in rows if isinstance(row_id, str)] if isinstance(rows, list) else []


def recorded_run_location(context: FlowContext, head: str, ci_status: Mapping[str, Any]) -> tuple[str, int] | None:
    failure_row_ids = _failure_row_ids(ci_status)
    execution_id = execution_id_of(context.execution_branch or "")
    listed: tuple[str, int] | None = None
    of_this_head: tuple[str, int] | None = None
    for ledger_rel, number, row in _numbered_ledger_rows(context.target_worktree):
        if row.get("action_id") in failure_row_ids:
            listed = (ledger_rel, number)
        own_row = bool(execution_id) and row.get("execution_id") == execution_id
        if own_row and row.get("head_sha") == head and _records_a_failed_run(row):
            of_this_head = (ledger_rel, number)
    return listed or of_this_head


def recorded_test_blockers(
    context: FlowContext, head: str, ci_green: bool | None, ci_status: Mapping[str, Any]
) -> tuple[str, ...]:
    if not _acceptance_criteria_of(context):
        return ()
    run = recorded_test_run(head, ci_green, ci_status)
    if run.state != "failed":
        return ()
    location = recorded_run_location(context, head, ci_status)
    if location is None:
        context.log(
            f"[Review Loop] Recorded test run of {head[:9]} failed, but no row of the executions ledger records it; "
            "the CI state decides."
        )
        return ()
    ledger_rel, number = location
    return (f"{ledger_rel}:{number}: recorded test run of {head[:9]} failed ({run.test_source})",)
