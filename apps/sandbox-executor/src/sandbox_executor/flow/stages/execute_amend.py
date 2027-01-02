from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from sandbox_executor.decomposition_rule import DECISION_DECOMPOSED
from sandbox_executor.flow.context import FlowContext, FlowStage, StageResult
from sandbox_executor.flow.dispatch import _stage_failure
from sandbox_executor.flow.execution_recovery import (
    _COMPLETED_EXECUTION_STATUSES,
    RecoveredExecution,
    _resolved_commit,
    rejected_push_error,
)
from sandbox_executor.flow.git_refs import (
    LOCAL_HEAD_REF_PREFIX,
    ORIGIN_REF_PREFIX,
    _append_superseding_execution_row,
    _branch_prefix_refspec,
    _fetch_refspecs_error,
    _latest_execution_summary,
    _parse_ledger_revision,
    _resolve_branch_ref,
)
from sandbox_executor.flow.host_remote import (
    DEFAULT_REMOTE,
    _refuse_agent_plan_ledger_edit,
    push_commit,
    remote_error,
)
from sandbox_executor.flow.stages.empty_diff_outcome import empty_diff_failure
from sandbox_executor.flow.stages.execute_amend_unchanged import _decide_unchanged_amended_run
from sandbox_executor.flow.stages.plan_amend import (
    execution_summary_rows,
    is_amendable_in_place,
    is_direct_stage_branch,
    recorded_in_place_amendment,
)
from sandbox_executor.flow.target_probe import TargetProbeError, merge_tree_conflicts
from sandbox_executor.git import changed_paths, run_git
from sandbox_executor.ledger import build_execution_id
from sandbox_executor.redaction import redact_agent_secrets
from sandbox_executor.ref_names import execution_id_of, from_branch_ref, to_branch_ref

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
    origin_tip: str = ""
    is_unpublished: bool = False

    @property
    def adoption(self) -> str:
        if self.is_completed:
            return "adopt"
        return "publish" if self.is_unpublished else "continue"

    def describe(self) -> str:
        counted = f"{self.baseline_summaries} summary row(s) at the amendment, {self.origin_summaries} on origin now"
        if self.is_completed:
            return f"the completed amended run on '{self.branch}' ({counted}) is adopted and no executor is dispatched"
        if self.is_unpublished:
            return (
                f"the completed amended run kept on the local branch '{self.branch}' ({counted}) is pushed and "
                "adopted and no executor is dispatched"
            )
        return f"execution continues on the existing branch '{self.branch}' ({counted})"


def _unpublished_summaries(repo_dir: str, branch: str) -> list[dict[str, Any]]:
    earlier = execution_summary_rows(repo_dir, branch)
    recorded = execution_summary_rows(repo_dir, branch, LOCAL_HEAD_REF_PREFIX)
    return [row for row in recorded if row not in earlier] if len(recorded) > len(earlier) else []


def _is_not_ancestor(repo_dir: str, ancestor: str, descendant: str) -> bool:
    # why: exit code 1 alone means "not an ancestor"; a ref that does not resolve exits with another code
    return run_git(["merge-base", "--is-ancestor", ancestor, descendant], cwd=repo_dir, check=False).returncode == 1


def _has_diverged(repo_dir: str, branch: str) -> bool:
    origin_ref, local_ref = f"{ORIGIN_REF_PREFIX}{branch}", f"{LOCAL_HEAD_REF_PREFIX}{branch}"
    return _is_not_ancestor(repo_dir, origin_ref, local_ref) and _is_not_ancestor(repo_dir, local_ref, origin_ref)


def _has_unpublished_completed_run(repo_dir: str, branch: str) -> bool:
    refs = [f"{ORIGIN_REF_PREFIX}{branch}", f"{LOCAL_HEAD_REF_PREFIX}{branch}"]
    # why: only a local branch that holds every commit of origin is pushed without a merge
    if run_git(["merge-base", "--is-ancestor", *refs], cwd=repo_dir, check=False).returncode != 0:
        return False
    written = _unpublished_summaries(repo_dir, branch)
    return bool(written) and str(written[-1].get("status") or "") in _COMPLETED_EXECUTION_STATUSES


