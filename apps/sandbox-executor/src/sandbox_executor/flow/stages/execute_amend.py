from __future__ import annotations

import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from sandbox_executor.decomposition_rule import DECISION_DECOMPOSED
from sandbox_executor.flow.context import FlowContext, FlowStage, StageResult
from sandbox_executor.flow.dispatch import _stage_failure
from sandbox_executor.flow.execution_recovery import _COMPLETED_EXECUTION_STATUSES
from sandbox_executor.flow.git_refs import (
    LOCAL_HEAD_REF_PREFIX,
    ORIGIN_REF_PREFIX,
    _branch_prefix_refspec,
    _fetch_refspecs_error,
    _latest_execution_summary,
    _origin_has_branch,
    _resolve_branch_ref,
)
from sandbox_executor.flow.host_remote import DEFAULT_REMOTE, push_commit, remote_error
from sandbox_executor.flow.stages.plan_amend import (
    execution_summary_rows,
    is_amendable_in_place,
    is_direct_stage_branch,
    recorded_in_place_amendment,
)
from sandbox_executor.flow.target_probe import TargetProbeError, merge_tree_conflicts
from sandbox_executor.git import run_git
from sandbox_executor.ledger import build_execution_id
from sandbox_executor.ref_names import execution_id_of, from_branch_ref

if TYPE_CHECKING:
    from sandbox_executor.flow.stages.execute_outcome import ExecuteState, _OutcomeHost

CONTINUE_EXECUTION_TOKEN = "--continue-execution="
_LEDGER_DIR = "holon-knowledge/ledger/"


@dataclass(frozen=True)
class InPlaceExecution:
    branch: str
    baseline_summaries: int
    origin_summaries: int
    is_completed: bool

    def describe(self) -> str:
        counted = f"{self.baseline_summaries} summary row(s) at the amendment, {self.origin_summaries} on origin now"
        if self.is_completed:
            return f"the completed amended run on '{self.branch}' ({counted}) is adopted and no executor is dispatched"
        return f"execution continues on the existing branch '{self.branch}' ({counted})"


def in_place_execution(context: FlowContext) -> InPlaceExecution | None:
    recorded = recorded_in_place_amendment(context.intent_data)
    if recorded is None or not recorded.execution_branch or context.plan_branch != recorded.plan_branch:
        return None
    branch, repo_dir = recorded.execution_branch, context.target_worktree
    plan_prefix = from_branch_ref(recorded.plan_branch)
    if not is_amendable_in_place(context) or not is_direct_stage_branch(plan_prefix, branch, "E"):
        return None
    if not _origin_has_branch(repo_dir, branch):
        return None
    summaries = execution_summary_rows(repo_dir, branch)
    newest = _latest_execution_summary(summaries, execution_id_of(branch), branch)
    # why: a row counted at the amendment belongs to the earlier run, however completed it is
    is_completed = (
        len(summaries) > recorded.execution_summaries
        and newest is not None
        and str(newest.get("status") or "") in _COMPLETED_EXECUTION_STATUSES
    )
    return InPlaceExecution(branch, recorded.execution_summaries, len(summaries), is_completed)


def _continuation_refusal(context: FlowContext, state: ExecuteState, branch: str) -> str | None:
    plan_branch, repo_dir = str(context.plan_branch), state.repo_dir
    if state.precheck is not None and state.precheck.decision == DECISION_DECOMPOSED:
        return (
            f"Execute stage failed: the revised plan on '{plan_branch}' carries a sub-intent list, but an amended "
            f"plan is applied on the existing execution branch '{branch}' and cannot be split. Revise the plan "
            "without a sub-intent list."
        )
    plan_ref = _resolve_branch_ref(repo_dir, plan_branch) or f"{ORIGIN_REF_PREFIX}{plan_branch}"
    try:
        conflicted = merge_tree_conflicts(repo_dir, f"{ORIGIN_REF_PREFIX}{branch}", plan_ref)
    except TargetProbeError as exc:
        return f"Execute stage failed: could not check that the revised plan merges into '{branch}': {exc}."
    # why: the executor reconciles ledger conflicts itself, so only other paths stop the continuation
    outside_ledgers = [path for path in conflicted if not path.startswith(_LEDGER_DIR)]
    if not outside_ledgers:
        return None
    return (
        f"Execute stage failed: the revised plan on '{plan_branch}' does not merge into the existing execution "
        f"branch '{branch}'; conflicting path(s): {', '.join(outside_ledgers)}. No executor was dispatched and "
        "neither branch was changed."
    )


