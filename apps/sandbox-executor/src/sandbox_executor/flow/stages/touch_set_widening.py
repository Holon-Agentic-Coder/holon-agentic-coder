from __future__ import annotations

import os
from collections.abc import Iterable, Mapping, Sequence
from pathlib import PurePosixPath
from typing import Any

from sandbox_executor.flow.admission import record_admission
from sandbox_executor.flow.admission_decision import AdmissionDecision, decide_admission
from sandbox_executor.flow.admission_lock import AdmissionLockError, admission_lock
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.git_refs import (
    ORIGIN_REF_PREFIX,
    _append_ledger_row,
    _has_origin_remote,
    _origin_has_branch,
    _parse_ledger_revision,
    _read_ledger_rows,
)
from sandbox_executor.flow.stages.plan_scope_exclusion import _excluded_path_refusals
from sandbox_executor.flow.test_evidence import recorded_test_pass_rate
from sandbox_executor.intent_refresh import (
    ENGINE_RECORDED_STAGE_KEY,
    SCOPE_EXPANSION_FIELD,
    is_engine_recorded_expansion,
    listed_expansion_path,
)
from sandbox_executor.ledger.order import utc_now_z
from sandbox_executor.module_budget_guard import budget_config_changes
from sandbox_executor.plan_paths import is_row_of_plan
from sandbox_executor.touch_set import TouchSet, TouchSetEntry, entry_matches, is_literal_entry, normalise_touch_path
from sandbox_executor.touch_set_companions import is_companion_of_touch_set

_EXECUTE_WIDENING_STAGE = "execute"
_PLAN_WIDENING_STAGE = "plan"

MAX_BOUNDED_COMPANION_FILES = 5
_EXPANSION_FLAG_KEYS = ("touch_set_expansion_requested", "expansion_requested")
_EXPANSION_PATH_KEYS = ("touch_set_expansion", "requested_touch_set_expansion")
_GLOB_CHARS = ("*", "?", "[")


def _widening_entries(paths: Iterable[str], reason: str, stage: str) -> list[dict[str, str]]:
    return [{"path": path, "reason": reason, ENGINE_RECORDED_STAGE_KEY: stage} for path in paths]


def _stored_expansions(intent_data: Mapping[str, Any] | None) -> list[Any]:
    stored = (intent_data or {}).get(SCOPE_EXPANSION_FIELD)
    if isinstance(stored, list):
        return list(stored)
    return [] if stored is None else [stored]


def _record_scope_expansion(intent_data: dict[str, Any], entries: Sequence[Mapping[str, str]]) -> None:
    expansions = _stored_expansions(intent_data)
    listed = {listed_expansion_path(item) for item in expansions}
    for entry in entries:
        if listed_expansion_path(entry) not in listed:
            listed.add(listed_expansion_path(entry))
            expansions.append(dict(entry))
    intent_data[SCOPE_EXPANSION_FIELD] = expansions


def _follows_touch_set_violation(intent_data: Mapping[str, Any] | None) -> bool:
    return any(
        is_engine_recorded_expansion(item) and item.get(ENGINE_RECORDED_STAGE_KEY) == _EXECUTE_WIDENING_STAGE
        for item in _stored_expansions(intent_data)
    )


def is_passing_execution(record: Mapping[str, Any] | None) -> bool:
    return record is not None and recorded_test_pass_rate(record.get("test_pass_rate")) == 1.0


def explicit_expansion_requested(record: Mapping[str, Any] | None, files: Sequence[str]) -> bool:
    if not record or not files:
        return False
    if any(record.get(key) is True for key in _EXPANSION_FLAG_KEYS):
        return True
    required = {normalise_touch_path(path) for path in files if normalise_touch_path(path)}
    if not required:
        return False
    for key in _EXPANSION_PATH_KEYS:
        raw = record.get(key)
        if not isinstance(raw, Sequence) or isinstance(raw, str | bytes):
            continue
        requested = {normalise_touch_path(item) for item in raw if isinstance(item, str) and normalise_touch_path(item)}
        if requested and required.issubset(requested):
            return True
    return False


def _is_literal_touch_entry(entry: TouchSetEntry) -> bool:
    return is_literal_entry(entry) and not any(char in entry.path for char in _GLOB_CHARS)


def _same_package_sibling(entry_parts: tuple[str, ...], cand_parts: tuple[str, ...]) -> bool:
    if len(entry_parts) < 2 or entry_parts[:-1] != cand_parts[:-1] or entry_parts[-1] == cand_parts[-1]:
        return False
    if not (entry_parts[-1].endswith(".py") and cand_parts[-1].endswith(".py")):
        return False
    parents = entry_parts[:-1]
    if "src" in parents:
        return True
    if "tests" in parents:
        tests_idx = len(parents) - 1 - parents[::-1].index("tests")
        # why: root tests/ files are suite-wide and must not be widened implicitly as siblings
        return len(parents) - 1 > tests_idx
    return False


