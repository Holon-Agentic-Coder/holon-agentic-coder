from __future__ import annotations

import os
import shutil
import subprocess
import tarfile
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from sandbox_executor.entrypoint.base_snapshot import _extract_snapshot, _init_snapshot_git_repo, _merge_base
from sandbox_executor.entrypoint.executor.self_check_base_tests import NO_BYTECODE_OVERLAY
from sandbox_executor.entrypoint.executor.self_check_skipped_cases import copy_head_file
from sandbox_executor.entrypoint.executor_impacted_tests import _is_test_module
from sandbox_executor.entrypoint.failure_records import RecordRequest, RunRecords, TestFailureRecord
from sandbox_executor.entrypoint.targeted_test_mode import TEST_MODE_TARGETED
from sandbox_executor.entrypoint.test_failure_classify import (
    BaseSnapshot,
    RerunResult,
    SessionRun,
    changed_paths_since_merge_base,
    run_failing_ids,
)
from sandbox_executor.entrypoint.test_measurement import run_in_process_group
from sandbox_executor.entrypoint.test_run_entries import run_entry
from sandbox_executor.entrypoint.uv_lock import frozen_env

CRITERION_PROOF_HEAD_SOURCE = "criterion_proof_head"
CRITERION_PROOF_BASE_SOURCE = "criterion_proof_base"
BASE_STATUS_PASSED = "passed"
BASE_STATUS_NOT_PASSING = "not_passing"
BASE_STATUS_NOT_MEASURED = "not_measured"

_PYTEST_INTERNAL_ERROR = 3
_PYTEST_FAILURE_CODES = (1, 2)
_MISSING_PYTEST_MARKERS = ("No module named pytest", "No module named 'pytest'")


@dataclass(frozen=True)
class HeadSelectorResult:
    selector: str
    passed: bool
    reason: str = ""


@dataclass(frozen=True)
class BaseSelectorResult:
    selector: str
    status: str
    reason: str = ""


@dataclass(frozen=True)
class HeadProofRun:
    results: dict[str, HeadSelectorResult]
    run_entry: dict[str, Any] | None = None


@dataclass(frozen=True)
class BaseProofRun:
    results: dict[str, BaseSelectorResult]
    run_entry: dict[str, Any] | None = None
    failure_reason: str = ""


def _normalised_node_id(node_id: str) -> str:
    return node_id.replace("\\", "/").removeprefix("./")


def _matching_records(records: tuple[TestFailureRecord, ...], selector: str) -> list[TestFailureRecord]:
    target = _normalised_node_id(selector)
    param_prefix = f"{target}["
    matched: list[TestFailureRecord] = []
    for record in records:
        recorded = _normalised_node_id(record.node_id)
        if recorded == target or recorded.startswith(param_prefix):
            matched.append(record)
    return matched


def _classify_head_selector(selector: str, records: RunRecords) -> HeadSelectorResult:
    matched = _matching_records(records.records, selector)
    if not matched:
        return HeadSelectorResult(selector, False, "test was not found or produced no result in the named file")
    failing = [record for record in matched if record.outcome in ("failed", "error")]
    if failing:
        detail = failing[0].message.strip() or f"test {failing[0].outcome} on execution branch"
        return HeadSelectorResult(selector, False, detail)
    if any(record.outcome == "passed" for record in matched):
        return HeadSelectorResult(selector, True)
    return HeadSelectorResult(selector, False, "test was only skipped and never passed")


def _first_output_line(output: str) -> str:
    for line in output.splitlines():
        stripped = line.strip()
        if stripped and any(
            token in stripped for token in ("Error", "ERROR", "FAILED", "ModuleNotFoundError", "ImportError")
        ):
            return stripped[:200]
    for line in output.splitlines():
        if stripped := line.strip():
            return stripped[:200]
    return ""


def _collection_error_reason(records: RunRecords, output: str) -> str:
    for record in records.records:
        if record.outcome == "error" and record.message.strip():
            return record.message.strip()[:200]
    excerpt = _first_output_line(output)
    return excerpt or "failed collection or import on target branch"


def _classify_base_selector_from_records(selector: str, rerun: RerunResult, records: RunRecords) -> BaseSelectorResult:
    matched = _matching_records(records.records, selector)
    if matched:
        failing = [record for record in matched if record.outcome in ("failed", "error")]
        if failing:
            detail = failing[0].message.strip() or f"{failing[0].outcome} on target branch"
            return BaseSelectorResult(selector, BASE_STATUS_NOT_PASSING, detail)
        if any(record.outcome == "passed" for record in matched):
            return BaseSelectorResult(selector, BASE_STATUS_PASSED, "passed on target branch code")
        return BaseSelectorResult(selector, BASE_STATUS_NOT_PASSING, "skipped on target branch code")
    if rerun.exit_code != 0 or records.errors > 0 or records.failures > 0:
        return BaseSelectorResult(selector, BASE_STATUS_NOT_PASSING, _collection_error_reason(records, rerun.output))
    return BaseSelectorResult(selector, BASE_STATUS_NOT_PASSING, "not collected on target branch")


def _classify_base_unreadable(selectors: tuple[str, ...], rerun: RerunResult) -> BaseProofRun:
    entry = run_entry(CRITERION_PROOF_BASE_SOURCE, TEST_MODE_TARGETED, rerun.seconds) if rerun.seconds else None
    if any(marker in rerun.output for marker in _MISSING_PYTEST_MARKERS):
        reason = "pytest could not start on target branch"
        return BaseProofRun({s: BaseSelectorResult(s, BASE_STATUS_NOT_MEASURED, reason) for s in selectors}, entry)
    if rerun.exit_code in _PYTEST_FAILURE_CODES:
        excerpt = _first_output_line(rerun.output)
        reason = f"target branch run failed before results ({excerpt})" if excerpt else "collection failed on target"
        return BaseProofRun(
            {s: BaseSelectorResult(s, BASE_STATUS_NOT_PASSING, reason) for s in selectors}, entry, reason
        )
    reason = f"target branch run exited with code {rerun.exit_code} without readable results"
    return BaseProofRun({s: BaseSelectorResult(s, BASE_STATUS_NOT_MEASURED, reason) for s in selectors}, entry, reason)


