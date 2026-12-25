from __future__ import annotations

import dataclasses
import os
import re
from typing import Any

from sandbox_executor.budgets import MAX_REPLAN_ATTEMPTS
from sandbox_executor.flow.context import FlowContext, FlowStage, StageResult
from sandbox_executor.flow.dispatch import TEST_MEASUREMENT_KEYS, _stage_failure
from sandbox_executor.flow.git_refs import (
    _append_superseding_execution_row,
    _execution_parent_plan_branch,
    _parse_ledger_revision,
    _resolve_branch_ref,
)
from sandbox_executor.flow.in_flight import read_plan_touch_set
from sandbox_executor.flow.stages.excluded_retry_support import _context_excluded_refusals
from sandbox_executor.flow.stages.recorded_touch_sets import _effective_touch_set, _recorded_touch_set
from sandbox_executor.flow.stages.recorded_touch_sets import _is_replan_row_for_plan as _is_replan_row_for_plan
from sandbox_executor.flow.stages.touch_set_widening import (
    _EXECUTE_WIDENING_STAGE,
    _record_scope_expansion,
    _widening_entries,
    try_preserve_passing_widening,
)
from sandbox_executor.git import run_git
from sandbox_executor.ledger import read_merged_rows_at_ref
from sandbox_executor.ledger.order import utc_now_z
from sandbox_executor.module_budget_guard import (
    MODULE_BUDGET_CHANGE_REFUSED,
    budget_config_changes,
    module_budget_change_authorised,
    refusal_message,
)
from sandbox_executor.touch_set import TouchSet, out_of_set_files

TOUCH_SET_VIOLATION = "touch_set_violation"
_TOUCH_SET_WIDENING_EXCLUDED = "touch_set_widening_excluded"
SCOPE_EXPANSION_HEADING = "## Scope Expansion"
_OBJECT_ID = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})\Z")


def superseding_failure_row(
    summary_row: dict[str, Any], status: str, failure_reason: str, summary: str
) -> dict[str, Any]:
    superseding = {key: value for key, value in summary_row.items() if key not in TEST_MEASUREMENT_KEYS}
    try:
        prior_revision = int(summary_row.get("ledger_revision") or 1)
    except (TypeError, ValueError):
        prior_revision = 1
    superseding.update(
        {
            "status": status,
            "failure_reason": failure_reason,
            "summary": summary,
            "created_at": utc_now_z(),
            "ledger_revision": max(2, prior_revision + 1),
        }
    )
    return superseding


def _effective_plan_branch(context: FlowContext) -> str | None:
    if context.plan_branch:
        return str(context.plan_branch)
    if context.execution_branch:
        return _execution_parent_plan_branch(str(context.execution_branch))
    return None


def _resolve_plan_touch_set(
    context: FlowContext, repo_dir: str, plan_branch: str, head_ref: str | None
) -> TouchSet | None:
    # why: head_ref stays for callers, but an execution head is never the authority for a widening.
    recorded = _recorded_touch_set(context, repo_dir, plan_branch)
    if recorded.accepted is None:
        accepted = read_plan_touch_set(repo_dir, plan_branch) or _intent_declared_touch_set(context.intent_data)
        recorded = dataclasses.replace(recorded, accepted=accepted)
    return _effective_touch_set(recorded)


def _intent_declared_touch_set(intent_data: dict[str, Any] | None) -> TouchSet | None:
    for key in ("root_scope", "scope"):
        value = (intent_data or {}).get(key)
        if isinstance(value, list) and value:
            resolved = TouchSet.from_row(value)
            if resolved is not None:
                return resolved
    return None


def _resolve_effective_touch_set(context: FlowContext, *, head_ref: str | None = None) -> TouchSet | None:
    repo_dir = context.target_worktree
    plan_branch = _effective_plan_branch(context)
    if plan_branch and repo_dir and os.path.exists(os.path.join(repo_dir, ".git")):
        resolved = _resolve_plan_touch_set(context, repo_dir, plan_branch, head_ref)
        if resolved is not None:
            return resolved
    return _intent_declared_touch_set(context.intent_data)


def _ranked_touch_set_at_ref(repo_dir: str, ref: str, plan_branch: str) -> tuple[tuple[int, int], TouchSet] | None:
    best: tuple[tuple[int, int], TouchSet] | None = None
    for index, row in enumerate(read_merged_rows_at_ref(repo_dir, ref, "plans.jsonl")):
        parsed = TouchSet.from_row(row.get("touch_set")) if _is_replan_row_for_plan(row, plan_branch) else None
        rank = (_parse_ledger_revision(row), index)
        if parsed is not None and (best is None or rank > best[0]):
            best = (rank, parsed)
    return best


