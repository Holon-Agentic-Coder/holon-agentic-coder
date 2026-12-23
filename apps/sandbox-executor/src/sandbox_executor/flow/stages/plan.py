from __future__ import annotations

import logging
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, cast

from sandbox_executor.flow.base_files import list_base_files
from sandbox_executor.flow.context import FlowContext, FlowStage, StageResult, StageStatus
from sandbox_executor.flow.dispatch import _dispatch_role, _stage_failure
from sandbox_executor.flow.git_refs import (
    _branch_prefix_refspec,
    _discover_child_branch,
    _fetch_refspecs_error,
    _git_show_text,
    _snapshot_child_branches,
    _track_local_branch,
)
from sandbox_executor.flow.host_remote import new_local_child_branches, remote_error
from sandbox_executor.flow.in_flight import AdmissionUnavailable
from sandbox_executor.flow.stages import plan_fast_path, plan_scope_guard
from sandbox_executor.flow.stages.plan_child import _ChildPlanSteps, _expected_plan_branch, _plans_owner_of
from sandbox_executor.flow.stages.plan_resume import (
    AMBIGUOUS_PLAN_BRANCHES_HINT,
    _clear_downstream_stage_results,
    _intent_scope_mismatch,
    adopt_existing_plan,
    publish_planned_branches,
)
from sandbox_executor.flow.stages.plan_scope_exclusion import _excluded_path_refusals, _plan_exclusion_failure_message
from sandbox_executor.flow.stages.plan_support import (
    dry_run_plan_result,
    plan_metrics,
    plan_stage_payload,
    replan_feedback_env,
)
from sandbox_executor.flow.stages.stage_support import consult_knowledge, stage_success
from sandbox_executor.flow.stages.touch_set_widening import (
    _EXECUTE_WIDENING_STAGE,
    _PLAN_WIDENING_STAGE,
    _record_scope_expansion,
    _stored_expansions,
    _widening_entries,
)
from sandbox_executor.flow.target_sync_hooks import at_stage_boundary, consume_target_merge_notice
from sandbox_executor.flow.target_sync_result import SyncBoundary
from sandbox_executor.flow_guard import SKIP_PUSH_DISPATCH_ERROR
from sandbox_executor.intent_refresh import ENGINE_RECORDED_STAGE_KEY
from sandbox_executor.ledger import read_merged_rows_at_ref
from sandbox_executor.naming import MissingTickerError, model_code, ticker_for
from sandbox_executor.plan_attempt import settle_failed_plan_attempt, snapshot_plan_attempt
from sandbox_executor.plan_paths import is_child_plan_branch, is_row_of_plan, recorded_plan_file
from sandbox_executor.quota_park import RECORD_TIME_FORMAT, ExhaustedRunner, park_plan, read_quota_stop
from sandbox_executor.quota_step_down import PAYLOAD_KEY as STEP_DOWNS_KEY
from sandbox_executor.quota_step_down import is_stall_text, step_down_for_quota, step_down_for_stall

logger = logging.getLogger(__name__)


