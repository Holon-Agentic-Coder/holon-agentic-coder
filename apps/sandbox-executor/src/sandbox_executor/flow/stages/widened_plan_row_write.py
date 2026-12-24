from __future__ import annotations

import os
from collections.abc import Mapping, Sequence
from typing import Any

from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.git_refs import (
    _append_ledger_row,
    _execution_parent_plan_branch,
    _has_origin_remote,
    _parse_ledger_revision,
    _resolve_branch_ref,
)
from sandbox_executor.intent_refresh import listed_expansion_path
from sandbox_executor.ledger import read_merged_rows_at_ref
from sandbox_executor.ledger.order import utc_now_z
from sandbox_executor.ledger.plan_revisions import next_plan_revision
from sandbox_executor.plan_paths import is_row_of_plan
from sandbox_executor.touch_set import TouchSet


def _merge_widening_entries(existing: Any, entries: Sequence[Mapping[str, str]]) -> list[Any]:
    merged: list[Any] = list(existing) if isinstance(existing, list) else ([] if existing is None else [existing])
    listed = {listed_expansion_path(item) for item in merged}
    for entry in entries:
        path = listed_expansion_path(entry)
        if path not in listed:
            listed.add(path)
            merged.append(dict(entry))
    return merged


def _latest_plan_row(repo_dir: str, plan_branch: str) -> dict[str, Any] | None:
    ref = _resolve_branch_ref(repo_dir, plan_branch)
    if not ref:
        return None
    rows = read_merged_rows_at_ref(repo_dir, ref, "plans.jsonl")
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
    revision_on_branches = next_plan_revision(repo_dir, plan_branch, exec_branch)
    superseding = {
        **latest,
        "touch_set": widened.to_row(),
        "scope_widening": _merge_widening_entries(latest.get("scope_widening"), widening),
        "created_at": utc_now_z(),
        "ledger_revision": max(2, _parse_ledger_revision(latest) + 1, revision_on_branches),
    }
    plan_id = str(latest.get("plan_id") or plan_branch)
    message = f"execute: widen touch set of {plan_id} for preserved passing execution"
    write_error = _append_ledger_row(context, plan_branch, "plans.jsonl", superseding, message)
    if write_error is not None:
        return f"could not persist widened touch set on '{plan_branch}': {write_error}"
    return None
