from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from sandbox_executor.calibration_predicted import select_plans_row
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.git_refs import _execution_parent_plan_branch, _parse_ledger_revision, _resolve_branch_ref
from sandbox_executor.intent_refresh import listed_expansion_path
from sandbox_executor.ledger import read_merged_rows_at_ref
from sandbox_executor.ledger.order import utc_now_z
from sandbox_executor.ledger.plan_revisions import next_plan_revision
from sandbox_executor.out_of_touch_set_evidence import CORRECTION_RECORDED_BY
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
    return select_plans_row(read_merged_rows_at_ref(repo_dir, ref, "plans.jsonl"), plan_branch)


def _without_review_marker(row: Mapping[str, Any]) -> dict[str, Any]:
    return {
        field: value
        for field, value in row.items()
        if not (field == "correction_recorded_by" and value == CORRECTION_RECORDED_BY)
    }


def _widened_plan_branches(context: FlowContext, execution_branch: str | None) -> tuple[str, str]:
    exec_branch = execution_branch or str(context.execution_branch or "")
    plan_branch = (
        str(context.plan_branch or "") or (_execution_parent_plan_branch(exec_branch) if exec_branch else None) or ""
    )
    return plan_branch, exec_branch


def _superseding_plan_row(
    repo_dir: str,
    branches: tuple[str, str],
    latest: dict[str, Any],
    widened: TouchSet,
    widening: Sequence[Mapping[str, str]],
) -> dict[str, Any]:
    plan_branch, exec_branch = branches
    revision_on_branches = next_plan_revision(repo_dir, plan_branch, exec_branch)
    return {
        **_without_review_marker(latest),
        "touch_set": widened.to_row(),
        "scope_widening": _merge_widening_entries(latest.get("scope_widening"), widening),
        "created_at": utc_now_z(),
        "ledger_revision": max(2, _parse_ledger_revision(latest) + 1, revision_on_branches),
    }
