from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from sandbox_executor.flow.checkpoint import save_checkpoint
from sandbox_executor.flow.context import FlowContext, FlowStage, StageResult, StageStatus
from sandbox_executor.flow.git_refs import (
    _git_show_text,
    _list_child_branches,
    _matches_dispatch_suffix,
    _resolve_branch_ref,
)
from sandbox_executor.flow.host_remote import (
    new_local_child_branches,
    publish_new_child_branches,
    push_commit,
    remote_error,
)
from sandbox_executor.flow.stages.plan_amend_refusal import _predating_plan_branches
from sandbox_executor.flow.stages.plan_scope_guard import _PLAN_SCOPE_MISMATCH, _scope_drift
from sandbox_executor.ledger import read_merged_rows_at_ref
from sandbox_executor.plan_paths import is_row_of_plan, recorded_plan_file, split_plan_branch

AMBIGUOUS_PLAN_BRANCHES_HINT = (
    "resume with `--from-stage plan`: Stage 2 then adopts the newest complete plan branch, "
    "or delete the branches that should not be used"
)
_DOWNSTREAM_PLAN_STAGES = (FlowStage.EXECUTE, FlowStage.REVIEW, FlowStage.CALIBRATE)


def _clear_downstream_stage_results(context: FlowContext) -> None:
    for stage in _DOWNSTREAM_PLAN_STAGES:
        context.stage_results.pop(stage.value, None)


def _plan_timestamp(branch: str) -> int:
    _, plan_id = split_plan_branch(branch)
    parts = plan_id.split("-")
    if len(parts) >= 2 and parts[1].isdigit():
        return int(parts[1])
    return 0


@dataclass(frozen=True)
class PlanCandidate:
    branch: str
    ref: str
    published: bool
    missing: str = ""

    @property
    def complete(self) -> bool:
        return not self.missing

    def sort_key(self) -> tuple[int, str]:
        return (_plan_timestamp(self.branch), self.branch)


def _missing_reason(repo_dir: str, branch: str, ref: str) -> str:
    rows = [r for r in read_merged_rows_at_ref(repo_dir, ref, "plans.jsonl") if is_row_of_plan(r, branch)]
    if not rows:
        return "no plans.jsonl row"
    plan_file = recorded_plan_file(rows[-1].get("plan_file"), branch)
    if _git_show_text(repo_dir, ref, plan_file) is None:
        return "plan file not found"
    return ""


def plan_candidates(repo_dir: str, intent_prefix: str) -> list[PlanCandidate]:
    origin_branches = _list_child_branches(repo_dir, intent_prefix, "P")
    local_branches = set(new_local_child_branches(repo_dir, intent_prefix, "P", set()))
    candidates: list[PlanCandidate] = []
    for branch in origin_branches | local_branches:
        published = branch in origin_branches
        ref = f"refs/remotes/origin/{branch}" if published else f"refs/heads/{branch}"
        missing = _missing_reason(repo_dir, branch, ref)
        candidates.append(PlanCandidate(branch=branch, ref=ref, published=published, missing=missing))
    return sorted(candidates, key=PlanCandidate.sort_key)


def _log_adopted_choice(context: FlowContext, chosen: PlanCandidate) -> None:
    recorded = context.plan_branch
    if recorded == chosen.branch:
        checkpoint_note = f"matches checkpoint plan_branch '{recorded}'"
    elif recorded:
        checkpoint_note = f"differs from checkpoint plan_branch '{recorded}'"
    else:
        checkpoint_note = "checkpoint recorded no plan_branch"
    context.log(
        f"Stage 2: adopting existing plan branch '{chosen.branch}' (newest complete plan branch; "
        f"{checkpoint_note}). To plan afresh, delete the plan branch locally and on origin."
    )


def _choose_existing_plan(context: FlowContext, intent_prefix: str) -> PlanCandidate | None:
    if str(context.intent_data.get("replan_feedback") or "").strip():
        return None
    candidates = plan_candidates(context.target_worktree, intent_prefix)
    if candidates:
        names = ", ".join(c.branch for c in candidates)
        context.log(f"Stage 2: existing plan branch candidates under '{intent_prefix}': {names}")
    for candidate in candidates:
        if not candidate.complete:
            context.log(f"Stage 2: incomplete plan branch '{candidate.branch}' ignored ({candidate.missing}).")
    complete = [c for c in candidates if c.complete]
    predating = _predating_plan_branches(context, [(c.branch, c.ref) for c in complete])
    adoptable = [c for c in complete if c.branch not in predating]
    if not adoptable:
        context.log(f"Stage 2: no complete existing plan branch under '{intent_prefix}'; planning as usual.")
        return None
    return adoptable[-1]