def _advisory_plan_touch_set(
    context: FlowContext, repo_dir: str, plan_branch: str, head_ref: str | None
) -> TouchSet | None:
    preferred_ref = head_ref or (
        _resolve_branch_ref(repo_dir, str(context.execution_branch)) if context.execution_branch else None
    )
    best: tuple[tuple[int, int], TouchSet] | None = None
    for ref in dict.fromkeys(r for r in (preferred_ref, _resolve_branch_ref(repo_dir, plan_branch)) if r):
        found = _ranked_touch_set_at_ref(repo_dir, ref, plan_branch)
        if found is not None and (best is None or found[0] > best[0]):
            best = found
    return best[1] if best is not None else read_plan_touch_set(repo_dir, plan_branch)


# why: the resolver prompt and the out-of-touch-set decision keep reading the rows; they never decide what may change.
def _advisory_touch_set(context: FlowContext, *, head_ref: str | None = None) -> TouchSet | None:
    repo_dir = context.target_worktree
    plan_branch = _effective_plan_branch(context)
    if plan_branch and repo_dir and os.path.exists(os.path.join(repo_dir, ".git")):
        resolved = _advisory_plan_touch_set(context, repo_dir, plan_branch, head_ref)
        if resolved is not None:
            return resolved
    return _intent_declared_touch_set(context.intent_data)


def touch_set_violation(context: FlowContext, changed: list[str], *, head_ref: str | None = None) -> list[str]:
    declared = _resolve_effective_touch_set(context, head_ref=head_ref)
    return out_of_set_files(declared, changed) if declared is not None else []


def _commit_changed_paths(repo_dir: str, sha: str, *, is_merge: bool = False) -> list[str] | None:
    flag = "--cc" if is_merge else "--root"
    res = run_git(["diff-tree", "--no-commit-id", "--name-only", "-r", flag, sha, "--"], cwd=repo_dir, check=False)
    if res.returncode != 0 or not isinstance(res.stdout, str):
        return None
    return list(dict.fromkeys(line for line in res.stdout.splitlines() if line))


def _range_commit_paths(repo_dir: str, base_sha: str, head_sha: str) -> list[tuple[str, list[str]]] | None:
    listed = run_git(
        ["rev-list", "--reverse", "--first-parent", "--parents", f"{base_sha}..{head_sha}"],
        cwd=repo_dir,
        check=False,
    )
    if listed.returncode != 0 or not isinstance(listed.stdout, str):
        return None
    result: list[tuple[str, list[str]]] = []
    for line in listed.stdout.splitlines():
        parts = line.split()
        if not parts:
            continue
        sha, parents = parts[0], parts[1:]
        paths = _commit_changed_paths(repo_dir, sha, is_merge=len(parents) > 1)
        if paths is None:
            return None
        result.append((sha, paths))
    return result


def _resolver_commit_touch_set_refusal(context: FlowContext, base_sha: str, head_sha: str) -> str | None:
    if not (_OBJECT_ID.match(head_sha) and _OBJECT_ID.match(base_sha)):
        return None
    repo_dir = context.target_worktree
    # why: non-git worktree directories are handled by the push itself rather than failing here.
    if not repo_dir or not os.path.exists(os.path.join(repo_dir, ".git")):
        return None
    commit_paths = _range_commit_paths(repo_dir, base_sha, head_sha)
    if commit_paths is None:
        return f"{TOUCH_SET_VIOLATION}: could not inspect resolver commits since {base_sha[:12]}"
    declared = _resolve_effective_touch_set(context, head_ref=head_sha)
    if declared is None:
        return None
    offending_commits: list[str] = []
    violating_files: list[str] = []
    for sha, paths in commit_paths:
        files = out_of_set_files(declared, paths)
        if files:
            offending_commits.append(sha[:12])
            violating_files.extend(files)
    unique_files = list(dict.fromkeys(violating_files))
    if not unique_files:
        return None
    commits_text = ", ".join(dict.fromkeys(offending_commits))
    return (
        f"{TOUCH_SET_VIOLATION}: resolver commit(s) {commits_text} changed {len(unique_files)} file(s) "
        f"outside the plan's touch set: {', '.join(unique_files)}"
    )


def _record_refusal(
    context: FlowContext, summary_row: dict[str, Any], base_payload: dict[str, Any], reason: str, summary: str
) -> dict[str, Any]:
    exec_branch = str(base_payload["execution_branch"])
    row = superseding_failure_row(summary_row, "failed", reason, summary)
    write_error = _append_superseding_execution_row(context, exec_branch, row)
    if write_error:
        what = reason.replace("_", " ").replace("touch set", "touch-set")
        context.log(f"Warning: could not record the {what} row on '{exec_branch}': {write_error}")
    return {
        **base_payload,
        "status": "failed",
        "container_status": base_payload.get("status"),
        "failure_reason": reason,
        "superseding_row_recorded": write_error is None,
    }


