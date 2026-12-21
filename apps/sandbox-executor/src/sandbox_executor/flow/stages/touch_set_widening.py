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
    _append_ledger_row,
    _execution_parent_plan_branch,
    _has_origin_remote,
    _parse_ledger_revision,
    _read_ledger_rows,
    _resolve_branch_ref,
)
from sandbox_executor.flow.stages.plan_scope_exclusion import _excluded_path_refusals
from sandbox_executor.flow.stages.root_scope_widening import decide_root_scope_admission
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
from sandbox_executor.touch_set import (
    TouchSet,
    TouchSetEntry,
    entry_matches,
    is_literal_entry,
    normalise_touch_path,
)
from sandbox_executor.touch_set_companions import is_companion_of_touch_set

_EXECUTE_WIDENING_STAGE = "execute"
_PLAN_WIDENING_STAGE = "plan"
MAX_BOUNDED_COMPANION_FILES = 5
_EXPANSION_FLAG_KEYS = ("touch_set_expansion_requested", "expansion_requested")
_EXPANSION_PATH_KEYS = ("touch_set_expansion", "requested_touch_set_expansion")


def _widening_entries(paths: Iterable[str], reason: str, stage: str) -> list[dict[str, str]]:
    return [{"path": path, "reason": reason, ENGINE_RECORDED_STAGE_KEY: stage} for path in paths]


def _stored_expansions(intent_data: Mapping[str, Any] | None) -> list[Any]:
    stored = (intent_data or {}).get(SCOPE_EXPANSION_FIELD)
    if isinstance(stored, list):
        return list(stored)
    return [] if stored is None else [stored]


def _merge_widening_entries(existing: Any, entries: Sequence[Mapping[str, str]]) -> list[Any]:
    merged: list[Any] = list(existing) if isinstance(existing, list) else ([] if existing is None else [existing])
    listed = {listed_expansion_path(item) for item in merged}
    for entry in entries:
        path = listed_expansion_path(entry)
        if path not in listed:
            listed.add(path)
            merged.append(dict(entry))
    return merged


def _record_scope_expansion(intent_data: dict[str, Any], entries: Sequence[Mapping[str, str]]) -> None:
    intent_data[SCOPE_EXPANSION_FIELD] = _merge_widening_entries(intent_data.get(SCOPE_EXPANSION_FIELD), entries)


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
    normalised = [normalise_touch_path(path) for path in files]
    if not all(normalised):
        return False
    requested: set[str] = set()
    for key in _EXPANSION_PATH_KEYS:
        value = record.get(key)
        if isinstance(value, list | tuple | set):
            requested.update(
                normalised_item
                for item in value
                if isinstance(item, str) and (normalised_item := normalise_touch_path(item))
            )
    return bool(requested) and all(path in requested for path in normalised)


def _is_sibling_python_module(declared_path: str, candidate_path: str) -> bool:
    if not (declared_path.endswith(".py") and candidate_path.endswith(".py")):
        return False
    declared_posix = PurePosixPath(declared_path)
    candidate_posix = PurePosixPath(candidate_path)
    if declared_posix.parent != candidate_posix.parent:
        return False
    parents = declared_posix.parts[:-1]
    if "src" in parents:
        return True
    if "tests" in parents:
        tests_idx = len(parents) - 1 - parents[::-1].index("tests")
        return len(parents) - 1 > tests_idx
    return False


def _is_test_mirror_of_source(declared_path: str, candidate_path: str) -> bool:
    if not (declared_path.endswith(".py") and candidate_path.endswith(".py")):
        return False
    declared_posix = PurePosixPath(declared_path)
    candidate_posix = PurePosixPath(candidate_path)
    declared_parents = declared_posix.parts[:-1]
    if not candidate_posix.name.startswith("test_") or "src" not in declared_parents:
        return False
    src_idx = len(declared_parents) - 1 - declared_parents[::-1].index("src")
    expected_prefix = (*declared_posix.parts[:src_idx], "tests")
    candidate_parts = candidate_posix.parts
    if len(candidate_parts) <= len(expected_prefix) or candidate_parts[: len(expected_prefix)] != expected_prefix:
        return False
    declared_stem = declared_posix.stem
    if not declared_stem or declared_stem == "__init__":
        return False
    candidate_suffix = candidate_posix.stem.removeprefix("test_")
    return (
        candidate_suffix == declared_stem
        or candidate_suffix.startswith(f"{declared_stem}_")
        or candidate_suffix.endswith(f"_{declared_stem}")
        or f"_{declared_stem}_" in candidate_suffix
    )


def are_bounded_companions(
    declared: TouchSet,
    files: Sequence[str],
    *,
    max_files: int = MAX_BOUNDED_COMPANION_FILES,
) -> bool:
    if not files or len(files) > max_files or budget_config_changes(list(files)):
        return False
    normalised_files = [normalise_touch_path(path) for path in files]
    if not all(normalised_files):
        return False
    literals = [entry.path for entry in declared.entries if is_literal_entry(entry)]
    for path in normalised_files:
        if is_companion_of_touch_set(declared, path):
            continue
        if any(
            _is_sibling_python_module(entry_path, path) or _is_test_mirror_of_source(entry_path, path)
            for entry_path in literals
        ):
            continue
        return False
    return True


def widen_touch_set(declared: TouchSet, files: Sequence[str]) -> TouchSet:
    entries = list(declared.entries)
    for path in files:
        normalised = normalise_touch_path(path)
        if normalised and not any(entry_matches(entry, normalised) for entry in entries):
            entries.append(TouchSetEntry(normalised))
    return TouchSet(tuple(entries))


