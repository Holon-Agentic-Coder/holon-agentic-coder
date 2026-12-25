from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from sandbox_executor.flow.child_progress import PROGRESS_KEY
from sandbox_executor.flow.context import FlowContext, FlowStage, StageResult, StageStatus
from sandbox_executor.flow.stage_status import _PIPELINE_STOP_STATUSES
from sandbox_executor.flow.test_evidence import _recorded_failed_names
from sandbox_executor.last_test_run import FAILED_TESTS_KEY as _FAILED_TESTS_KEY
from sandbox_executor.last_test_run import FailedTests, forget_test_runs, last_failed_tests, ran_tests

_HALTED_STATUSES = frozenset({*_PIPELINE_STOP_STATUSES, StageStatus.HALTED_FOR_HUMAN})


def _recorded_tests_failed(payload: Mapping[str, Any]) -> bool:
    exit_code, rate = payload.get("test_exit_code"), payload.get("test_pass_rate")
    rate_below_one = isinstance(rate, int | float) and rate < 1.0
    return bool(payload.get("test_run_error")) or exit_code not in (None, 0) or rate_below_one


def _executor_failed_tests(payload: Mapping[str, Any]) -> dict[str, Any] | None:
    if not _recorded_tests_failed(payload):
        return None
    return _recorded_failed_names(payload.get("test_failed_names"))


def _review_failed_tests(payload: Mapping[str, Any]) -> dict[str, Any] | None:
    package = payload.get("test_results")
    if not isinstance(package, Mapping) or package.get("passed") is not False:
        return None
    return _recorded_failed_names(package.get("failed_names"))


def _child_failed_tests(payload: Mapping[str, Any]) -> dict[str, Any] | None:
    entries = payload.get(PROGRESS_KEY)
    for entry in entries if isinstance(entries, list) else []:
        if isinstance(entry, Mapping) and (record := _recorded_failed_names(entry.get(_FAILED_TESTS_KEY))):
            return record
    return None


def _halt_failed_tests(result: StageResult) -> dict[str, Any] | None:
    for own_evidence in (_executor_failed_tests, _child_failed_tests):
        if (record := own_evidence(result.payload)) is not None:
            return record
    # why: the record is cleared on stage entry, so a run of the halted stage outranks the Stage 3 package it carries.
    if ran_tests():
        latest = last_failed_tests()
        return latest.record() if latest is not None else None
    return _review_failed_tests(result.payload)


def _attach_failed_tests(context: FlowContext, stage: FlowStage, result: StageResult) -> None:
    if _FAILED_TESTS_KEY in result.payload:
        result.payload = {key: value for key, value in result.payload.items() if key != _FAILED_TESTS_KEY}
    if result.status not in _HALTED_STATUSES or (record := _halt_failed_tests(result)) is None:
        return
    result.payload = {**result.payload, _FAILED_TESTS_KEY: record}
    failed = FailedTests(tuple(record["names"]), record["omitted"])
    context.log(f"Stage '{stage.value}' halted: {failed.log_text()}")


_start_test_run_record = forget_test_runs
