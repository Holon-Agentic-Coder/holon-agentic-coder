from __future__ import annotations

import contextlib
import json
import os
import posixpath
import re
import shutil
import subprocess
import tarfile
import tempfile
from collections.abc import Generator, Sequence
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
_MISSING_PYTEST_MARKERS = ("No module named pytest", "No module named 'pytest'")
_SELECTOR_FILTER_PLUGIN = "holon_proof_selector_filter"
_SELECTOR_FILTER_SOURCE = """\
import json, os, sys
from pathlib import Path

import pytest

try:
    from _pytest.nodeid import NodeId as _NodeId
except ImportError:
    _NodeId = None

SELECTORS = tuple(json.loads(Path(__file__).with_name("selectors.json").read_text(encoding="utf-8")))


def _matches(node_id):
    norm = node_id.replace("\\\\", "/").removeprefix("./")
    return any(norm == sel or norm.startswith(f"{sel}[") for sel in SELECTORS)


@pytest.hookimpl(trylast=True)
def pytest_sessionstart(session):
    plugin_dir = str(Path(__file__).parent)
    sys.path[:] = [entry for entry in sys.path if entry != plugin_dir]
    kept = [p for p in os.environ.get("PYTHONPATH", "").split(os.pathsep) if p and p != plugin_dir]
    if kept:
        os.environ["PYTHONPATH"] = os.pathsep.join(kept)
    else:
        os.environ.pop("PYTHONPATH", None)


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(config, items):
    kept, dropped = [], []
    for item in items:
        raw = item.nodeid
        node_id = str(config.cwd_relative_nodeid(_NodeId.parse(raw) if (_NodeId and isinstance(raw, str)) else raw))
        (kept if _matches(node_id) else dropped).append(item)
    if dropped:
        config.hook.pytest_deselected(items=dropped)
        items[:] = kept
"""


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


def _matching_records(records: tuple[TestFailureRecord, ...], selector: str) -> list[TestFailureRecord]:
    target = selector.replace("\\", "/").removeprefix("./")
    param_prefix = f"{target}["
    matched: list[TestFailureRecord] = []
    for record in records:
        recorded = record.node_id.replace("\\", "/").removeprefix("./")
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


def _selector_error_targets(selector: str) -> tuple[str, ...]:
    file_part = selector.split("::", 1)[0].replace("\\", "/").removeprefix("./")
    targets = [file_part]
    parent = posixpath.dirname(file_part)
    while True:
        for name in ("conftest.py", "__init__.py"):
            targets.append(f"{parent}/{name}" if parent else name)
        if not parent:
            break
        parent = posixpath.dirname(parent)
    return tuple(targets)


def _root_prefixes(root_dir: str) -> tuple[str, ...]:
    if not root_dir:
        return ()
    candidates = (root_dir, os.path.realpath(root_dir))
    return tuple(dict.fromkeys(path.replace("\\", "/").rstrip("/") for path in candidates if path))


def _text_mentions_target(text: str, target: str, root_prefixes: tuple[str, ...] = ()) -> bool:
    if not text or not target:
        return False
    normalised = text.replace("\\", "/")
    candidates = (target, *(f"{prefix}/{target}" for prefix in root_prefixes))
    for candidate in candidates:
        prefix = r"(?:^|[\s'\"`(])(?:\./)?" if candidate == target else r"(?:^|[\s'\"`(])"
        if re.search(rf"{prefix}{re.escape(candidate)}(?:$|[:\s'\"`.,)])", normalised, re.MULTILINE):
            return True
    return False


def _collection_error_for_selector(
    selector: str, records: RunRecords, root_prefixes: tuple[str, ...] = ()
) -> str | None:
    targets = _selector_error_targets(selector)
    for record in records.records:
        if record.outcome != "error" or record.phase != "collect":
            continue
        haystack = "\n".join(part for part in (record.node_id, record.message, record.text) if part)
        if any(_text_mentions_target(haystack, target, root_prefixes) for target in targets):
            return _first_output_line(record.text) or record.message.strip()[:200] or "collection failed on target"
    return None


def _classify_base_selector_from_records(
    selector: str, records: RunRecords, root_prefixes: tuple[str, ...] = ()
) -> BaseSelectorResult:
    matched = _matching_records(records.records, selector)
    if matched:
        failing = [record for record in matched if record.outcome in ("failed", "error")]
        if failing:
            detail = failing[0].message.strip() or f"{failing[0].outcome} on target branch"
            return BaseSelectorResult(selector, BASE_STATUS_NOT_PASSING, detail)
        if any(record.outcome == "passed" for record in matched):
            return BaseSelectorResult(selector, BASE_STATUS_PASSED, "passed on target branch code")
        return BaseSelectorResult(selector, BASE_STATUS_NOT_PASSING, "skipped on target branch code")
    if error_reason := _collection_error_for_selector(selector, records, root_prefixes):
        return BaseSelectorResult(selector, BASE_STATUS_NOT_PASSING, error_reason)
    return BaseSelectorResult(selector, BASE_STATUS_NOT_MEASURED, "not collected on target branch")