def _is_test_mirror(entry_parts: tuple[str, ...], cand_parts: tuple[str, ...]) -> bool:
    parents = entry_parts[:-1]
    if "src" not in parents or not entry_parts[-1].endswith(".py"):
        return False
    src_idx = len(parents) - 1 - parents[::-1].index("src")
    tests_prefix = (*entry_parts[:src_idx], "tests")
    if len(cand_parts) <= len(tests_prefix) or cand_parts[: len(tests_prefix)] != tests_prefix:
        return False
    cand_name = cand_parts[-1]
    if not (cand_name.startswith("test_") and cand_name.endswith(".py")):
        return False
    entry_stem = PurePosixPath(entry_parts[-1]).stem
    cand_stem = PurePosixPath(cand_name).stem
    return bool(entry_stem) and entry_stem != "__init__" and entry_stem in cand_stem


def _is_bounded_companion(declared: TouchSet, path: str) -> bool:
    if is_companion_of_touch_set(declared, path):
        return True
    cand_parts = PurePosixPath(path).parts
    for entry in declared.entries:
        if not _is_literal_touch_entry(entry):
            continue
        entry_parts = PurePosixPath(entry.path).parts
        if _same_package_sibling(entry_parts, cand_parts) or _is_test_mirror(entry_parts, cand_parts):
            return True
    return False


def are_bounded_companions(
    declared: TouchSet, files: Sequence[str], *, max_files: int = MAX_BOUNDED_COMPANION_FILES
) -> bool:
    normalised = [normalise_touch_path(path) for path in files]
    if not normalised or any(not path for path in normalised) or len(normalised) > max_files:
        return False
    if budget_config_changes(normalised):
        return False
    return all(_is_bounded_companion(declared, path) for path in normalised)


def widen_touch_set(declared: TouchSet, files: Sequence[str]) -> TouchSet:
    entries = list(declared.entries)
    for raw in files:
        path = normalise_touch_path(raw)
        if path and not any(entry_matches(entry, path) for entry in entries):
            entries.append(TouchSetEntry(path))
    return TouchSet(tuple(entries))


def readmit_widened_touch_set(context: FlowContext, widened: TouchSet) -> AdmissionDecision:
    if context.dry_run:
        return decide_admission(context, None, None, None, own=widened)
    try:
        with admission_lock(context.target_worktree, None, report=context.log):
            return record_admission(context, decide_admission(context, None, None, None, own=widened))
    except AdmissionLockError as exc:
        return AdmissionDecision(False, reason=f"the admission lock could not be taken: {exc}", refusal_kind=exc.kind)


def _latest_plan_row(repo_dir: str, ref: str, plan_branch: str) -> dict[str, Any] | None:
    rows = _read_ledger_rows(repo_dir, ref, "plans.jsonl")
    best: tuple[tuple[int, int], dict[str, Any]] | None = None
    for index, row in enumerate(rows):
        if not is_row_of_plan(row, plan_branch):
            continue
        rank = (_parse_ledger_revision(row), index)
        if best is None or rank > best[0]:
            best = (rank, row)
    return best[1] if best is not None else None


def _persist_widened_plan_touch_set(
    context: FlowContext, widened: TouchSet, widening: Sequence[Mapping[str, str]]
) -> None:
    _record_scope_expansion(context.intent_data, widening)
    plan_branch = str(context.plan_branch or "")
    repo_dir = context.target_worktree
    if context.dry_run or not plan_branch or not repo_dir or not os.path.exists(os.path.join(repo_dir, ".git")):
        return
    if not _has_origin_remote(repo_dir) or not _origin_has_branch(repo_dir, plan_branch):
        return
    base_row = _latest_plan_row(repo_dir, f"{ORIGIN_REF_PREFIX}{plan_branch}", plan_branch)
    if base_row is None:
        return
    prior_revision = _parse_ledger_revision(base_row)
    widened_row = {
        **base_row,
        "touch_set": widened.to_row(),
        "ledger_revision": max(2, prior_revision + 1),
        "created_at": utc_now_z(),
    }
    plan_id = str(base_row.get("plan_id") or plan_branch)
    message = f"execute: widen touch set for {plan_id}"
    write_error = _append_ledger_row(context, plan_branch, "plans.jsonl", widened_row, message)
    if write_error:
        context.log(f"Warning: could not persist widened touch set on '{plan_branch}': {write_error}")


def try_preserve_passing_widening(
    context: FlowContext,
    declared: TouchSet | None,
    files: Sequence[str],
    source: Mapping[str, Any],
    *,
    execution_branch: str | None = None,
) -> tuple[bool, TouchSet | None, AdmissionDecision | None]:
    if declared is None or not files or not is_passing_execution(source):
        return False, None, None
    if budget_config_changes(files) or _excluded_path_refusals(context.intent_data, files):
        return False, None, None
    if not (are_bounded_companions(declared, files) or explicit_expansion_requested(source, files)):
        return False, None, None
    widened = widen_touch_set(declared, files)
    decision = readmit_widened_touch_set(context, widened)
    if not decision.admitted:
        return False, widened, decision
    branch_label = execution_branch or str(context.execution_branch or "execution")
    reason = f"execution {branch_label} widened touch set on passing run"
    widening = _widening_entries(files, reason, _EXECUTE_WIDENING_STAGE)
    _persist_widened_plan_touch_set(context, widened, widening)
    context.log(
        f"Stage 3: preserved passing execution '{branch_label}' after widening touch set with {', '.join(files)}."
    )
    return True, widened, decision