@dataclass
class PlanStage:
    context: FlowContext
    start_time: str
    intent_prefix: str
    repo_dir: str
    preferred_suffix: str = ""
    existing_plans: set[str] = field(default_factory=set)
    plan_branch: str = ""
    plan_row: dict[str, Any] = field(default_factory=dict)
    plan_file: str = ""
    plan_content: str = ""
    model_step_downs: list[dict[str, Any]] = field(default_factory=list)
    scope_widening: list[dict[str, str]] = field(default_factory=list)

    @property
    def no_plan_error(self) -> str:
        return (
            f"Plan stage failed: no planner agent produced plans/P-*.md on a plan branch under "
            f"{self.context.intent_branch}; refusing to fabricate a plan."
        )

    def resolve_suffix(self) -> StageResult | None:
        try:
            self.preferred_suffix = f"-{ticker_for(self.context.agent)}-{model_code(self.context.model)}"
        except MissingTickerError as exc:
            return _stage_failure(self.context, FlowStage.PLAN, self.start_time, f"Plan stage failed: {exc}")
        return None

    def adopt_existing(self) -> StageResult | None:
        branch, error = adopt_existing_plan(self.context, self.intent_prefix)
        if error is not None:
            return _stage_failure(self.context, FlowStage.PLAN, self.start_time, f"Plan stage failed: {error}")
        self.plan_branch = branch
        return None

    def check_intent_scope(self) -> StageResult | None:
        mismatch = _intent_scope_mismatch(self.context, self.intent_prefix)
        if mismatch is None:
            return None
        message, payload = mismatch
        return _stage_failure(self.context, FlowStage.PLAN, self.start_time, message, **payload)

    def produce(self) -> StageResult | None:
        if (failure := self.prepare() or self.check_intent_scope() or self.adopt_existing()) is not None:
            return failure
        if not self.plan_branch and self.try_fast_path():
            return self.read_plan()
        steps = () if self.plan_branch else (self.dispatch_with_step_down, self.adopt_plan_branch)
        for step in (*steps, self.read_plan):
            if (failure := step()) is not None:
                return failure
        return None

    def try_fast_path(self) -> bool:
        eligibility = plan_fast_path._fast_path_eligibility(self.context.intent_data, bool(self.plan_branch))
        if not eligibility.eligible:
            return False
        plan, error = plan_fast_path._publish_fast_path_plan(
            self.context, self.intent_prefix, self.context.agent, self.context.model
        )
        if error is not None or plan is None:
            # why: the fast path fails safe into the proven LLM planner path instead of failing the stage.
            self.context.log(f"Stage 2 fast path declined: {error}")
            return False
        self.plan_branch = plan.plan_branch
        return True

    def prepare(self) -> StageResult | None:
        if self.context.skip_push:
            return _stage_failure(self.context, FlowStage.PLAN, self.start_time, SKIP_PUSH_DISPATCH_ERROR)
        if (failure := at_stage_boundary(self.context, FlowStage.PLAN, SyncBoundary.STAGE_START)) is not None:
            return failure
        return self.snapshot_existing_plans()

    def snapshot_existing_plans(self) -> StageResult | None:
        existing_plans = _snapshot_child_branches(self.repo_dir, self.intent_prefix, "P")
        if existing_plans is None:
            return _stage_failure(
                self.context,
                FlowStage.PLAN,
                self.start_time,
                f"Plan stage failed: could not fetch origin branches under {self.intent_prefix} before dispatching "
                "the planner.",
            )
        local = new_local_child_branches(self.repo_dir, self.intent_prefix, "P", set())
        self.existing_plans = existing_plans | set(local)
        return None

    def dispatch_with_step_down(self) -> StageResult | None:
        while (failure := self.dispatch_planner()) is not None:
            if (record := self.next_rung_after(failure)) is None:
                return failure
            self.model_step_downs.append(record)
            # why: the refreshed snapshot holds the failed attempt's salvage branch, so it is never adopted.
            if (retry_failure := self.resolve_suffix() or self.snapshot_existing_plans()) is not None:
                return retry_failure
        return None

    def next_rung_after(self, failure: StageResult) -> dict[str, Any] | None:
        exhausted = ExhaustedRunner(self.context.agent, self.context.model)
        stop = read_quota_stop(failure.error)
        if stop is None:
            return step_down_for_stall(self.context, exhausted) if is_stall_text(failure.error) else None
        record = step_down_for_quota(self.context, exhausted, stop)
        if record is None:
            recorded_at = datetime.now(UTC).strftime(RECORD_TIME_FORMAT)
            park_plan(failure.payload, exhausted, stop, recorded_at, self.context.log)
        return record

    def dispatch_planner(self) -> StageResult | None:
        context = self.context
        intent_branch = cast("str", context.intent_branch)
        replan_feedback = str(context.intent_data.get("replan_feedback") or "").strip()
        with replan_feedback_env(replan_feedback, consume_target_merge_notice(context)):
            attempt_before = snapshot_plan_attempt(self.repo_dir, _plans_owner_of(intent_branch))
            exit_code = _dispatch_role(context, "planner", [intent_branch, context.agent, context.model])
        push_failure = self.publish_planned(exit_code)
        if exit_code != 0:
            # why: a failed attempt leaves no untracked plan file, and its own failure detail names the cause.
            detail = settle_failed_plan_attempt(self.repo_dir, _plans_owner_of(intent_branch), attempt_before)
            cause = f"Plan stage failed: {detail}" if detail else self.no_plan_error
            error = f"{cause} (planner agent exited with code {exit_code})"
            return _stage_failure(context, FlowStage.PLAN, self.start_time, error)
        return push_failure

    def publish_planned(self, exit_code: int) -> StageResult | None:
        # why: the host pushes every plan branch the container committed, a failed planner's salvage commit included.
        push_error = publish_planned_branches(
            self.context, self.intent_prefix, self.existing_plans, self.preferred_suffix, remote_error
        )
        if push_error is None or exit_code != 0:
            return None
        return _stage_failure(self.context, FlowStage.PLAN, self.start_time, f"Plan stage failed: {push_error}")

    def adopt_plan_branch(self) -> StageResult | None:
        fetch_error = _fetch_refspecs_error(self.repo_dir, [_branch_prefix_refspec(self.intent_prefix)])
        if fetch_error is not None:
            return _stage_failure(
                self.context,
                FlowStage.PLAN,
                self.start_time,
                f"Plan stage failed: the planner agent exited 0 but origin branches under {self.intent_prefix} "
                f"could not be fetched to adopt its plan branch: {fetch_error}",
            )
        plan_branch, ambiguity = _discover_child_branch(
            self.repo_dir, self.intent_prefix, "P", before=self.existing_plans, preferred_suffix=self.preferred_suffix
        )
        if ambiguity:
            return _stage_failure(
                self.context,
                FlowStage.PLAN,
                self.start_time,
                f"Plan stage failed: {ambiguity}; {AMBIGUOUS_PLAN_BRANCHES_HINT}.",
            )
        if not plan_branch:
            return _stage_failure(self.context, FlowStage.PLAN, self.start_time, self.no_plan_error)
        self.plan_branch = plan_branch
        return None

    def read_plan(self) -> StageResult | None:
        plan_ref = f"refs/remotes/origin/{self.plan_branch}"
        plan_rows = [
            r
            for r in read_merged_rows_at_ref(self.repo_dir, plan_ref, "plans.jsonl")
            if is_row_of_plan(r, self.plan_branch)
        ]
        self.plan_row = plan_rows[-1] if plan_rows else {}
        self.plan_file = recorded_plan_file(self.plan_row.get("plan_file"), self.plan_branch)
        plan_content = _git_show_text(self.repo_dir, plan_ref, self.plan_file)
        if plan_content is None:
            return _stage_failure(
                self.context, FlowStage.PLAN, self.start_time, self.no_plan_error, plan_branch=self.plan_branch
            )
        self.plan_content = plan_content
        return self.check_touch_set()

    def check_touch_set(self) -> StageResult | None:
        if missing_reason := plan_scope_guard._missing_touch_set_reason(self.plan_content, self.plan_row):
            return _stage_failure(
                self.context,
                FlowStage.PLAN,
                self.start_time,
                plan_scope_guard._missing_touch_set_failure_message(self.plan_branch, missing_reason),
                plan_branch=self.plan_branch,
                plan_file=self.plan_file,
                failure_reason=plan_scope_guard.PLAN_TOUCH_SET_MISSING,
            )
        if malformed := plan_scope_guard._malformed_touch_set_bullets(self.plan_content):
            return self.fail_malformed_touch_set(malformed, [])
        out_of_scope = plan_scope_guard._out_of_scope_touch_set_paths(
            self.context.intent_data, self.plan_content, self.plan_row
        )
        if not out_of_scope:
            return None
        base_files = self.base_files()
        if short_paths := plan_scope_guard._short_touch_set_paths(self.plan_content, out_of_scope, base_files):
            return self.fail_malformed_touch_set([], short_paths)
        return self.widen_or_refuse(out_of_scope)

    def widen_or_refuse(self, out_of_scope: list[str]) -> StageResult | None:
        intent_data = self.context.intent_data
        if refusals := _excluded_path_refusals(intent_data, out_of_scope):
            message = _plan_exclusion_failure_message(self.plan_branch, refusals)
        elif not any(
            isinstance(item, Mapping) and item.get(ENGINE_RECORDED_STAGE_KEY) == _EXECUTE_WIDENING_STAGE
            for item in _stored_expansions(intent_data)
        ):
            message = plan_scope_guard._plan_scope_failure_message(self.plan_branch, out_of_scope)
        else:
            reason = f"plan {self.plan_branch} lists the file on the re-plan after a touch-set violation"
            self.scope_widening = _widening_entries(out_of_scope, reason, _PLAN_WIDENING_STAGE)
            _record_scope_expansion(intent_data, self.scope_widening)
            self.context.log(f"Stage 2 widened the intent scope expansion with {', '.join(out_of_scope)}.")
            return None
        return _stage_failure(
            self.context,
            FlowStage.PLAN,
            self.start_time,
            message,
            plan_branch=self.plan_branch,
            plan_file=self.plan_file,
            failure_reason=plan_scope_guard.PLAN_SCOPE_VIOLATION,
            out_of_scope_touch_set=out_of_scope,
        )

    def base_files(self) -> frozenset[str]:
        listed = list_base_files(self.repo_dir, self.context.target_branch)
        if isinstance(listed, AdmissionUnavailable):
            return frozenset()
        return listed

    def fail_malformed_touch_set(
        self, malformed: list[tuple[int, str]], short_paths: list[tuple[int | None, str, list[str]]]
    ) -> StageResult:
        return _stage_failure(
            self.context,
            FlowStage.PLAN,
            self.start_time,
            plan_scope_guard._touch_set_format_failure_message(self.plan_branch, malformed, short_paths),
            plan_branch=self.plan_branch,
            plan_file=self.plan_file,
            failure_reason=plan_scope_guard.PLAN_TOUCH_SET_MALFORMED,
            malformed_touch_set=plan_scope_guard._malformed_touch_set_payload(malformed, short_paths),
        )