def readmit_widened_touch_set(context: FlowContext, widened: TouchSet) -> AdmissionDecision:
    if context.dry_run:
        return decide_admission(context, None, None, None, own=widened)
    try:
        with admission_lock(context.target_worktree, None, report=context.log):
            return record_admission(context, decide_admission(context, None, None, None, own=widened))
    except AdmissionLockError as exc:
        return AdmissionDecision(False, reason=f"the admission lock could not be taken: {exc}", refusal_kind=exc.kind)


def _latest_plan_row(repo_dir: str, plan_branch: str) -> dict[str, Any] | None:
    ref = _resolve_branch_ref(repo_dir, plan_branch)
    if not ref:
        return None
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
    context: FlowContext,
    widened: TouchSet,
    widening: Sequence[Mapping[str, str]],
    *,
    execution_branch: str | None = None,
) -> str | None:
    exec_branch = execution_branch or str(context.execution_branch or "")
    plan_branch = (
        str(context.plan_branch or "") or (_execution_parent_plan_branch(exec_branch) if exec_branch else None) or ""
    )
    repo_dir = context.target_worktree
    if (
        context.dry_run
        or not plan_branch
        or not repo_dir
        or not os.path.exists(os.path.join(repo_dir, ".git"))
        or not _has_origin_remote(repo_dir)
    ):
        return None
    latest = _latest_plan_row(repo_dir, plan_branch)
    if latest is None:
        return None
    superseding = {
        **latest,
        "touch_set": widened.to_row(),
        "scope_widening": _merge_widening_entries(latest.get("scope_widening"), widening),
        "created_at": utc_now_z(),
        "ledger_revision": max(2, _parse_ledger_revision(latest) + 1),
    }
    plan_id = str(latest.get("plan_id") or plan_branch)
    message = f"execute: widen touch set of {plan_id} for preserved passing execution"
    write_error = _append_ledger_row(context, plan_branch, "plans.jsonl", superseding, message)
    if write_error is not None:
        return f"could not persist widened touch set on '{plan_branch}': {write_error}"
    return None


def _widened_execution_label(context: FlowContext, source: Mapping[str, Any], execution_branch: str | None) -> str:
    return execution_branch or str(source.get("execution_branch") or context.execution_branch or "execution")


def _persist_widened_execution(
    context: FlowContext,
    widened: TouchSet,
    files: Sequence[str],
    decision: AdmissionDecision,
    exec_label: str,
) -> tuple[bool, TouchSet | None, AdmissionDecision | None]:
    widening = _widening_entries(
        files,
        f"execution {exec_label} widened the touch set on a passing run",
        _EXECUTE_WIDENING_STAGE,
    )
    persist_error = _persist_widened_plan_touch_set(context, widened, widening, execution_branch=exec_label)
    if persist_error is not None:
        context.log(f"Stage 3: {persist_error}; falling back to Stage 2 re-plan.")
        return False, widened, decision
    _record_scope_expansion(context.intent_data, widening)
    context.log(
        f"Stage 3: widened touch set by {len(files)} file(s) ({', '.join(files)}) and re-admitted; "
        f"preserving passing execution branch '{exec_label}'."
    )
    return True, widened, decision


def _readmit_and_preserve(
    context: FlowContext,
    widened: TouchSet,
    files: Sequence[str],
    exec_label: str,
) -> tuple[bool, TouchSet | None, AdmissionDecision | None]:
    decision = readmit_widened_touch_set(context, widened)
    if not decision.admitted:
        return False, widened, decision
    return _persist_widened_execution(context, widened, files, decision, exec_label)


def _preserve_widened_touch_set(
    context: FlowContext,
    declared: TouchSet,
    files: Sequence[str],
    source: Mapping[str, Any],
    execution_branch: str | None,
) -> tuple[bool, TouchSet | None, AdmissionDecision | None]:
    widened = widen_touch_set(declared, files)
    exec_label = _widened_execution_label(context, source, execution_branch)
    return _readmit_and_preserve(context, widened, files, exec_label)


def _try_root_scope_preservation(
    context: FlowContext,
    declared: TouchSet,
    files: Sequence[str],
    source: Mapping[str, Any],
    execution_branch: str | None,
) -> tuple[bool, TouchSet | None, AdmissionDecision | None]:
    root_scope = (context.intent_data or {}).get("root_scope")
    decision = decide_root_scope_admission(root_scope, files, is_passing_execution(source))
    if not decision.admitted:
        if root_scope:
            context.log(f"Stage 3: widened touch set refusal ({decision.refusal}); falling back to Stage 2 re-plan.")
        return False, None, None
    widened = widen_touch_set(declared, files)
    exec_label = _widened_execution_label(context, source, execution_branch)
    admission = readmit_widened_touch_set(context, widened)
    if not admission.admitted:
        context.log(
            f"Stage 3: widened touch set refusal (admission refused: {admission.reason}); "
            "falling back to Stage 2 re-plan."
        )
        return False, widened, admission
    return _persist_widened_execution(context, widened, files, admission, exec_label)


def try_preserve_passing_widening(
    context: FlowContext,
    declared: TouchSet | None,
    files: Sequence[str],
    source: Mapping[str, Any],
    execution_branch: str | None = None,
) -> tuple[bool, TouchSet | None, AdmissionDecision | None]:
    if declared is None or not files or not is_passing_execution(source):
        return False, None, None
    if budget_config_changes(list(files)) or _excluded_path_refusals(context.intent_data, files):
        return False, None, None
    if not (are_bounded_companions(declared, files) or explicit_expansion_requested(source, files)):
        return _try_root_scope_preservation(context, declared, files, source, execution_branch)
    return _preserve_widened_touch_set(context, declared, files, source, execution_branch)