def _classify_base_unreadable(
    selectors: tuple[str, ...], rerun: RerunResult, entry: dict[str, Any] | None
) -> BaseProofRun:
    if any(marker in rerun.output for marker in _MISSING_PYTEST_MARKERS):
        reason = "pytest could not start on target branch"
        return BaseProofRun({s: BaseSelectorResult(s, BASE_STATUS_NOT_MEASURED, reason) for s in selectors}, entry)
    reason = f"target branch run exited with code {rerun.exit_code} without readable results"
    return BaseProofRun({s: BaseSelectorResult(s, BASE_STATUS_NOT_MEASURED, reason) for s in selectors}, entry, reason)


def _unmeasured_base_reason(rerun: RerunResult) -> str:
    if not rerun.ran:
        return "target branch run could not start or timed out"
    if rerun.records is not None and rerun.records.ended_early:
        return "target branch run ended early"
    if rerun.exit_code == _PYTEST_INTERNAL_ERROR:
        return "pytest internal error on target branch"
    return ""


def _classify_base_run(selectors: tuple[str, ...], rerun: RerunResult) -> BaseProofRun:
    entry = (
        run_entry(CRITERION_PROOF_BASE_SOURCE, TEST_MODE_TARGETED, rerun.seconds) if rerun.seconds is not None else None
    )
    if unmeasured := _unmeasured_base_reason(rerun):
        return BaseProofRun({s: BaseSelectorResult(s, BASE_STATUS_NOT_MEASURED, unmeasured) for s in selectors}, entry)
    records = rerun.records
    if records is None or not records.readable:
        return _classify_base_unreadable(selectors, rerun, entry)
    root_prefixes = _root_prefixes(rerun.cwd)
    results = {
        selector: _classify_base_selector_from_records(selector, records, root_prefixes) for selector in selectors
    }
    failure_reason = next(
        (res.reason for res in results.values() if res.status == BASE_STATUS_NOT_PASSING and res.reason), ""
    )
    return BaseProofRun(results, entry, failure_reason)


def _unique_selector_files(selectors: tuple[str, ...]) -> tuple[str, ...]:
    files = (selector.split("::", 1)[0].replace("\\", "/").removeprefix("./") for selector in selectors)
    return tuple(dict.fromkeys(path for path in files if path))


@contextlib.contextmanager
def _selector_filter_session(
    selectors: tuple[str, ...], env: dict[str, str]
) -> Generator[tuple[tuple[str, ...], dict[str, str]]]:
    normalised = tuple(selector.replace("\\", "/").removeprefix("./") for selector in selectors)
    files = _unique_selector_files(normalised)
    plugin_dir = tempfile.mkdtemp(prefix="holon-proof-filter-")
    try:
        with open(os.path.join(plugin_dir, f"{_SELECTOR_FILTER_PLUGIN}.py"), "w", encoding="utf-8") as handle:
            handle.write(_SELECTOR_FILTER_SOURCE)
        with open(os.path.join(plugin_dir, "selectors.json"), "w", encoding="utf-8") as handle:
            json.dump(list(normalised), handle)
        # why: PYTHONPATH reaches uv, python -m pytest, and test subprocesses so pytest loads the selector filter
        # why: plugin; pytest_sessionstart strips the plugin directory before test modules import or run.
        python_path = os.pathsep.join(part for part in (plugin_dir, env.get("PYTHONPATH")) if part)
        args = ("--continue-on-collection-errors", "-p", _SELECTOR_FILTER_PLUGIN, *files)
        yield args, {**env, "PYTHONPATH": python_path}
    finally:
        shutil.rmtree(plugin_dir, ignore_errors=True)


def run_head_proof_tests(
    repo_dir: str,
    selectors: Sequence[str],
    *,
    session: SessionRun = run_in_process_group,
) -> HeadProofRun:
    unique = tuple(dict.fromkeys(selectors))
    if not unique:
        return HeadProofRun({})
    # why: NO_BYTECODE_OVERLAY applies to uv, python -m pytest, and test subprocesses so the repo stays clean.
    env = {**frozen_env(cwd=repo_dir), **NO_BYTECODE_OVERLAY}
    with _selector_filter_session(unique, env) as (args, filtered_env):
        rerun = run_failing_ids(args, filtered_env, repo_dir, session, records=RecordRequest())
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
    files = {path for path in changed if _is_test_module(path)}
    files.update(file_part for selector in selectors if (file_part := selector.split("::", 1)[0]))
    return tuple(sorted(files))


def _snapshot_env(repo_dir: str, target_branch: str, root: str) -> dict[str, str]:
    # why: NO_BYTECODE_OVERLAY and PYTHONPATH apply to git init/add/commit, uv, python -m pytest, and test
    # why: subprocesses in the snapshot so bytecode is suppressed and src/ resolves from the target branch.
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
        with _selector_filter_session(unique, env) as (args, filtered_env):
            rerun = run_failing_ids(args, filtered_env, root, session, records=RecordRequest())
        return _classify_base_run(unique, rerun)
    except (OSError, subprocess.SubprocessError, tarfile.TarError, RuntimeError) as exc:
        reason = f"target branch proof run failed ({type(exc).__name__})"
        return BaseProofRun({s: BaseSelectorResult(s, BASE_STATUS_NOT_MEASURED, reason) for s in unique})
    finally:
        shutil.rmtree(root, ignore_errors=True)
