from __future__ import annotations

import json
import os
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.review.acceptance_gate import _acceptance_criteria_of
from sandbox_executor.flow.review.background_code_state import same_code_state
from sandbox_executor.flow.review.background_stage_lifetime import stage_measurement
from sandbox_executor.flow.review.background_verdict import _PASSED_WITH_FLAKY
from sandbox_executor.flow.review.head_test_evidence import TEST_SOURCE_REVIEW_LOCAL, TEST_SOURCE_STAGE_3
from sandbox_executor.flow.review.local_test_excerpt import _LOCAL_TEST_EXCERPT_KEY
from sandbox_executor.flow.test_evidence import _effective_exit_code
from sandbox_executor.ledger.fragments import iter_fragment_files
from sandbox_executor.plan_ev_calibration import EXECUTIONS_LEDGER_REL
from sandbox_executor.ref_names import execution_id_of

_LOCAL_TESTS_CHECK = "local_tests"
_TEST_RUN_EVENT = "test_run"
_PASSED_RUN_OUTCOME = "success"
_ROW_FAILURE_KEYS = ("test_exit_code", "tests_failed", "tests_errored")
_MEASURED_SOURCES = frozenset({TEST_SOURCE_STAGE_3, TEST_SOURCE_REVIEW_LOCAL})


@dataclass(frozen=True)
class RecordedTestRun:
    state: Literal["passed", "failed", "unmeasured"]
    test_source: str
    head: str


def _status_states_a_failure(ci_green: bool | None, ci_status: Mapping[str, Any]) -> bool:
    # why: the CI rule turns a status whose checks all passed red only for the flow's own test verdict, but it can turn
    # why: a pending status red without one.
    if ci_green is False and ci_status.get("all_passed") is True:
        return True
    checks = [check for check in ci_status.get("checks") or [] if isinstance(check, Mapping)]
    return any(check.get("name") == _LOCAL_TESTS_CHECK and check.get("bucket") == "fail" for check in checks)


def _evidence_states_a_failure(source: str, ci_status: Mapping[str, Any], judged_failed: bool) -> bool:
    # why: the other sources take the head as passed, and counts they carry belong to an earlier local run.
    if source not in _MEASURED_SOURCES or ci_status.get("pre_existing_test_failures"):
        return False
    if judged_failed:
        return True
    counts = ci_status.get("test_counts")
    failures = isinstance(counts, Mapping) and bool(counts.get("failed") or counts.get("errored"))
    # why: the test gate attaches an excerpt only to a failed run, also when that run counted no failed test.
    return failures or bool(ci_status.get(_LOCAL_TEST_EXCERPT_KEY))


def recorded_test_run(
    head: str, ci_green: bool | None, ci_status: Mapping[str, Any], judged_failed: bool = False
) -> RecordedTestRun:
    source = str(ci_status.get("test_source") or "")
    if not source or not head or ci_status.get("test_head_sha") != head:
        return RecordedTestRun("unmeasured", source, head)
    if _status_states_a_failure(ci_green, ci_status) or _evidence_states_a_failure(source, ci_status, judged_failed):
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
    # why: a blocker must never name the row of a run that passed as the record of the failed run.
    if row.get("event_type") == _TEST_RUN_EVENT:
        return row.get("outcome") != _PASSED_RUN_OUTCOME
    return row.get("test_outcome") != _PASSED_WITH_FLAKY and any(row.get(key) for key in _ROW_FAILURE_KEYS)


def _records_the_judged_run(row: Mapping[str, Any], worktree: str, head: str, source: str) -> bool:
    if source == TEST_SOURCE_STAGE_3:
        # why: Stage 3 writes its rows before the commit that holds them, so no Stage 3 row names the judged head.
        return TEST_SOURCE_STAGE_3 in (row.get("test_source"), row.get("stage"))
    # why: the test gate carries a result to a later head that changed only bookkeeping files.
    return same_code_state(worktree, str(row.get("head_sha") or ""), head)


def _failure_row_ids(ci_status: Mapping[str, Any]) -> list[str]:
    failure = ci_status.get("test_failure")
    rows = failure.get("rows") if isinstance(failure, Mapping) else None
    return [row_id for row_id in rows if isinstance(row_id, str)] if isinstance(rows, list) else []


def recorded_run_location(context: FlowContext, head: str, ci_status: Mapping[str, Any]) -> tuple[str, int] | None:
    worktree, source = context.target_worktree, str(ci_status.get("test_source") or "")
    failure_row_ids = _failure_row_ids(ci_status)
    execution_id = execution_id_of(context.execution_branch or "")
    listed: tuple[str, int] | None = None
    of_this_run: tuple[str, int] | None = None
    for ledger_rel, number, row in _numbered_ledger_rows(worktree):
        if not _records_a_failed_run(row):
            continue
        if row.get("action_id") in failure_row_ids:
            listed = (ledger_rel, number)
        own_row = bool(execution_id) and row.get("execution_id") == execution_id
        if own_row and _records_the_judged_run(row, worktree, head, source):
            of_this_run = (ledger_rel, number)
    return listed or of_this_run


def _stage_3_failed(context: FlowContext) -> bool:
    execute = context.stage_results.get("execute")
    return bool(execute and execute.payload) and _effective_exit_code(execute.payload) != 0


def _background_run_failed(context: FlowContext, head: str) -> bool:
    background = stage_measurement(context)
    if background is None or not background.measures(head):
        return False
    result = background.finished_result()
    return result is not None and not result.passed


def _judged_failed(context: FlowContext, head: str, source: str) -> bool:
    if source == TEST_SOURCE_STAGE_3:
        return _stage_3_failed(context)
    # why: the test gate fails a background run that did not finish, and such a run leaves no counts and no output.
    return source == TEST_SOURCE_REVIEW_LOCAL and _background_run_failed(context, head)


def recorded_test_blockers(
    context: FlowContext, head: str, ci_green: bool | None, ci_status: Mapping[str, Any]
) -> tuple[str, ...]:
    if not _acceptance_criteria_of(context):
        return ()
    judged_failed = _judged_failed(context, head, str(ci_status.get("test_source") or ""))
    run = recorded_test_run(head, ci_green, ci_status, judged_failed)
    if run.state != "failed":
        return ()
    failed = f"recorded test run of {head[:9]} failed ({run.test_source})"
    location = recorded_run_location(context, head, ci_status)
    if location is None:
        # why: a red run blocks also without its row, so the blocker names the ledger in which the row is missing.
        return (f"{EXECUTIONS_LEDGER_REL}:1: {failed}, but no row of the executions ledger records it",)
    ledger_rel, number = location
    return (f"{ledger_rel}:{number}: {failed}",)
