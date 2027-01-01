from __future__ import annotations

import os
from typing import Protocol

from sandbox_executor.calibration_predicted import plans_row_revision
from sandbox_executor.flow.checkpoint import load_checkpoint
from sandbox_executor.flow.checkpoint_discovery import get_default_checkpoint_path
from sandbox_executor.flow.context import FlowContext, FlowStage, StageResult
from sandbox_executor.flow.dispatch import _stage_failure
from sandbox_executor.flow.execution_recovery import _candidate_execution_branches
from sandbox_executor.flow.git_refs import (
    LOCAL_HEAD_REF_PREFIX,
    ORIGIN_REF_PREFIX,
    _branch_prefix_refspec,
    _checked_out_branch,
    _fetch_refspecs_error,
    _is_ancestor_commit,
    _list_child_branches,
)
from sandbox_executor.flow.host_remote import HostRemoteError, push_commit, remote_error
from sandbox_executor.flow.partial_head import _execution_seq
from sandbox_executor.flow.plan_branch_publication import _unpublished_code
from sandbox_executor.flow.stage5_base import _run_unforged_git
from sandbox_executor.flow.stages.plan_amend_refusal import _predating_plan_branches
from sandbox_executor.flow.stages.plan_resume import _missing_reason, record_plan_branch
from sandbox_executor.git import run_git
from sandbox_executor.ledger import build_plan_id, read_merged_rows_at_ref
from sandbox_executor.plan_paths import (
    bare_branch,
    is_child_plan_branch,
    is_row_of_plan,
    plan_file_for_branch,
    split_plan_branch,
)
from sandbox_executor.ref_names import to_branch_ref


def _expected_plan_branch(context: FlowContext, intent_prefix: str, epoch: int) -> str:
    if is_child_plan_branch(intent_prefix):
        return to_branch_ref(intent_prefix)
    return to_branch_ref(f"{intent_prefix}/{build_plan_id(epoch, intent_prefix, context.agent, context.model)}")


def _plans_owner_of(intent_branch: str) -> str:
    # why: the plan file of a new-form child lies in its parent's directory, next to those of its siblings
    return split_plan_branch(intent_branch)[0] if is_child_plan_branch(intent_branch) else intent_branch


def _highest_plan_revision(repo_dir: str, branch: str, ref: str) -> int:
    rows = read_merged_rows_at_ref(repo_dir, ref, "plans.jsonl")
    return max((plans_row_revision(row) for row in rows if is_row_of_plan(row, branch)), default=0)


def _holds_unpublished_plan(repo_dir: str, branch: str) -> bool:
    local_ref = f"{LOCAL_HEAD_REF_PREFIX}{branch}"
    published = _highest_plan_revision(repo_dir, branch, f"{ORIGIN_REF_PREFIX}{branch}")
    # why: a failed attempt also leaves commits here, and only a higher revision tells its text from a finished plan
    return _highest_plan_revision(repo_dir, branch, local_ref) > published and not _missing_reason(
        repo_dir, branch, local_ref
    )


def _supersede_earlier_executions(context: FlowContext, plan_prefix: str, continued: str = "") -> None:
    on_origin = _list_child_branches(context.target_worktree, plan_prefix, "E")
    executions = _candidate_execution_branches(context, plan_prefix, on_origin)
    if context.amendment_superseded_execution:
        executions.add(context.amendment_superseded_execution)
    # why: an amendment applied in place continues its recorded execution branch, which nothing supersedes
    executions.discard(continued)
    if executions:
        context.amendment_superseded_execution = max(executions, key=_execution_seq)


def _publish_child_plan(context: FlowContext, branch: str, continued: str = "") -> str | None:
    repo_dir, local_ref = context.target_worktree, f"{LOCAL_HEAD_REF_PREFIX}{branch}"
    if not _is_ancestor_commit(repo_dir, f"{ORIGIN_REF_PREFIX}{branch}", local_ref):
        return (
            f"the local head of '{branch}' holds an unpublished plan but has diverged from origin; refusing "
            "to publish it. Delete the local branch to continue from origin"
        )
    if is_child_plan_branch(branch):
        local = _run_unforged_git(repo_dir, ["rev-parse", "--verify", f"{local_ref}^{{commit}}"]).stdout.strip()
        try:
            _tip, code = _unpublished_code(context, branch, local)
        except HostRemoteError as exc:
            context.log(f"Stage 2: refusing to publish '{branch}': {exc}")
            return str(exc)
        if code:
            reason = f"the unpublished commits of '{branch}' change code, refusing to publish it: {', '.join(code)}"
            context.log(f"Stage 2: {reason}")
            return reason
    # why: a re-plan keeps the branch, so an execution of the earlier revision would look like one of this plan
    _supersede_earlier_executions(context, bare_branch(branch), continued)
    record_error = record_plan_branch(context, branch)
    if record_error is not None:
        return record_error
    return remote_error(push_commit, repo_dir, local_ref, branch)