def in_place_execution(context: FlowContext) -> InPlaceExecution | None:
    recorded = recorded_in_place_amendment(context.intent_data)
    if recorded is None or not recorded.execution_branch or context.plan_branch != recorded.plan_branch:
        return None
    branch, repo_dir = recorded.execution_branch, context.target_worktree
    plan_prefix = from_branch_ref(recorded.plan_branch)
    if not is_amendable_in_place(context) or not is_direct_stage_branch(plan_prefix, branch, "E"):
        return None
    origin_tip = _resolved_commit(repo_dir, f"{ORIGIN_REF_PREFIX}{branch}")
    if not origin_tip:
        return None
    summaries = execution_summary_rows(repo_dir, branch)
    newest = _latest_execution_summary(summaries, execution_id_of(branch), branch)
    # why: a row counted at the amendment belongs to the earlier run, however completed it is
    is_completed = (
        len(summaries) > recorded.execution_summaries
        and newest is not None
        and str(newest.get("status") or "") in _COMPLETED_EXECUTION_STATUSES
    )
    is_unpublished = not is_completed and _has_unpublished_completed_run(repo_dir, branch)
    return InPlaceExecution(
        branch, recorded.execution_summaries, len(summaries), is_completed, origin_tip, is_unpublished
    )


def _continuation_refusal(context: FlowContext, state: ExecuteState, branch: str) -> str | None:
    plan_branch, repo_dir = str(context.plan_branch), state.repo_dir
    if state.precheck is not None and state.precheck.decision == DECISION_DECOMPOSED:
        return (
            f"Execute stage failed: the revised plan on '{plan_branch}' carries a sub-intent list, but an amended "
            f"plan is applied on the existing execution branch '{branch}' and cannot be split. Revise the plan "
            "without a sub-intent list."
        )
    if _has_diverged(repo_dir, branch):
        return (
            f"Execute stage failed: the local execution branch '{branch}' and the same branch on origin each hold "
            f"commits the other lacks. Merge {ORIGIN_REF_PREFIX}{branch} into {LOCAL_HEAD_REF_PREFIX}{branch} and "
            "resume the flow. No executor was dispatched and neither branch was changed."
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
        state.continued_from = execution.origin_tip
        if execution.is_unpublished:
            return _adopt_unpublished_run(context, state, execution)
        if (refusal := _continuation_refusal(context, state, branch)) is not None:
            return _stage_failure(
                context, FlowStage.EXECUTE, state.start_time, refusal, dispatched=False, execution_branch=branch
            )
        state.continued_branch = state.exec_branch = branch
        state.executor_args.append(f"{CONTINUE_EXECUTION_TOKEN}{branch}")
        context.log(f"Stage 3 (amendment in place): {execution.describe()}; no execution branch is created.")
        return None

    def guard_amended_empty_diff(self: _OutcomeHost) -> StageResult | None:
        context, state = self.context, self.state
        if not state.continued_from:
            return None
        try:
            # why: the diff from the plan tip holds the earlier run's work, which is no work of the amended run
            changed = changed_paths(state.repo_dir, state.continued_from, state.exec_ref)
        except (RuntimeError, TimeoutError) as exc:
            return _stage_failure(
                context,
                FlowStage.EXECUTE,
                state.start_time,
                "Execute stage failed: could not verify the diff of the amended run, so it is treated as a failure: "
                f"{redact_agent_secrets(str(exc))}",
                **state.base_payload,
            )
        if changed:
            return None
        decision = _decide_unchanged_amended_run(context, state)
        if decision.failure is not None:
            return decision.failure
        if decision.allow:
            context.log(
                f"Stage 3 (amendment in place): the amended run changed nothing on '{state.exec_branch}' since "
                f"{state.continued_from[:12]}, which holds code beyond '{context.plan_branch}' with no host "
                "verification or review record; proceeding to verification and review."
            )
            return None
        context.log(
            f"Stage 3 (amendment in place): the amended run changed nothing on '{state.exec_branch}' since "
            f"{state.continued_from[:12]}, the tip of the branch before it ({decision.reason})."
        )
        return empty_diff_failure(context, state.start_time, state.exec_branch, state.summary_row, state.base_payload)


def _adopt_unpublished_run(
    context: FlowContext, state: ExecuteState, execution: InPlaceExecution
) -> StageResult | None:
    branch = execution.branch
    recovery = continued_push_recovery(context, state, branch)
    if recovery is not None:
        error, payload = recovery
        return _stage_failure(
            context, FlowStage.EXECUTE, state.start_time, error, dispatched=False, execution_branch=branch, **payload
        )
    state.republished, state.exec_branch = True, branch
    context.log(f"Stage 3 (amendment in place): {execution.describe()}; no execution branch is created.")
    return None


def _push_continued_branch(context: FlowContext, repo_dir: str, branch: str) -> str | None:
    local_ref = f"{LOCAL_HEAD_REF_PREFIX}{branch}"
    ahead = run_git(["rev-list", "--count", f"{ORIGIN_REF_PREFIX}{branch}..{local_ref}"], cwd=repo_dir, check=False)
    if ahead.returncode != 0 or (ahead.stdout or "").strip() in ("", "0"):
        return None
    if refusal := remote_error(_refuse_agent_plan_ledger_edit, repo_dir, local_ref, branch):
        return refusal
    written = _unpublished_summaries(repo_dir, branch)
    if not written:
        # why: origin must never carry execution commits that no ledger row accounts for
        context.log(f"Stage 3: the new commits on '{branch}' carry no new ledger row; kept local and not pushed.")
        return None
    recorded = execution_summary_rows(repo_dir, branch, LOCAL_HEAD_REF_PREFIX)
    latest = _latest_execution_summary(recorded, execution_id_of(branch), branch)
    if latest is None or latest in written:
        return remote_error(push_commit, repo_dir, local_ref, branch, DEFAULT_REMOTE, context.log)
    # why: the executor numbers its row 1, so a host row of a higher revision from the earlier run would outrank it
    revision = _parse_ledger_revision(latest) + 1
    context.log(
        f"Stage 3 (amendment in place): the summary row of the amended run on '{branch}' is recorded again as "
        f"ledger revision {revision}, above the rows of the earlier run."
    )
    return _append_superseding_execution_row(context, branch, {**written[-1], "ledger_revision": revision}, local_ref)


def continued_push_recovery(
    context: FlowContext, state: ExecuteState, branch: str, log: Callable[[str], None] | None = None
) -> tuple[str, dict[str, Any]] | None:
    if not branch:
        return None
    state.push_error = _push_continued_branch(context, state.repo_dir, branch)
    if state.push_error is None:
        return None
    # why: the continued branch is no new branch, so the recovery of new branches finds nothing to name
    local_ref = f"{LOCAL_HEAD_REF_PREFIX}{branch}"
    kept = RecoveredExecution(branch, local_ref, _resolved_commit(state.repo_dir, local_ref), None)
    _fetch_refspecs_error(state.repo_dir, [_branch_prefix_refspec(state.plan_prefix)])
    if _has_diverged(state.repo_dir, branch):
        advice = f"Origin holds commits that branch lacks, so first merge {ORIGIN_REF_PREFIX}{branch} into it."
    else:
        advice = (
            "A resume of the flow pushes that branch again and, when the run on it is completed, adopts it "
            "without dispatching the executor."
        )
    error = f"{rejected_push_error(state.push_error, [kept])} {advice}"
    if log is not None:
        log(error)
    return error, {"recovery_refs": [local_ref], "recovery_pushed": False}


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
        exec_branch = to_branch_ref(f"{state.plan_prefix}/{exec_id}")
        context.log(f"Stage 3 (dry run): executor dispatch skipped; execution branch would be '{exec_branch}'.")
        adoption: dict[str, Any] = {}
    else:
        exec_branch, exec_id = execution.branch, execution_id_of(execution.branch)
        context.log(
            f"Stage 3 (dry run, amendment in place): executor dispatch skipped; {execution.describe()}; "
            "no execution branch would be created."
        )
        adoption = {"execution_adoption": execution.adoption}
    context.execution_branch = exec_branch
    return {
        "execution_id": exec_id,
        "execution_branch": exec_branch,
        "token_reduce": context.token_reduce,
        "dry_run": True,
        **adoption,
    }