def _classify_base_run(selectors: tuple[str, ...], rerun: RerunResult) -> BaseProofRun:
    entry = (
        run_entry(CRITERION_PROOF_BASE_SOURCE, TEST_MODE_TARGETED, rerun.seconds) if rerun.seconds is not None else None
    )
    records = rerun.records
    if not rerun.ran:
        reason = "target branch run could not start or timed out"
        return BaseProofRun({s: BaseSelectorResult(s, BASE_STATUS_NOT_MEASURED, reason) for s in selectors}, entry)
    if records is not None and records.ended_early:
        reason = "target branch run ended early"
        return BaseProofRun({s: BaseSelectorResult(s, BASE_STATUS_NOT_MEASURED, reason) for s in selectors}, entry)
    if rerun.exit_code == _PYTEST_INTERNAL_ERROR:
        reason = "pytest internal error on target branch"
        return BaseProofRun({s: BaseSelectorResult(s, BASE_STATUS_NOT_MEASURED, reason) for s in selectors}, entry)
    if records is None or not records.readable:
        return _classify_base_unreadable(selectors, rerun)
    results = {selector: _classify_base_selector_from_records(selector, rerun, records) for selector in selectors}
    failure_reasons = [res.reason for res in results.values() if res.status == BASE_STATUS_NOT_PASSING and res.reason]
    return BaseProofRun(results, entry, failure_reasons[0] if failure_reasons else "")


def run_head_proof_tests(
    repo_dir: str,
    selectors: Sequence[str],
    *,
    session: SessionRun = run_in_process_group,
) -> HeadProofRun:
    unique = tuple(dict.fromkeys(selectors))
    if not unique:
        return HeadProofRun({})
    env = {**frozen_env(cwd=repo_dir), **NO_BYTECODE_OVERLAY}
    rerun = run_failing_ids(unique, env, repo_dir, session, records=RecordRequest())
    entry = (
        run_entry(CRITERION_PROOF_HEAD_SOURCE, TEST_MODE_TARGETED, rerun.seconds) if rerun.seconds is not None else None
    )
    records = rerun.records
    if not rerun.ran or records is None or not records.readable or records.ended_early:
        reason = "execution branch test run ended without a readable result"
        return HeadProofRun({s: HeadSelectorResult(s, False, reason) for s in unique}, entry)
    return HeadProofRun({selector: _classify_head_selector(selector, records) for selector in unique}, entry)


def _overlay_test_files(repo_dir: str, target_branch: str, selectors: tuple[str, ...]) -> tuple[str, ...]:
    changed = changed_paths_since_merge_base(repo_dir, target_branch) or frozenset()
    test_files = {path for path in changed if _is_test_module(path)}
    for selector in selectors:
        file_part = selector.split("::", 1)[0]
        if file_part:
            test_files.add(file_part)
    return tuple(sorted(test_files))


def _snapshot_env(repo_dir: str, target_branch: str, root: str) -> dict[str, str]:
    env = {**BaseSnapshot(repo_dir, target_branch).environment(root), **NO_BYTECODE_OVERLAY}
    src_dir = os.path.join(root, "src")
    if not env.get("PYTHONPATH") and os.path.isdir(src_dir):
        env["PYTHONPATH"] = src_dir
    return env


def run_base_proof_tests(
    repo_dir: str,
    target_branch: str,
    selectors: Sequence[str],
    *,
    session: SessionRun = run_in_process_group,
) -> BaseProofRun:
    unique = tuple(dict.fromkeys(selectors))
    if not unique:
        return BaseProofRun({})
    commit = _merge_base(repo_dir, target_branch)
    if commit is None:
        reason = f"merge base with {target_branch} could not be read"
        return BaseProofRun({s: BaseSelectorResult(s, BASE_STATUS_NOT_MEASURED, reason) for s in unique})
    overlay_files = _overlay_test_files(repo_dir, target_branch, unique)
    root = tempfile.mkdtemp(prefix="holon-criterion-proof-base-")
    try:
        if not _extract_snapshot(repo_dir, commit, root):
            reason = f"target branch snapshot of {target_branch} could not be extracted"
            return BaseProofRun({s: BaseSelectorResult(s, BASE_STATUS_NOT_MEASURED, reason) for s in unique})
        for path in overlay_files:
            copy_head_file(repo_dir, root, path)
        env = _snapshot_env(repo_dir, target_branch, root)
        if not _init_snapshot_git_repo(root, env):
            reason = f"target branch snapshot git setup failed for {target_branch}"
            return BaseProofRun({s: BaseSelectorResult(s, BASE_STATUS_NOT_MEASURED, reason) for s in unique})
        rerun = run_failing_ids(unique, env, root, session, records=RecordRequest())
        return _classify_base_run(unique, rerun)
    except (OSError, subprocess.SubprocessError, tarfile.TarError, RuntimeError) as exc:
        reason = f"target branch proof run failed ({type(exc).__name__})"
        return BaseProofRun({s: BaseSelectorResult(s, BASE_STATUS_NOT_MEASURED, reason) for s in unique})
    finally:
        shutil.rmtree(root, ignore_errors=True)
