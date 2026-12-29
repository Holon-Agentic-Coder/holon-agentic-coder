from __future__ import annotations

import functools
import subprocess
from collections.abc import Mapping, Sequence
from typing import Any

from sandbox_executor.flow.child_progress import PROGRESS_KEY
from sandbox_executor.flow.context import FlowContext, FlowStage, StageResult, StageStatus
from sandbox_executor.flow.stage_status import _PIPELINE_STOP_STATUSES
from sandbox_executor.flow.test_evidence import _recorded_failed_names
from sandbox_executor.git import is_metadata_path, run_git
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


def _git_output(repo_dir: str, *args: str) -> str | None:
    try:
        answer = run_git(list(args), cwd=repo_dir, check=False)
    except (OSError, RuntimeError, subprocess.SubprocessError):
        return None
    return answer.stdout if answer.returncode == 0 else None


def _is_current_base(context: FlowContext, base: str, run_branch: str) -> bool:
    repo_dir = context.target_worktree
    branch = run_branch or context.execution_branch
    branch_ref = f"refs/heads/{branch}" if branch else "HEAD"
    head = _git_output(repo_dir, "rev-parse", "--verify", "--quiet", branch_ref)
    # why: a landed fix retires the names of the tree before it, a ledger commit does not, and doubt keeps them.
    changed = _git_output(repo_dir, "diff", "--name-only", "-z", "--no-renames", base, (head or "HEAD").strip(), "--")
    return changed is None or all(is_metadata_path(path) for path in changed.split("\0") if path)


def _halt_failed_tests(context: FlowContext, result: StageResult) -> dict[str, Any] | None:
    for own_evidence in (_executor_failed_tests, _child_failed_tests):
        if (record := own_evidence(result.payload)) is not None:
            return record
    # why: the record is cleared on stage entry, so a run of the halted stage outranks the Stage 3 package it carries.
    if ran_tests():
        latest = last_failed_tests(functools.partial(_is_current_base, context))
        return latest.record() if latest is not None else None
    return _review_failed_tests(result.payload)


def _drop_failed_tests(result: StageResult) -> None:
    if _FAILED_TESTS_KEY in result.payload:
        result.payload = {key: value for key, value in result.payload.items() if key != _FAILED_TESTS_KEY}


def _attach_failed_tests(context: FlowContext, stage: FlowStage, result: StageResult) -> None:
    _drop_failed_tests(result)
    if result.status not in _HALTED_STATUSES or (record := _halt_failed_tests(context, result)) is None:
        return
    result.payload = {**result.payload, _FAILED_TESTS_KEY: record}
    failed = FailedTests(tuple(record["names"]), record["omitted"])
    context.log(f"Stage '{stage.value}' halted: {failed.log_text()}")


def _start_test_run_record(context: FlowContext | None = None, stages: Sequence[FlowStage] = ()) -> None:
    forget_test_runs()
    earlier_results = context.stage_results if context is not None else {}
    for stage in stages:
        if (earlier := earlier_results.get(stage.value)) is not None:
            _drop_failed_tests(earlier)
