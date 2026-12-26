from __future__ import annotations

import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any

from sandbox_executor.flow.context import FlowContext, FlowStage, StageResult
from sandbox_executor.flow.dispatch import _stage_failure
from sandbox_executor.flow.git_refs import (
    LOCAL_HEAD_REF_PREFIX,
    ORIGIN_REF_PREFIX,
    _branch_prefix_refspec,
    _fetch_refspecs_error,
    _origin_has_branch,
)
from sandbox_executor.flow.stages.plan_child import (
    _ChildPlanHost,
    _ChildPlanSteps,
    _expected_plan_branch,
    _highest_plan_revision,
    _publish_child_plan,
)
from sandbox_executor.flow.stages.plan_resume import _choose_existing_plan, _missing_reason
from sandbox_executor.flow.stages.plan_support import dry_run_plan_result
from sandbox_executor.flow.stages.stage_support import stage_success
from sandbox_executor.ledger import read_merged_rows_at_ref
from sandbox_executor.naming import parse_stage_id
from sandbox_executor.plan_paths import is_child_plan_branch, is_row_of_execution, plan_file_for_branch
from sandbox_executor.ref_names import execution_id_of, from_branch_ref, to_branch_ref

AMENDMENT_IN_PLACE_KEY = "amendment_in_place"
REVISE_PLAN_TOKEN = "--revise-plan="
ADOPT_REVISION = "adopt"
PUBLISH_REVISION = "publish"
REVISE_IN_PLACE = "revise"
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


def execution_summary_rows(
    repo_dir: str, execution_branch: str, ref_prefix: str = ORIGIN_REF_PREFIX
) -> list[dict[str, Any]]:
    execution_id = execution_id_of(execution_branch)
    rows = read_merged_rows_at_ref(repo_dir, f"{ref_prefix}{execution_branch}", "executions.jsonl")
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
    return InPlaceAmendment(tuple(changed_fields), plan_branch, plan_revision, execution_branch, summaries)


@dataclass(frozen=True)
class InPlaceReplan:
    plan_branch: str
    baseline_revision: int
    origin_revision: int
    local_revision: int
    action: str

    def describe(self) -> str:
        if self.action == ADOPT_REVISION:
            return (
                f"revision {self.origin_revision} of the plan on '{self.plan_branch}' was written after the "
                f"amendment (recorded at revision {self.baseline_revision}) and is adopted"
            )
        if self.action == PUBLISH_REVISION:
            return (
                f"the unpublished revision {self.local_revision} of the plan on '{self.plan_branch}' was written "
                f"after the amendment (recorded at revision {self.baseline_revision}) and is published and adopted"
            )
        return (
            f"the plan on '{self.plan_branch}' (revision {self.origin_revision}) predates the amendment and is "
            f"revised in place as revision {self.origin_revision + 1}"
        )


def _replan_action(repo_dir: str, branch: str, baseline: int, origin: int, local: int) -> str:
    if origin > baseline and not _missing_reason(repo_dir, branch, f"{ORIGIN_REF_PREFIX}{branch}"):
        return ADOPT_REVISION
    if local > max(origin, baseline) and not _missing_reason(repo_dir, branch, f"{LOCAL_HEAD_REF_PREFIX}{branch}"):
        return PUBLISH_REVISION
    return REVISE_IN_PLACE


def _applying_in_place_amendment(context: FlowContext) -> InPlaceAmendment | None:
    recorded = recorded_in_place_amendment(context.intent_data)
    # why: a later re-plan moved the flow to another plan branch, which the recorded amendment no longer describes
    if recorded is None or context.plan_branch != recorded.plan_branch or not is_amendable_in_place(context):
        return None
    return recorded


def _plan_branch_for_replan(context: FlowContext) -> str | None:
    recorded = _applying_in_place_amendment(context)
    if recorded is None:
        return None
    repo_dir, branch, execution_branch = context.target_worktree, recorded.plan_branch, recorded.execution_branch
    revision = max(
        _highest_plan_revision(repo_dir, branch, f"{prefix}{branch}")
        for prefix in (ORIGIN_REF_PREFIX, LOCAL_HEAD_REF_PREFIX)
    )
    summaries = len(execution_summary_rows(repo_dir, execution_branch)) if execution_branch else 0
    # why: the plan and the run Stage 3 refused were written after the amendment, and no resume may adopt them
    rebaselined = replace(recorded, plan_revision=revision, execution_summaries=summaries)
    context.intent_data[AMENDMENT_IN_PLACE_KEY] = rebaselined.as_metadata()
    return branch