def _budget_refusal_result(
    context: FlowContext, start_time: str, summary_row: dict[str, Any], changed: list[str], base_payload: dict[str, Any]
) -> StageResult | None:
    paths = [] if module_budget_change_authorised(context.intent_data) else budget_config_changes(changed)
    if not paths:
        return None
    summary = refusal_message(paths)
    payload = _record_refusal(context, summary_row, base_payload, MODULE_BUDGET_CHANGE_REFUSED, summary)
    payload[MODULE_BUDGET_CHANGE_REFUSED] = paths
    return _stage_failure(context, FlowStage.EXECUTE, start_time, f"Execute stage failed: {summary}", **payload)


def _excluded_widening_result(
    context: FlowContext, start_time: str, summary_row: dict[str, Any], files: list[str], base_payload: dict[str, Any]
) -> StageResult | None:
    refusals = _context_excluded_refusals(context, files)
    if not refusals:
        return None
    summary = "; ".join(refusals.values())
    payload = _record_refusal(context, summary_row, base_payload, _TOUCH_SET_WIDENING_EXCLUDED, summary)
    payload[_TOUCH_SET_WIDENING_EXCLUDED] = list(refusals)
    error = f"Execute stage failed: {summary}; the plan returns to Stage 2 to do the work without the excluded file(s)."
    return _stage_failure(context, FlowStage.EXECUTE, start_time, error, **payload)


def touch_set_violation_result(
    context: FlowContext, start_time: str, summary_row: dict[str, Any], changed: list[str], base_payload: dict[str, Any]
) -> StageResult | None:
    # why: a budget configuration change is refused without a re-plan; the refusal tells the agent to split the module.
    refused = _budget_refusal_result(context, start_time, summary_row, changed, base_payload)
    if refused is not None:
        return refused
    # why: a touch-set directory or glob never admits an excluded file, so every changed file is checked.
    excluded_result = _excluded_widening_result(context, start_time, summary_row, changed, base_payload)
    if excluded_result is not None:
        return excluded_result
    declared = _resolve_effective_touch_set(context)
    files = out_of_set_files(declared, changed) if declared is not None else []
    if not files:
        return None
    execution = base_payload["execution_branch"]
    preserved, _widened, decision = try_preserve_passing_widening(
        context, declared, files, summary_row, execution_branch=str(execution or "")
    )
    if preserved:
        widening = _widening_entries(
            files, f"execution {execution} widened the touch set on a passing run", _EXECUTE_WIDENING_STAGE
        )
        base_payload.update(
            {
                "touch_set_widened": True,
                "widened_touch_set_paths": list(files),
                "scope_widening": widening,
                "execution_branch_preserved": True,
            }
        )
        return None
    if decision is not None and not decision.admitted:
        context.log("Stage 3: widened touch set admission refused; falling back to Stage 2 re-plan.")
    widening = _widening_entries(
        files, f"execution {execution} changed the file outside the plan touch set", _EXECUTE_WIDENING_STAGE
    )
    summary = f"the execution changed {len(files)} file(s) outside the plan's touch set: {', '.join(files)}"
    widened_row = {**summary_row, "scope_widening": widening}
    payload = _record_refusal(context, widened_row, base_payload, TOUCH_SET_VIOLATION, summary)
    payload.update({TOUCH_SET_VIOLATION: files, "scope_widening": widening, "replan_requested": True})
    _record_scope_expansion(context.intent_data, widening)
    error = f"Execute stage failed: {summary}; the plan returns to Stage 2 to widen its touch set."
    return _stage_failure(context, FlowStage.EXECUTE, start_time, error, **payload)


def touch_set_replan_feedback(plan_branch: str, files: list[str], attempt: int) -> str:
    return (
        f"The execution of the previous plan '{plan_branch}' changed files outside its touch set: {', '.join(files)}. "
        f"Re-plan attempt {attempt} of {MAX_REPLAN_ATTEMPTS}: the engine added these files to the intent's scope "
        "expansion, so list them in the '## Touch Set' section of the new plan, or decompose the plan. They need no "
        f"entry under the '{SCOPE_EXPANSION_HEADING}' heading. A file on the intent's out_of_scope or reserved list "
        "is still refused."
    )


def touch_set_replan_exhausted(files: list[str], attempts: int) -> str:
    return (
        f"Execute stage failed: the execution changed files outside the plan's touch set ({', '.join(files)}) after "
        f"{attempts} re-plan attempts."
    )


def _excluded_change_replan_feedback(plan_branch: str, refusals: dict[str, str], attempt: int) -> str:
    return (
        f"The execution of the previous plan '{plan_branch}' changed file(s) the intent excludes: "
        f"{'; '.join(refusals.values())}. Re-plan attempt {attempt} of {MAX_REPLAN_ATTEMPTS}: these files stay "
        f"excluded ({', '.join(refusals)}). Do not list them in the '## Touch Set' section of the new plan, and write "
        "steps that have the executor do the work without changing them."
    )


def _excluded_change_replan_exhausted(files: list[str], attempts: int) -> str:
    return (
        f"Execute stage failed: the execution changed file(s) the intent excludes ({', '.join(files)}) after "
        f"{attempts} re-plan attempts; the flow halts because the intent excludes the changed file(s)."
    )