def adopt_existing_plan(context: FlowContext, intent_prefix: str) -> tuple[str, str | None]:
    repo_dir = context.target_worktree
    chosen = _choose_existing_plan(context, intent_prefix)
    if chosen is None:
        return "", None
    if not chosen.published:
        push_err = remote_error(push_commit, repo_dir, f"refs/heads/{chosen.branch}", chosen.branch)
        if push_err is not None:
            return "", push_err
    _log_adopted_choice(context, chosen)
    return chosen.branch, None


def record_plan_branch(context: FlowContext, plan_branch: str) -> str | None:
    prev_branch = context.plan_branch
    has_plan_result = FlowStage.PLAN.value in context.stage_results
    prev_plan_result = context.stage_results.get(FlowStage.PLAN.value)
    has_feedback = "replan_feedback" in context.intent_data
    prev_feedback = context.intent_data.get("replan_feedback")
    try:
        context.plan_branch = plan_branch
        context.stage_results[FlowStage.PLAN.value] = StageResult(stage=FlowStage.PLAN, status=StageStatus.RUNNING)
        context.intent_data.pop("replan_feedback", None)
        try:
            save_checkpoint(context, context.checkpoint_path)
        except OSError as exc:
            target = context.checkpoint_path or context.target_worktree
            return f"could not record plan branch '{plan_branch}' in checkpoint '{target}': {exc}"
    finally:
        context.plan_branch = prev_branch
        if has_plan_result and prev_plan_result is not None:
            context.stage_results[FlowStage.PLAN.value] = prev_plan_result
        else:
            context.stage_results.pop(FlowStage.PLAN.value, None)
        if has_feedback:
            context.intent_data["replan_feedback"] = prev_feedback
        else:
            context.intent_data.pop("replan_feedback", None)
    return None


def publish_planned_branches(
    context: FlowContext,
    intent_prefix: str,
    before: set[str],
    suffix: str,
    run_remote: Callable[..., str | None] = remote_error,
) -> str | None:
    repo_dir = context.target_worktree
    created = [
        b for b in new_local_child_branches(repo_dir, intent_prefix, "P", before) if _matches_dispatch_suffix(b, suffix)
    ]
    if len(created) == 1:
        record_error = record_plan_branch(context, created[0])
        if record_error is not None:
            return record_error
    return run_remote(publish_new_child_branches, repo_dir, intent_prefix, "P", before)


def _recorded_intent_row(repo_dir: str, intent_branch: str, intent_prefix: str) -> dict[str, Any] | None:
    ref = _resolve_branch_ref(repo_dir, intent_branch, prefer_remote=True)
    if ref is None:
        return None
    branches = {intent_prefix, intent_branch}
    rows = [row for row in read_merged_rows_at_ref(repo_dir, ref, "intents.jsonl") if row.get("branch") in branches]
    return rows[-1] if rows else None


def _scope_mismatch_message(
    intent_branch: str,
    current_scope: frozenset[str],
    recorded_scope: frozenset[str],
) -> str:
    removed = sorted(recorded_scope - current_scope)
    added = sorted(current_scope - recorded_scope)
    details: list[str] = []
    if removed:
        details.append(f"removed from intent JSON: {', '.join(removed)}")
    if added:
        details.append(f"added to intent JSON: {', '.join(added)}")
    diff_summary = f" ({'; '.join(details)})" if details else ""
    return (
        f"Plan stage failed: intent JSON scope diverges from the intents.jsonl row recorded on "
        f"{intent_branch}{diff_summary}. Refusing to dispatch the planner because the planner reads the "
        "I-branch ledger scope while plan_scope_guard enforces the refreshed intent JSON scope. "
        "Resume with --checkpoint and --amend-intent so the engine records the amended scope on the intent "
        "branch and both see the same scope."
    )


def _intent_scope_mismatch(context: FlowContext, intent_prefix: str) -> tuple[str, dict[str, Any]] | None:
    if not context.intent_branch:
        return None
    recorded_row = _recorded_intent_row(context.target_worktree, context.intent_branch, intent_prefix)
    if recorded_row is None:
        return None
    drift = _scope_drift(context.intent_data.get("scope"), recorded_row.get("scope"))
    if drift is None:
        return None
    current_scope, recorded_scope = drift
    return (
        _scope_mismatch_message(context.intent_branch, current_scope, recorded_scope),
        {
            "failure_reason": _PLAN_SCOPE_MISMATCH,
            "intent_scope": sorted(current_scope),
            "recorded_intent_scope": sorted(recorded_scope),
        },
    )
