from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.git_refs import LOCAL_HEAD_REF_PREFIX, ORIGIN_REF_PREFIX, _origin_has_branch
from sandbox_executor.flow.stages.plan_child import _highest_plan_revision
from sandbox_executor.ledger import read_merged_rows_at_ref
from sandbox_executor.naming import parse_stage_id
from sandbox_executor.plan_paths import is_child_plan_branch, is_row_of_execution
from sandbox_executor.ref_names import execution_id_of, from_branch_ref, to_branch_ref

AMENDMENT_IN_PLACE_KEY = "amendment_in_place"
_PROBE_FAILURES = (OSError, TimeoutError)


@dataclass(frozen=True)
class InPlaceAmendment:
    amended_fields: tuple[str, ...]
    plan_branch: str
    plan_revision: int
    execution_branch: str = ""
    execution_summaries: int = 0

    def as_metadata(self) -> dict[str, Any]:
        return {
            "amended_fields": list(self.amended_fields),
            "plan_branch": self.plan_branch,
            "plan_revision": self.plan_revision,
            "execution_branch": self.execution_branch,
            "execution_summaries": self.execution_summaries,
        }


def recorded_in_place_amendment(intent_data: Mapping[str, Any]) -> InPlaceAmendment | None:
    raw = intent_data.get(AMENDMENT_IN_PLACE_KEY)
    if not isinstance(raw, Mapping):
        return None
    fields, plan_branch, execution_branch = (
        raw.get("amended_fields"),
        raw.get("plan_branch"),
        raw.get("execution_branch"),
    )
    counts = (raw.get("plan_revision"), raw.get("execution_summaries"))
    if not (isinstance(fields, list) and isinstance(plan_branch, str) and isinstance(execution_branch, str)):
        return None
    if not plan_branch or any(isinstance(count, bool) or not isinstance(count, int) or count < 0 for count in counts):
        return None
    return InPlaceAmendment(tuple(map(str, fields)), plan_branch, counts[0], execution_branch, counts[1])


def is_direct_stage_branch(parent_prefix: str, branch: str, kind: str) -> bool:
    parent, _separator, leaf = from_branch_ref(branch).rpartition("/")
    if not parent or parent != parent_prefix or branch != to_branch_ref(branch):
        return False
    parsed = parse_stage_id(leaf)
    return parsed is not None and parsed.kind == kind


def is_amendable_in_place(context: FlowContext) -> bool:
    intent_prefix = from_branch_ref(context.intent_branch or "")
    if not intent_prefix or is_child_plan_branch(intent_prefix) or context.intent_data.get("parent_intent_id"):
        return False
    return is_direct_stage_branch(intent_prefix, context.plan_branch or "", "P")


def execution_summary_rows(repo_dir: str, execution_branch: str) -> list[dict[str, Any]]:
    execution_id = execution_id_of(execution_branch)
    rows = read_merged_rows_at_ref(repo_dir, f"{ORIGIN_REF_PREFIX}{execution_branch}", "executions.jsonl")
    return [
        row
        for row in rows
        if row.get("entry_type") == "summary" and is_row_of_execution(row, execution_id, execution_branch)
    ]


def snapshot_in_place_amendment(context: FlowContext, changed_fields: Sequence[str]) -> InPlaceAmendment | None:
    if not is_amendable_in_place(context):
        return None
    repo_dir, plan_branch = context.target_worktree, str(context.plan_branch)
    execution_branch = context.execution_branch or ""
    try:
        if not _origin_has_branch(repo_dir, plan_branch):
            return None
        # why: an unpublished local revision also predates the amendment, so the higher of the two is the baseline
        plan_revision = max(
            _highest_plan_revision(repo_dir, plan_branch, f"{prefix}{plan_branch}")
            for prefix in (ORIGIN_REF_PREFIX, LOCAL_HEAD_REF_PREFIX)
        )
        is_continuable = is_direct_stage_branch(from_branch_ref(plan_branch), execution_branch, "E")
        if not (is_continuable and _origin_has_branch(repo_dir, execution_branch)):
            return InPlaceAmendment(tuple(changed_fields), plan_branch, plan_revision)
        summaries = len(execution_summary_rows(repo_dir, execution_branch))
    except _PROBE_FAILURES:
        return None
    return InPlaceAmendment(tuple(changed_fields), plan_branch, plan_revision, execution_branch, summaries)