def in_place_replan(context: FlowContext, intent_prefix: str) -> InPlaceReplan | None:
    recorded = _applying_in_place_amendment(context)
    if recorded is None:
        return None
    branch, repo_dir = recorded.plan_branch, context.target_worktree
    if from_branch_ref(context.intent_branch or "") != intent_prefix or not _origin_has_branch(repo_dir, branch):
        return None
    origin, local = (
        _highest_plan_revision(repo_dir, branch, f"{prefix}{branch}")
        for prefix in (ORIGIN_REF_PREFIX, LOCAL_HEAD_REF_PREFIX)
    )
    action = _replan_action(repo_dir, branch, recorded.plan_revision, origin, local)
    if str(context.intent_data.get("replan_feedback") or "").strip():
        # why: the revision written after the amendment is the plan Stage 3 just refused, so adopting it would loop
        action = REVISE_IN_PLACE
    return InPlaceReplan(branch, recorded.plan_revision, origin, local, action)


def revise_plan_args(context: FlowContext, intent_prefix: str) -> list[str]:
    replan = in_place_replan(context, intent_prefix)
    # why: a planner dispatched for an amendment applied in place must never mint a plan branch of its own
    return [] if replan is None else [f"{REVISE_PLAN_TOKEN}{replan.plan_branch}"]


class _AmendedPlanSteps(_ChildPlanSteps):
    @property
    def child_branch(self: _ChildPlanHost) -> str:
        recorded = recorded_in_place_amendment(self.context.intent_data)
        return recorded.plan_branch if recorded is not None else to_branch_ref(self.intent_prefix)

    @property
    def continued_execution(self: _ChildPlanHost) -> str:
        recorded = recorded_in_place_amendment(self.context.intent_data)
        return recorded.execution_branch if recorded is not None else ""

    def try_fast_path(self) -> bool:
        # why: the fast path publishes a new plan branch, and an amendment applied in place never creates one
        return False

    def adopt_existing(self: _ChildPlanHost) -> StageResult | None:
        context, branch = self.context, self.child_branch
        replan = in_place_replan(context, self.intent_prefix)
        if replan is None:
            return _lost_plan_branch_failure(context, self.start_time, branch)
        continued = self.continued_execution
        if replan.action == PUBLISH_REVISION and (error := _publish_child_plan(context, branch, continued)) is not None:
            return _stage_failure(context, FlowStage.PLAN, self.start_time, f"Plan stage failed: {error}")
        context.log(f"Stage 2 (amendment in place): {replan.describe()}; no plan branch is created.")
        if replan.action != REVISE_IN_PLACE:
            self.plan_branch = branch
        return None


def _lost_plan_branch_failure(context: FlowContext, start_time: str, branch: str) -> StageResult:
    error = f"Plan stage failed: origin no longer holds the plan branch '{branch}' of the in-place amendment."
    return _stage_failure(context, FlowStage.PLAN, start_time, error)


def _dry_run_adoption(
    context: FlowContext, start_time: str, plan_branch: str, adoption: str, consulted_ids: list[str]
) -> StageResult:
    context.plan_branch = plan_branch
    payload = {
        "plan_id": from_branch_ref(plan_branch).rsplit("/", 1)[-1],
        "plan_branch": plan_branch,
        "plan_file": plan_file_for_branch(plan_branch),
        "metrics": {},
        "consulted_knowledge_ids": consulted_ids,
        "dry_run": True,
        "plan_adoption": adoption,
    }
    return stage_success(context, FlowStage.PLAN, "plan", start_time, payload)


def _dry_run_existing_plan(
    context: FlowContext, start_time: str, intent_prefix: str, consulted_ids: list[str]
) -> StageResult:
    chosen = None if is_child_plan_branch(intent_prefix) else _choose_existing_plan(context, intent_prefix)
    if chosen is None:
        plan_branch = _expected_plan_branch(context, intent_prefix, int(time.time()))
        return dry_run_plan_result(context, start_time, plan_branch, consulted_ids)
    adoption = ADOPT_REVISION if chosen.published else PUBLISH_REVISION
    context.log(
        f"Stage 2 (dry run): planner dispatch skipped; existing plan branch '{chosen.branch}' would be adopted."
    )
    return _dry_run_adoption(context, start_time, chosen.branch, adoption, consulted_ids)


def dry_run_plan_stage(
    context: FlowContext, start_time: str, intent_prefix: str, consulted_ids: list[str]
) -> StageResult:
    if recorded_in_place_amendment(context.intent_data) is not None:
        fetch_error = _fetch_refspecs_error(context.target_worktree, [_branch_prefix_refspec(intent_prefix)])
        if fetch_error is not None:
            context.log(
                f"Stage 2 (dry run): could not fetch '{intent_prefix}' ({fetch_error}); using the refs present."
            )
    replan = in_place_replan(context, intent_prefix)
    if replan is None and _applying_in_place_amendment(context) is not None:
        return _lost_plan_branch_failure(context, start_time, str(context.plan_branch))
    if replan is None:
        return _dry_run_existing_plan(context, start_time, intent_prefix, consulted_ids)
    context.log(
        f"Stage 2 (dry run, amendment in place): planner dispatch skipped; {replan.describe()}; "
        "no plan branch would be created."
    )
    return _dry_run_adoption(context, start_time, replan.plan_branch, replan.action, consulted_ids)