class _ChildPlanStage(_ChildPlanSteps, PlanStage):
    pass


def run_plan_stage(context: FlowContext) -> StageResult:
    start_time = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    context.log("Starting Stage 2: Plan Generation")
    _clear_downstream_stage_results(context)

    if not context.intent_branch:
        err = "Cannot run Plan stage without an active intent_branch in FlowContext."
        context.log(err)
        return StageResult(stage=FlowStage.PLAN, status=StageStatus.FAILED, start_time=start_time, error=err)

    intent_prefix = context.intent_branch.removesuffix("/_").rstrip("/")
    stage_type = _ChildPlanStage if is_child_plan_branch(intent_prefix) else PlanStage
    stage = stage_type(context, start_time, intent_prefix, context.target_worktree)
    if (failure := stage.resolve_suffix()) is not None:
        return failure
    consulted_ids = consult_knowledge(context, context.intent_data, match="any", purpose="plan", log=logger)
    if context.dry_run:
        plan_branch = _expected_plan_branch(context, intent_prefix, int(time.time()))
        return dry_run_plan_result(context, start_time, plan_branch, consulted_ids)
    failure = stage.produce()
    if failure is not None:
        if stage.model_step_downs:
            failure.payload[STEP_DOWNS_KEY] = stage.model_step_downs
        return failure

    metrics = plan_metrics(stage.repo_dir, stage.plan_content, stage.plan_row)
    context.plan_branch = stage.plan_branch
    _track_local_branch(context, stage.plan_branch)
    if (end_failure := at_stage_boundary(context, FlowStage.PLAN, SyncBoundary.STAGE_END)) is not None:
        return end_failure
    producer = plan_fast_path._plan_producer(stage.plan_row)
    context.log(f"Stage 2 completed: {producer} produced '{stage.plan_file}' on '{stage.plan_branch}'.")
    payload = plan_stage_payload(context, stage.plan_branch, stage.plan_file, metrics, consulted_ids)
    if stage.model_step_downs:
        payload[STEP_DOWNS_KEY] = stage.model_step_downs
    if stage.scope_widening:
        payload["scope_widening"] = stage.scope_widening
    return stage_success(context, FlowStage.PLAN, "plan", start_time, payload)
