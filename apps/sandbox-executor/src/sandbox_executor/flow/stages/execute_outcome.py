from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol

from sandbox_executor.decomposition_rule import DECISION_DECOMPOSED, DECISION_OVER_BUDGET, DecompositionDecision
from sandbox_executor.flow.context import FlowContext, FlowStage, StageResult
from sandbox_executor.flow.dispatch import _stage_failure
from sandbox_executor.flow.git_refs import (
    _branch_prefix_refspec,
    _discover_child_branch,
    _fetch_refspecs_error,
    _latest_execution_summary,
    _resolve_branch_ref,
    _track_local_branch,
)
from sandbox_executor.flow.plan_refresh import refresh_payload
from sandbox_executor.flow.stage_token_usage import record_runner_usage
from sandbox_executor.flow.stages.decomposition import _run_decomposed_plan
from sandbox_executor.flow.stages.empty_diff_outcome import empty_diff_failure
from sandbox_executor.flow.stages.execute_resume_id import _log_adopted_execution
from sandbox_executor.flow.stages.intent_outcome_guard import intent_outcome_failure
from sandbox_executor.flow.stages.plan_amend import execution_summary_rows, recorded_in_place_amendment
from sandbox_executor.flow.stages.plan_decision import _over_budget_failure
from sandbox_executor.flow.stages.sync_conflict import sync_conflict_result
from sandbox_executor.git import changed_paths, run_git
from sandbox_executor.launcher.docker_memory_admission import memory_size_label
from sandbox_executor.ledger import read_merged_rows_at_ref
from sandbox_executor.redaction import redact_agent_secrets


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
    continued_branch: str = ""
    continued_from: str = ""
    exec_branch: str = ""
    exec_id: str = ""
    exec_ref: str = ""
    summary_row: dict[str, Any] | None = None
    container_status: str | None = None
    base_payload: dict[str, Any] = field(default_factory=dict)
    changed: list[str] = field(default_factory=list)
    tested_head: str = ""
    oom_reason: str | None = None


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


class _OutcomeHost(Protocol):
    context: FlowContext

    # why: a read-only property lets the concrete dataclass attribute override the Protocol member without Any.
    @property
    def state(self) -> ExecuteState: ...

    def _decomposed_outcome(self) -> StageResult: ...


class _ExecuteOutcomeMixin:
    def adopt_execution_branch(self: _OutcomeHost) -> StageResult | None:
        context, state = self.context, self.state
        fetch_error = _fetch_refspecs_error(state.repo_dir, [_branch_prefix_refspec(state.plan_prefix)])
        if fetch_error is not None:
            return _stage_failure(
                self.context,
                FlowStage.EXECUTE,
                state.start_time,
                f"Execute stage failed: the executor agent exited {state.exit_code} but origin branches under "
                f"{state.plan_prefix} could not be fetched to adopt its execution branch: {fetch_error}",
                exit_code=state.exit_code,
            )
        exec_branch: str | None
        if (state.republished or state.continued_branch) and state.exec_branch:
            exec_branch, ambiguity = state.exec_branch, None
        else:
            exec_branch, ambiguity = _discover_child_branch(
                state.repo_dir,
                state.plan_prefix,
                "E",
                before=state.existing_executions,
                preferred_suffix=state.preferred_suffix,
            )
        if ambiguity:
            return _stage_failure(
                self.context, FlowStage.EXECUTE, state.start_time, f"Execute stage failed: {ambiguity}."
            )
        if not exec_branch:
            return _stage_failure(
                self.context,
                FlowStage.EXECUTE,
                state.start_time,
                f"Execute stage failed: no execution branch under {context.plan_branch} was found on origin "
                "after the executor agent exited.",
                exit_code=state.exit_code,
            )
        state.exec_branch = exec_branch
        state.exec_id = exec_id = exec_branch.removesuffix("/_").rsplit("/", 1)[-1]
        _log_adopted_execution(context, exec_id)
        context.execution_branch = exec_branch
        _track_local_branch(context, exec_branch)
        state.exec_ref = exec_ref = f"refs/remotes/origin/{exec_branch}"
        tip = run_git(["rev-parse", "--verify", f"{exec_ref}^{{commit}}"], cwd=state.repo_dir, check=False)
        state.tested_head = tip.stdout.strip() if tip.returncode == 0 else ""
        rows = read_merged_rows_at_ref(state.repo_dir, exec_ref, "executions.jsonl")
        latest = _latest_execution_summary(rows, exec_id, exec_ref)
        state.summary_row = summary_row = amended_run_summary(context, state, latest)
        record_runner_usage(context, "execute", exec_id, summary_row)
        state.container_status = str(summary_row.get("status")) if summary_row else None
        state.base_payload = {
            "execution_id": exec_id,
            "execution_branch": exec_branch,
            "status": state.container_status,
            "exit_code": state.exit_code,
            "token_reduce": context.token_reduce,
            **refresh_payload(context),
        }
        return unrecorded_amended_run_failure(context, state)

    def check_container_outcome(self: _OutcomeHost) -> StageResult | None:
        state = self.state
        summary_row, container_status = state.summary_row, state.container_status
        if summary_row is not None and container_status == DECISION_OVER_BUDGET:
            # why: defence in depth; the pre-dispatch check normally catches this before the container starts.
            return _over_budget_failure(
                self.context,
                state.start_time,
                summary_row.get("entropy"),
                summary_row.get("entropy_budget"),
                dispatched=True,
                **state.base_payload,
            )
        if state.exit_code != 0:
            return _stage_failure(
                self.context,
                FlowStage.EXECUTE,
                state.start_time,
                f"Execute stage failed: executor agent exited with code {state.exit_code}.",
                **state.base_payload,
            )
        if summary_row is not None and container_status == DECISION_DECOMPOSED:
            return self._decomposed_outcome()
        conflict_outcome = sync_conflict_result(self.context, state.start_time, summary_row, state.base_payload)
        state.container_status = str(summary_row.get("status")) if summary_row else None
        return conflict_outcome

    def _decomposed_outcome(self: _OutcomeHost) -> StageResult:
        context, state = self.context, self.state
        precheck = state.precheck
        if precheck is None or precheck.decision != DECISION_DECOMPOSED:
            recorded = precheck.decision if precheck is not None else "no readable decision"
            msg = f"Execute stage failed: the executor reported 'decomposed' but the plan row records '{recorded}'."
            return _stage_failure(self.context, FlowStage.EXECUTE, state.start_time, msg, **state.base_payload)
        record = {**precheck.to_plan_fields(), "plan_branch": context.plan_branch}
        return _run_decomposed_plan(context, state.start_time, record, state.base_payload)

    def guard_empty_diff(self: _OutcomeHost) -> StageResult | None:
        context, state = self.context, self.state
        plan_ref = _resolve_branch_ref(state.repo_dir, str(context.plan_branch))
        try:
            if not plan_ref:
                raise RuntimeError(f"plan branch '{context.plan_branch}' is not available locally or on origin")
            state.changed = changed_paths(state.repo_dir, plan_ref, state.exec_ref)
        except (RuntimeError, TimeoutError) as exc:
            return _stage_failure(
                self.context,
                FlowStage.EXECUTE,
                state.start_time,
                f"Execute stage failed: could not verify the execution diff, so it is treated as a failure: "
                f"{redact_agent_secrets(str(exc))}",
                **state.base_payload,
            )
        if not state.changed:
            return empty_diff_failure(
                context, state.start_time, state.exec_branch, state.summary_row, state.base_payload
            )
        return intent_outcome_failure(
            context, state.start_time, state.exec_branch, state.summary_row, state.base_payload
        )
