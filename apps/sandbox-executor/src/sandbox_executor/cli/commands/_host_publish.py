from __future__ import annotations

import os
import re

from sandbox_executor import git_flow, git_flow_worktrees
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.git_refs import _execution_parent_plan_branch
from sandbox_executor.flow.host_remote import (
    HostRemoteError,
    _origin_branch_tip,
    _refuse_agent_plan_ledger_edit,
    fetch_base,
    push_commit,
)
from sandbox_executor.flow.stages.touch_set_guard import TOUCH_SET_VIOLATION, touch_set_violation
from sandbox_executor.git import changed_paths, run_git

_HOLON_BRANCH_PREFIX_RE = re.compile(r"I-\d+-")
_LEADING_INTENT_PREFIX_RE = re.compile(r"^I-\d+-")


def prepare_worktree(base_branch: str, target_worktree: str | None, slug: str) -> str:
    shared_ref_worktree = target_worktree or os.getcwd()
    try:
        # why: worktrees share remote-tracking refs, so this one fetch also serves the flow worktree provisioned below
        fetch_base(shared_ref_worktree, base_branch)
    except HostRemoteError as exc:
        raise RuntimeError(str(exc)) from exc
    if git_flow.is_default_branch_worktree(
        shared_ref_worktree, git_flow.repository_default_branch(shared_ref_worktree)
    ):
        return git_flow_worktrees.ensure_flow_worktree_off_default(shared_ref_worktree, slug, None)
    return shared_ref_worktree


def _refuse_unrecorded_execution_changes(worktree: str, branch: str) -> None:
    plan_branch = _execution_parent_plan_branch(branch)
    if plan_branch is None:
        return
    try:
        _refuse_agent_plan_ledger_edit(worktree, f"refs/heads/{branch}", branch)
        # why: local plan refs are agent-writable, so the diff base is the plan tip origin itself reports.
        plan_ref = _origin_branch_tip(worktree, plan_branch)
    except HostRemoteError as exc:
        raise RuntimeError(str(exc)) from exc
    if not plan_ref or not _has_commit(worktree, plan_ref):
        raise RuntimeError(f"refusing to push '{branch}': its plan branch '{plan_branch}' cannot be resolved on origin")
    context = FlowContext(
        target_worktree=worktree, plan_branch=plan_branch, execution_branch=branch, token_reduce=False
    )
    outside = touch_set_violation(context, changed_paths(worktree, plan_ref, f"refs/heads/{branch}"))
    if outside:
        raise RuntimeError(
            f"refusing to push '{branch}': {TOUCH_SET_VIOLATION}: the execution changed {len(outside)} file(s) "
            f"outside the plan's touch set: {', '.join(outside)}"
        )


def _has_commit(worktree: str, sha: str) -> bool:
    res = run_git(["cat-file", "-e", f"{sha}^{{commit}}"], cwd=worktree, check=False)
    return res.returncode == 0


def push_checked_out_branch(worktree: str) -> str:
    res = run_git(["symbolic-ref", "--short", "-q", "HEAD"], cwd=worktree, check=False)
    checked_out_branch_name = (res.stdout or "").strip() if res.returncode == 0 else ""
    if not checked_out_branch_name:
        raise RuntimeError(f"no branch is checked out in '{worktree}' to push")
    if not _HOLON_BRANCH_PREFIX_RE.match(checked_out_branch_name):
        raise RuntimeError(
            f"branch '{checked_out_branch_name}' checked out in '{worktree}' is not an I-/P-/E- branch; not pushing it"
        )
    _refuse_unrecorded_execution_changes(worktree, checked_out_branch_name)
    try:
        push_commit(worktree, f"refs/heads/{checked_out_branch_name}", checked_out_branch_name)
    except HostRemoteError as exc:
        raise RuntimeError(str(exc)) from exc
    return checked_out_branch_name


def slug_of_branch(branch: str) -> str:
    intent = branch.split("/", 1)[0]
    return _LEADING_INTENT_PREFIX_RE.sub("", intent)