def _restore_interrupted_plan_file(repo_dir: str, branch: str) -> None:
    # why: a planner killed during a re-plan leaves the earlier plan deleted, and no role starts on a dirty worktree
    if _checked_out_branch(repo_dir) == branch:
        restore = ["restore", "--source=HEAD", "--staged", "--worktree", "--", plan_file_for_branch(branch)]
        run_git(restore, cwd=repo_dir, check=False)


def _carry_superseded_execution(child: FlowContext, intent_branch: str) -> None:
    path = get_default_checkpoint_path(child.target_worktree, bare_branch(intent_branch))
    if os.path.exists(path):
        child.amendment_superseded_execution = load_checkpoint(path).context.amendment_superseded_execution


class _ChildPlanHost(Protocol):
    context: FlowContext
    start_time: str
    intent_prefix: str
    repo_dir: str
    plan_branch: str
    published_revision: int

    @property
    def no_plan_error(self) -> str: ...
    @property
    def child_branch(self) -> str: ...
    @property
    def continued_execution(self) -> str: ...


class _ChildPlanSteps:
    published_revision = 0

    @property
    def child_branch(self: _ChildPlanHost) -> str:
        return to_branch_ref(self.intent_prefix)

    @property
    def continued_execution(self) -> str:
        return ""

    def snapshot_existing_plans(self: _ChildPlanHost) -> StageResult | None:
        fetch_error = _fetch_refspecs_error(self.repo_dir, [_branch_prefix_refspec(self.intent_prefix)])
        if fetch_error is not None:
            message = f"Plan stage failed: could not fetch '{self.child_branch}' before planning it: {fetch_error}"
            return _stage_failure(self.context, FlowStage.PLAN, self.start_time, message)
        _restore_interrupted_plan_file(self.repo_dir, self.child_branch)
        origin_ref = f"{ORIGIN_REF_PREFIX}{self.child_branch}"
        self.published_revision = _highest_plan_revision(self.repo_dir, self.child_branch, origin_ref)
        return None

    def adopt_existing(self: _ChildPlanHost) -> StageResult | None:
        context, branch = self.context, self.child_branch
        if str(context.intent_data.get("replan_feedback") or "").strip():
            return None
        unpublished = _holds_unpublished_plan(self.repo_dir, branch)
        adopted_ref = f"{LOCAL_HEAD_REF_PREFIX if unpublished else ORIGIN_REF_PREFIX}{branch}"
        if _predating_plan_branches(context, [(branch, adopted_ref)]):
            return None
        if unpublished:
            if (error := _publish_child_plan(context, branch, self.continued_execution)) is not None:
                return _stage_failure(context, FlowStage.PLAN, self.start_time, f"Plan stage failed: {error}")
            context.log(f"Stage 2: published and adopted the unpublished plan on '{branch}'.")
            self.plan_branch = branch
            return None
        missing = _missing_reason(self.repo_dir, branch, f"{ORIGIN_REF_PREFIX}{branch}")
        if missing:
            context.log(f"Stage 2: no complete plan on sub-intent branch '{branch}' ({missing}); planning as usual.")
            return None
        context.log(f"Stage 2: adopting the plan on sub-intent branch '{branch}'.")
        self.plan_branch = branch
        return None

    def publish_planned(self: _ChildPlanHost, exit_code: int) -> StageResult | None:
        repo_dir, branch = self.repo_dir, self.child_branch
        if exit_code != 0:
            # why: this branch is the sub-intent's live plan, so a failed attempt's partial text must not reach it
            _restore_interrupted_plan_file(repo_dir, branch)
            return None
        if not _holds_unpublished_plan(repo_dir, branch):
            return None
        if (error := _publish_child_plan(self.context, branch, self.continued_execution)) is None:
            return None
        return _stage_failure(self.context, FlowStage.PLAN, self.start_time, f"Plan stage failed: {error}")

    def adopt_plan_branch(self: _ChildPlanHost) -> StageResult | None:
        origin_ref = f"{ORIGIN_REF_PREFIX}{self.child_branch}"
        if _highest_plan_revision(self.repo_dir, self.child_branch, origin_ref) <= self.published_revision:
            return _stage_failure(self.context, FlowStage.PLAN, self.start_time, self.no_plan_error)
        self.plan_branch = self.child_branch
        return None