class _AmendedExecutionMixin:
    def continue_amended_execution(self: _OutcomeHost) -> StageResult | None:
        context, state = self.context, self.state
        execution = in_place_execution(context)
        if execution is None:
            return None
        branch = execution.branch
        if execution.is_completed:
            state.republished, state.exec_branch = True, branch
            context.log(f"Stage 3 (amendment in place): {execution.describe()}; no execution branch is created.")
            return None
        if (refusal := _continuation_refusal(context, state, branch)) is not None:
            return _stage_failure(
                context, FlowStage.EXECUTE, state.start_time, refusal, dispatched=False, execution_branch=branch
            )
        state.continued_branch = state.exec_branch = branch
        state.executor_args.append(f"{CONTINUE_EXECUTION_TOKEN}{branch}")
        context.log(f"Stage 3 (amendment in place): {execution.describe()}; no execution branch is created.")
        return None


def push_continued_branch(context: FlowContext, state: ExecuteState) -> str | None:
    branch, repo_dir = state.continued_branch, state.repo_dir
    if not branch:
        return None
    local_ref = f"{LOCAL_HEAD_REF_PREFIX}{branch}"
    ahead = run_git(["rev-list", "--count", f"{ORIGIN_REF_PREFIX}{branch}..{local_ref}"], cwd=repo_dir, check=False)
    if ahead.returncode != 0 or (ahead.stdout or "").strip() in ("", "0"):
        return None
    recorded = len(execution_summary_rows(repo_dir, branch, LOCAL_HEAD_REF_PREFIX))
    if recorded <= len(execution_summary_rows(repo_dir, branch)):
        # why: origin must never carry execution commits that no ledger row accounts for
        context.log(f"Stage 3: the new commits on '{branch}' carry no new ledger row; kept local and not pushed.")
        return None
    return remote_error(push_commit, repo_dir, local_ref, branch, DEFAULT_REMOTE, context.log)


def amended_run_summary(
    context: FlowContext, state: ExecuteState, latest: dict[str, Any] | None
) -> dict[str, Any] | None:
    if not state.continued_branch:
        return latest
    recorded = recorded_in_place_amendment(context.intent_data)
    baseline = recorded.execution_summaries if recorded is not None else 0
    # why: without a row written after the amendment, the latest row is the earlier run's and proves nothing
    return latest if len(execution_summary_rows(state.repo_dir, state.continued_branch)) > baseline else None


def unrecorded_amended_run_failure(context: FlowContext, state: ExecuteState) -> StageResult | None:
    if not state.continued_branch or state.summary_row is not None:
        return None
    error = (
        f"Execute stage failed: the executor agent exited with code {state.exit_code} and recorded no new "
        f"executions.jsonl summary row for {state.exec_id} on the continued execution branch "
        f"'{state.continued_branch}'; the row of the run before the amendment is not taken as the amended run, "
        "and commits without a new row were kept local and not pushed."
    )
    return _stage_failure(context, FlowStage.EXECUTE, state.start_time, error, **state.base_payload)


def dry_run_execution_payload(context: FlowContext, state: ExecuteState) -> dict[str, Any]:
    if recorded_in_place_amendment(context.intent_data) is not None:
        fetch_error = _fetch_refspecs_error(state.repo_dir, [_branch_prefix_refspec(state.plan_prefix)])
        if fetch_error is not None:
            context.log(
                f"Stage 3 (dry run): could not fetch '{state.plan_prefix}' ({fetch_error}); using the refs present."
            )
    execution = in_place_execution(context)
    if execution is None:
        exec_id = build_execution_id(int(time.time()), state.plan_prefix, context.agent, context.model)
        exec_branch = f"{state.plan_prefix}/{exec_id}/_"
        context.log(f"Stage 3 (dry run): executor dispatch skipped; execution branch would be '{exec_branch}'.")
        adoption: dict[str, Any] = {}
    else:
        exec_branch, exec_id = execution.branch, execution_id_of(execution.branch)
        context.log(
            f"Stage 3 (dry run, amendment in place): executor dispatch skipped; {execution.describe()}; "
            "no execution branch would be created."
        )
        adoption = {"execution_adoption": "adopt" if execution.is_completed else "continue"}
    context.execution_branch = exec_branch
    return {
        "execution_id": exec_id,
        "execution_branch": exec_branch,
        "token_reduce": context.token_reduce,
        "dry_run": True,
        **adoption,
    }
