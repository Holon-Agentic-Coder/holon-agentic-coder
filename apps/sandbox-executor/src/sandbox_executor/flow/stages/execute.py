from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from sandbox_executor.decomposition_rule import (
    DECISION_DECOMPOSED,
    DECISION_OVER_BUDGET,
    DecompositionDecision,
    InvalidPlanDecisionError,
)
from sandbox_executor.entrypoint.executor import OVER_BUDGET_EXIT_CODE
from sandbox_executor.flow.admission import admission_stage_failure
from sandbox_executor.flow.context import FlowContext, FlowStage, StageResult, StageStatus
from sandbox_executor.flow.dispatch import _dispatch_role, _recorded_test_fields, _stage_failure
from sandbox_executor.flow.execution_publish import held_execution_failure, hold_unrecorded_executions
from sandbox_executor.flow.execution_recovery import (
    _adopt_completed_execution,
    _record_execution_before_push,
    _republish_recorded_execution,
    rejected_push_failure,
    rejected_push_recovery,
)
from sandbox_executor.flow.git_refs import _snapshot_child_branches
from sandbox_executor.flow.host_remote import fetch_base, publish_new_child_branches, remote_error
from sandbox_executor.flow.partial_head import _newest_partial_head
from sandbox_executor.flow.partial_salvage import salvage_for_resume
from sandbox_executor.flow.plan_refresh import plan_refresh_stage_failure
from sandbox_executor.flow.stages import codemod_executor
from sandbox_executor.flow.stages.decomposition import _sub_intent_depth_error
from sandbox_executor.flow.stages.execute_outcome import _ExecuteOutcomeMixin
from sandbox_executor.flow.stages.execute_resume_id import _local_executions_before_dispatch
from sandbox_executor.flow.stages.execute_veto import execution_veto_error
from sandbox_executor.flow.stages.plan_decision import _over_budget_failure, _plan_budget_decision
from sandbox_executor.flow.stages.plan_support import replan_feedback_env
from sandbox_executor.flow.stages.token_scope_guard import token_scope_failure
from sandbox_executor.flow.stages.touch_set_guard import touch_set_violation_result
from sandbox_executor.flow.target_sync_hooks import at_stage_boundary, consume_target_merge_notice
from sandbox_executor.flow.target_sync_result import SyncBoundary
from sandbox_executor.flow_guard import SKIP_PUSH_DISPATCH_ERROR
from sandbox_executor.git import run_git
from sandbox_executor.launcher import run_tracking
from sandbox_executor.launcher.docker_memory_admission import memory_admission_refusal, memory_size_label
from sandbox_executor.ledger import build_execution_id
from sandbox_executor.naming import MissingTickerError, model_code, ticker_for
from sandbox_executor.quota_park import ExhaustedRunner, park_execution
from sandbox_executor.quota_step_down import PAYLOAD_KEY as STEP_DOWNS_KEY
from sandbox_executor.quota_step_down import execution_step_down


def _resumable_partial_branch(repo_dir: str, branches: set[str]) -> str | None:
    # why: only the branch is chosen here; the executor re-reads and verifies the partial head itself
    newest = _newest_partial_head(repo_dir, branches)
    return newest[0] if newest else None


def _oom_failure_reason(oom_kills: dict[str, int], exit_code: int) -> str | None:
    if not oom_kills:
        return None
    name, memory_limit_bytes = next(iter(oom_kills.items()))
    limit = f"its {memory_size_label(memory_limit_bytes)} memory limit" if memory_limit_bytes else "an unreported limit"
    return f"executor container {name} was OOM-killed (Docker State.OOMKilled true) at {limit}; exit code {exit_code}"


@dataclass(slots=True)
class ExecuteState:
    start_time: str
    plan_prefix: str = ""
    repo_dir: str = ""
    preferred_suffix: str = ""
    target_branch: str = ""
    precheck: DecompositionDecision | None = None
    existing_executions: set[str] = field(default_factory=set)
    executor_args: list[str] = field(default_factory=list)
    exit_code: int = 0
    push_error: str | None = None
    republished: bool = False
    exec_branch: str = ""
    exec_id: str = ""
    exec_ref: str = ""
    summary_row: dict[str, Any] | None = None
    container_status: str | None = None
    base_payload: dict[str, Any] = field(default_factory=dict)
    changed: list[str] = field(default_factory=list)
    tested_head: str = ""
    oom_reason: str | None = None


