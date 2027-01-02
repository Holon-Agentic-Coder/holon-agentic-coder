from __future__ import annotations

import os
from collections.abc import Mapping
from typing import Any

from sandbox_executor.flow.context import FlowContext, FlowStage, StageResult
from sandbox_executor.flow.dispatch import _stage_failure
from sandbox_executor.flow.git_refs import _append_ledger_row, _has_origin_remote
from sandbox_executor.flow.stages.excluded_retry_support import _context_excluded_refusals
from sandbox_executor.flow.stages.recorded_touch_sets import _plan_key, _record_host_widening
from sandbox_executor.flow.stages.touch_set_widening import (
    _EXECUTE_WIDENING_STAGE,
    _widening_entries,
    widen_touch_set,
)
from sandbox_executor.flow.stages.widened_plan_row_write import _latest_plan_row, _superseding_plan_row
from sandbox_executor.flow.trusted_widenings import _read_plan_record
from sandbox_executor.intent_refresh import ENGINE_RECORDED_STAGE_KEY, SCOPE_EXPANSION_FIELD, listed_expansion_path
from sandbox_executor.touch_set import TouchSet, entry_matches


def _execute_scope_expansion_paths(intent_data: Mapping[str, Any] | None) -> list[str]:
    stored = (intent_data or {}).get(SCOPE_EXPANSION_FIELD)
    if not isinstance(stored, list):
        return []
    paths: list[str] = []
    seen: set[str] = set()
    for item in stored:
        if not isinstance(item, Mapping) or item.get(ENGINE_RECORDED_STAGE_KEY) != _EXECUTE_WIDENING_STAGE:
            continue
        path = listed_expansion_path(item)
        if path and path not in seen:
            seen.add(path)
            paths.append(path)
    return paths


def _missing_touch_set_paths(current: TouchSet, candidates: list[str]) -> list[str]:
    return [path for path in candidates if not any(entry_matches(entry, path) for entry in current.entries)]


def _write_failure(context: FlowContext, start_time: str, missing: list[str], reason: str) -> StageResult:
    files_text = ", ".join(missing)
    error = (
        f"Execute stage failed: could not add replanned touch-set file(s) ({files_text}) "
        f"to plan '{context.plan_branch}': {reason}"
    )
    return _stage_failure(
        context,
        FlowStage.EXECUTE,
        start_time,
        error,
        dispatched=False,
        replanned_touch_set_error=missing,
    )


def _write_replanned_touch_set_row(
    context: FlowContext,
    start_time: str,
    latest: dict[str, Any],
    current: TouchSet,
    missing: list[str],
) -> StageResult | None:
    repo_dir = context.target_worktree
    plan_branch = str(context.plan_branch)
    widened = widen_touch_set(current, missing)
    plan_id = str(latest.get("plan_id") or plan_branch)
    widening = _widening_entries(
        missing,
        f"engine added replan violation file(s) to {plan_id}",
        _EXECUTE_WIDENING_STAGE,
    )
    superseding = _superseding_plan_row(repo_dir, (plan_branch, ""), latest, widened, widening)
    message = f"execute: add replanned touch-set file(s) to {plan_id}"
    write_error = _append_ledger_row(context, plan_branch, "plans.jsonl", superseding, message)
    if write_error is not None:
        return _write_failure(context, start_time, missing, write_error)
    if _read_plan_record(repo_dir, _plan_key(plan_branch)) is not None:
        host_error = _record_host_widening(
            context,
            plan_branch,
            missing,
            f"replanned touch-set addition for {plan_id}",
        )
        if host_error is not None:
            return _write_failure(context, start_time, missing, host_error)
    context.log(
        f"Stage 3: added {len(missing)} replanned touch-set file(s) ({', '.join(missing)}) "
        f"to plan '{plan_branch}' before admission."
    )
    return None


def _ensure_replanned_touch_set(context: FlowContext, start_time: str) -> StageResult | None:
    if context.dry_run or not context.plan_branch:
        return None
    candidates = _execute_scope_expansion_paths(context.intent_data)
    excluded = _context_excluded_refusals(context, candidates) if candidates else {}
    allowed = [path for path in candidates if path not in excluded]
    repo_dir = context.target_worktree
    if (
        not allowed
        or not repo_dir
        or not os.path.exists(os.path.join(repo_dir, ".git"))
        or not _has_origin_remote(repo_dir)
    ):
        return None
    plan_branch = str(context.plan_branch)
    latest = _latest_plan_row(repo_dir, plan_branch)
    if latest is None:
        return _write_failure(context, start_time, allowed, "no plan row found on plan branch")
    current = TouchSet.from_row(latest.get("touch_set")) or TouchSet()
    missing = _missing_touch_set_paths(current, allowed)
    if not missing:
        return None
    return _write_replanned_touch_set_row(context, start_time, latest, current, missing)
