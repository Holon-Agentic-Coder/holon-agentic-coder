from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from sandbox_executor.decomposition_rule import DecompositionDecision, InvalidPlanDecisionError, should_decompose
from sandbox_executor.flow.context import FlowContext, FlowStage, StageResult
from sandbox_executor.flow.dispatch import _stage_failure
from sandbox_executor.flow.git_refs import _append_ledger_row, _git_show_text, _resolve_branch_ref
from sandbox_executor.flow.stages.recorded_touch_sets import _record_accepted_touch_set
from sandbox_executor.ledger import read_merged_rows_at_ref
from sandbox_executor.ledger.order import utc_now_z
from sandbox_executor.ledger.plan_revisions import next_plan_revision
from sandbox_executor.plan_paths import is_row_of_plan, recorded_plan_file
from sandbox_executor.touch_set import TouchSet


def _format_entropy(value: Any) -> str:
    if isinstance(value, int | float) and not isinstance(value, bool):
        return f"{float(value):g}"
    return str(value) if value is not None else "unknown"


@dataclass(frozen=True)
class PlanBudget:
    context: FlowContext
    plan_branch: str
    plan_ref: str

    @property
    def plan_id(self) -> str:
        return self.plan_branch.removesuffix("/_").rsplit("/", 1)[-1]

    @classmethod
    def locate(cls, context: FlowContext) -> PlanBudget | None:
        if not context.plan_branch:
            return None
        plan_ref = _resolve_branch_ref(context.target_worktree, context.plan_branch)
        if not plan_ref:
            return None
        return cls(context, context.plan_branch, plan_ref)

    def latest_row(self) -> dict[str, Any] | None:
        rows = [
            r
            for r in read_merged_rows_at_ref(self.context.target_worktree, self.plan_ref, "plans.jsonl")
            if is_row_of_plan(r, self.plan_branch)
        ]
        return rows[-1] if rows else None

    def decision(self) -> DecompositionDecision | None:
        plan_row = self.latest_row()
        if plan_row is None:
            return None
        try:
            recorded = DecompositionDecision.from_plan_row(plan_row)
        except InvalidPlanDecisionError as exc:
            raise InvalidPlanDecisionError(
                f"Execute stage failed: the plan row of {self.plan_id} records an invalid decomposition decision: {exc}"
            ) from exc
        if recorded is not None:
            return recorded
        plan_md_rel = recorded_plan_file(plan_row.get("plan_file"), self.plan_branch)
        plan_content = _git_show_text(self.context.target_worktree, self.plan_ref, plan_md_rel) or ""
        decision = should_decompose(plan_row, plan_content, self.context.intent_data)
        _backfill_plan_row(self.context, plan_row, decision)
        return decision


def _plan_budget_decision(context: FlowContext) -> DecompositionDecision | None:
    budget = PlanBudget.locate(context)
    return budget.decision() if budget is not None else None


# why: the back-fill stays a module-level function because tests patch it here.
def _backfill_plan_row(context: FlowContext, plan_row: dict[str, Any], decision: DecompositionDecision) -> str | None:
    try:
        prior_revision = int(plan_row.get("ledger_revision") or 1)
    except (TypeError, ValueError):
        prior_revision = 1
    plan_branch = str(context.plan_branch)
    row = {
        **plan_row,
        **decision.to_plan_fields(),
        "ledger_revision": max(prior_revision + 1, _next_revision_on_branches(context, plan_branch)),
        "created_at": utc_now_z(),
        "decision_recorded_by": "flow",
    }
    commit_msg = f"plan: record the decomposition decision of {row.get('plan_id')}"
    error = _append_ledger_row(context, plan_branch, "plans.jsonl", row, commit_msg)
    # why: a failed write is only logged; the decision is still the one rule applied to the same inputs.
    if error is not None:
        context.log(f"Warning: could not record the decomposition decision on '{plan_branch}': {error}")
        return error
    context.log(f"Recorded the decomposition decision '{decision.decision}' on '{plan_branch}'.")
    return None


def _next_revision_on_branches(context: FlowContext, plan_branch: str) -> int:
    if not context.target_worktree:
        return 0
    return next_plan_revision(context.target_worktree, plan_branch, context.execution_branch)


def _over_budget_failure(
    context: FlowContext, start_time: str, entropy: Any, entropy_budget: Any, *, dispatched: bool, **payload: Any
) -> StageResult:
    payload.update(
        {"over_budget": True, "entropy": entropy, "entropy_budget": entropy_budget, "dispatched": dispatched}
    )
    return _stage_failure(
        context,
        FlowStage.EXECUTE,
        start_time,
        f"Execute stage failed: plan entropy {_format_entropy(entropy)} exceeds the entropy budget "
        f"{_format_entropy(entropy_budget)} and the plan lists no sub-intent list.",
        **payload,
    )


def _record_accepted_plan(context: FlowContext, plan_branch: str, plan_row: dict[str, Any]) -> None:
    accepted = TouchSet.from_row(plan_row.get("touch_set"))
    error = _record_accepted_touch_set(context, plan_branch, accepted)
    if error is not None:
        context.log(f"Warning: {error}; the scope gate reads only the plan branch row of this plan.")