class ExecuteStage(_ExecuteOutcomeMixin):
    def __init__(self, context: FlowContext, resume_partial: bool = False) -> None:
        self.context = context
        self.resume_partial = resume_partial
        self.state = ExecuteState(start_time=datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"))

    def steps(self) -> tuple[Callable[[], StageResult | None], ...]:
        return (
            self.preflight,
            self.check_token_scopes,
            self.admit_and_refresh_plan,
            self.resume_point,
            self.salvage_partial,
            self.dispatch_executor,
            self.adopt_execution_branch,
            self.check_container_outcome,
            self.guard_empty_diff,
        )

    def run(self) -> StageResult:
        context = self.context
        context.log("Starting Stage 3: Plan Execution")
        result = self._run_steps()
        step_downs: list[dict[str, Any]] = []
        while result.status == StageStatus.FAILED and (step := execution_step_down(context, self.state.summary_row)):
            step_downs.append(step)
            # why: the retry continues the failed attempt's partial work on the next ladder model.
            self.resume_partial = True
            self.state = ExecuteState(start_time=self.state.start_time)
            result = self._run_steps()
        if step_downs:
            result.payload[STEP_DOWNS_KEY] = step_downs
        if result.status == StageStatus.FAILED:
            runner = ExhaustedRunner(context.agent, context.model)
            parked_at = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
            park_execution(result.payload, self.state.summary_row, runner, parked_at, context.log)
        return result

    def _run_steps(self) -> StageResult:
        for step in self.steps():
            result = step()
            if result is not None:
                return result
        return self.record_execution()

    def _fail(self, error: str, **payload: Any) -> StageResult:
        return _stage_failure(self.context, FlowStage.EXECUTE, self.state.start_time, error, **payload)

    def preflight(self) -> StageResult | None:
        context, state = self.context, self.state
        if not context.plan_branch:
            err = "Cannot run Execute stage without an active plan_branch in FlowContext."
            context.log(err)
            return StageResult(
                stage=FlowStage.EXECUTE, status=StageStatus.FAILED, start_time=state.start_time, error=err
            )
        state.plan_prefix = context.plan_branch.removesuffix("/_").rstrip("/")
        state.repo_dir = context.target_worktree
        try:
            # why: the new execution branch ends in the runner's ticker and model code, so a ticker-less runner fails
            state.preferred_suffix = f"-{ticker_for(context.agent)}-{model_code(context.model)}"
        except MissingTickerError as exc:
            return self._fail(f"Execute stage failed: {exc}")
        veto_error = execution_veto_error(context)
        if veto_error is not None:
            return StageResult(
                stage=FlowStage.EXECUTE, status=StageStatus.FAILED, start_time=state.start_time, error=veto_error
            )
        if context.dry_run:
            return self._dry_run_result()
        if context.skip_push:
            return self._fail(SKIP_PUSH_DISPATCH_ERROR)
        return None

    def _dry_run_result(self) -> StageResult:
        context, start_time = self.context, self.state.start_time
        exec_id = build_execution_id(int(time.time()), self.state.plan_prefix, context.agent, context.model)
        exec_branch = f"{self.state.plan_prefix}/{exec_id}/_"
        context.execution_branch = exec_branch
        context.log(f"Stage 3 (dry run): executor dispatch skipped; execution branch would be '{exec_branch}'.")
        admission_stage_failure(context, start_time)
        plan_refresh_stage_failure(context, start_time)
        result = StageResult(
            stage=FlowStage.EXECUTE,
            status=StageStatus.SUCCESS,
            start_time=start_time,
            end_time=datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            payload={
                "execution_id": exec_id,
                "execution_branch": exec_branch,
                "token_reduce": context.token_reduce,
                "dry_run": True,
            },
        )
        context.stage_results["execute"] = result
        return result

    def check_token_scopes(self) -> StageResult | None:
        return token_scope_failure(self.context, self.state.start_time)

    def admit_and_refresh_plan(self) -> StageResult | None:
        context, state = self.context, self.state
        state.target_branch = context.intent_data.get("target_branch", "main")
        if (failure := at_stage_boundary(context, FlowStage.EXECUTE, SyncBoundary.STAGE_START)) is not None:
            return failure
        try:
            state.precheck = precheck = _plan_budget_decision(context)
        except InvalidPlanDecisionError as exc:
            return self._fail(str(exc), dispatched=False)
        if precheck is not None and precheck.decision == DECISION_OVER_BUDGET:
            return _over_budget_failure(
                context, state.start_time, precheck.entropy, precheck.entropy_budget, dispatched=False
            )
        if precheck is not None and precheck.decision == DECISION_DECOMPOSED:
            # why: refuse an over-deep sub-intent list before dispatch, so no executor container or branch is spent
            depth_error = _sub_intent_depth_error(context)
            if depth_error is not None:
                return self._fail(depth_error, dispatched=False)
            # why: a SPLIT parent never executes code itself and each child admits its own narrow subset,
            # why: so admitting the parent union would only serialise the flow behind unrelated PRs.
            return plan_refresh_stage_failure(context, state.start_time)
        # why: always refresh plan_branch onto origin/<target> before dispatch, even without an admission wait
        return admission_stage_failure(context, state.start_time) or plan_refresh_stage_failure(
            context, state.start_time
        )

    def resume_point(self) -> StageResult | None:
        context, state = self.context, self.state
        existing_executions = _snapshot_child_branches(state.repo_dir, state.plan_prefix, "E")
        if existing_executions is None:
            return self._fail(
                f"Execute stage failed: could not fetch origin branches under {state.plan_prefix} "
                "before dispatching the executor."
            )
        state.existing_executions = existing_executions
        base_error = remote_error(fetch_base, state.repo_dir, state.target_branch)
        if base_error is not None:
            return self._fail(f"Execute stage failed: {base_error}")
        state.executor_args = [str(context.plan_branch), context.agent, context.model]
        return None

    def salvage_partial(self) -> StageResult | None:
        if not self.resume_partial:
            return None
        context, state = self.context, self.state
        branch, reuse_error = _republish_recorded_execution(context, state.plan_prefix, state.existing_executions)
        if not reuse_error and not branch:
            branch, reuse_error = _adopt_completed_execution(context, state.plan_prefix, state.existing_executions)
        if reuse_error:
            return self._fail(reuse_error, dispatched=False, execution_branch=branch)
        if branch:
            state.republished, state.exec_branch = True, branch
            return None
        state.existing_executions, salvage_error = salvage_for_resume(
            context, state.plan_prefix, state.existing_executions
        )
        if salvage_error:
            return self._fail(salvage_error, dispatched=False)
        partial_branch = _resumable_partial_branch(state.repo_dir, state.existing_executions)
        if partial_branch:
            state.executor_args.append(partial_branch)
            context.log(f"Stage 3 resume: continuing partial work from {partial_branch}")
        else:
            context.log("Stage 3 resume: no failed execution branch carries partial work; starting from the plan tip.")
        return None

    def dispatch_executor(self) -> StageResult | None:
        if self.state.republished:
            return None
        context, state = self.context, self.state
        predates = _local_executions_before_dispatch(context, state.plan_prefix, state.existing_executions)
        codemods = codemod_executor.declared_codemods(context.intent_data)
        if codemods:
            state.exit_code = exit_code = codemod_executor.run_codemod_execution(context, codemods)
        else:
            dispatched = self._dispatch_agent_executor()
            if isinstance(dispatched, StageResult):
                return dispatched
            state.exit_code = exit_code = dispatched
        # why: the container only commits; the host pushes each committed branch with its ledger row, failed included
        left_alone = hold_unrecorded_executions(context, state.plan_prefix, state.existing_executions)
        recorded = _record_execution_before_push(context, state.plan_prefix, left_alone)
        state.push_error = remote_error(
            publish_new_child_branches, state.repo_dir, state.plan_prefix, "E", left_alone, context.log
        )
        held = left_alone - state.existing_executions - predates
        # why: an over-budget exit's committed row decides, and a failure below returns before the recovery error
        exit_failed = exit_code not in (0, OVER_BUDGET_EXIT_CODE)
        log = context.log if held or exit_failed else None
        recovery = rejected_push_recovery(state.repo_dir, state.plan_prefix, left_alone, state.push_error, log)
        if held_failure := held_execution_failure(context, state.start_time, held, exit_code):
            return held_failure
        if exit_failed:
            oom_payload = {"oom_killed": True} if state.oom_reason else {}
            cause = state.oom_reason or f"executor agent exited with code {exit_code}"
            return self._fail(f"Execute stage failed: {cause}.", exit_code=exit_code, **oom_payload)
        return rejected_push_failure(context, state.start_time, recovery, exit_code, recorded)

    def _dispatch_agent_executor(self) -> int | StageResult:
        context, state = self.context, self.state
        # why: an earlier role's OOM kill in this flow run must not be reported as the executor's.
        run_tracking.take_oom_kills()
        run_tracking.set_admission_check(memory_admission_refusal)
        try:
            with replan_feedback_env("", consume_target_merge_notice(context)):
                exit_code = _dispatch_role(context, "executor", state.executor_args)
        finally:
            run_tracking.set_admission_check(None)
        refusal = run_tracking.take_admission_refusal()
        if refusal is not None:
            # why: nothing was started, so there is no branch to hold or publish; the flow resumes from its checkpoint.
            return self._fail(f"Execute stage failed: {refusal}", dispatched=False, memory_admission="refused")
        state.oom_reason = _oom_failure_reason(run_tracking.take_oom_kills(), exit_code)
        return exit_code

    def record_execution(self) -> StageResult:
        context, state = self.context, self.state
        summary_row = state.summary_row
        if summary_row is None:
            return self._fail(
                f"Execute stage failed: '{state.exec_branch}' carries no executions.jsonl summary row for "
                f"{state.exec_id}.",
                **state.base_payload,
            )
        if state.container_status != "success":
            detail = summary_row.get("summary") or "no summary"
            if state.oom_reason:
                detail = f"{state.oom_reason}; {detail}"
            return self._fail(
                f"Execute stage failed: executor agent recorded status '{state.container_status}': {detail}",
                **state.base_payload,
            )
        violation = touch_set_violation_result(
            context, state.start_time, summary_row, state.changed, state.base_payload
        )
        if violation is not None:
            return violation
        # why: capture the tested commit before STAGE_END sync so Stage 4 applies test evidence only to it.
        if not state.tested_head:
            tip = run_git(["rev-parse", "--verify", f"{state.exec_ref}^{{commit}}"], cwd=state.repo_dir, check=False)
            state.tested_head = tip.stdout.strip() if tip.returncode == 0 else ""
        if (
            not state.base_payload.get("sync_conflict_resolved")
            and (end_err := at_stage_boundary(context, FlowStage.EXECUTE, SyncBoundary.STAGE_END)) is not None
        ):
            return end_err
        end_time = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        context.log(f"Stage 3 completed: Execution branch '{state.exec_branch}' changes {len(state.changed)} path(s).")
        result = StageResult(
            stage=FlowStage.EXECUTE,
            status=StageStatus.SUCCESS,
            start_time=state.start_time,
            end_time=end_time,
            # why: the executor's own test measurement comes from its summary row; None means not measured.
            payload={
                **state.base_payload,
                "changed_files": len(state.changed),
                "head_sha": state.tested_head,
                **_recorded_test_fields(summary_row),
            },
        )
        context.stage_results["execute"] = result
        return result


def run_execute_stage(context: FlowContext, resume_partial: bool = False) -> StageResult:
    return ExecuteStage(context, resume_partial).run()
