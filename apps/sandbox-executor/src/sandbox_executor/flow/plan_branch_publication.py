from __future__ import annotations

import functools

from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.git_refs import _has_origin_remote
from sandbox_executor.flow.host_flow_records import (
    _automatic_merge,
    _HostRecord,
    _HostRecordError,
    _merge_records_of,
    _run_unforged_git,
    _scratch_repository,
    _stored_parents,
)
from sandbox_executor.flow.host_remote import HostRemoteError, _origin_branch_tip, push_commit
from sandbox_executor.flow.merge_git import git_out
from sandbox_executor.flow.stage5_base import _fetch_missing_commit, _target_tip
from sandbox_executor.flow.target_sync_branch import _rev_sha
from sandbox_executor.git import run_git
from sandbox_executor.merge_commit_guard import MergeGuardError, settle_leftover_merge
from sandbox_executor.touch_set import code_paths


def _commit_code_paths(scratch: str, commit: str) -> set[str]:
    args = ["diff-tree", "--root", "-m", "-r", "--no-commit-id", "--name-only", "--no-renames", "-z", commit, "--"]
    listed = _run_unforged_git(scratch, args).stdout
    return set(code_paths([path for path in listed.split("\0") if path]))


def _merge_differing_code(scratch: str, commit: str, parents: list[str], attributes_of: str | None = None) -> set[str]:
    merged = _automatic_merge(scratch, parents, attributes_of)
    # why: without an automatic merge result nothing proves the merge carried no code of its own
    if merged is None:
        return _commit_code_paths(scratch, commit)
    auto_tree, conflicted = merged
    args = ["diff-tree", "-r", "--no-commit-id", "--name-only", "--no-renames", "-z", auto_tree, commit, "--"]
    listed = _run_unforged_git(scratch, args).stdout
    paths = [path for path in listed.split("\0") if path]
    return set(code_paths([*paths, *conflicted]))


def _unresolved_merge_code(
    scratch: str, branch: str, commit: str, parents: list[str], unpublished: dict[str, _HostRecord]
) -> set[str]:
    differing = _merge_differing_code(scratch, commit, parents)
    # why: a target branch can merge files with custom attributes, while unpublished commits could forge attributes
    if differing and parents[1] not in unpublished:
        differing &= _merge_differing_code(scratch, commit, parents, parents[1])
    if not differing:
        return differing
    try:
        resolved = unpublished[commit].read()
    except _HostRecordError as exc:
        raise HostRemoteError("comparison", branch, "origin", str(exc)) from exc
    return differing - set(resolved) if resolved else differing


def _unpublished_code(context: FlowContext, branch: str, local: str) -> tuple[str | None, list[str]]:
    repo_dir = context.target_worktree
    tip = _origin_branch_tip(repo_dir, branch, context.log)
    if tip:
        _fetch_missing_commit(repo_dir, branch, tip)
    if tip == local:
        return tip, []
    target_tip = _target_tip(context)
    if not target_tip:
        detail = "it cannot be read, so the unpublished commits of the plan branch cannot be compared with it"
        raise HostRemoteError("comparison", context.target_branch, "origin", detail)
    revisions = [local, "--not", target_tip, *([tip] if tip else [])]
    records = _merge_records_of(repo_dir, revisions)
    if not records:
        return tip, []
    changed: set[str] = set()
    # why: each commit is judged by its own change so a later revert or clean merge never hides unauthorized code
    with _scratch_repository(repo_dir) as scratch:
        for commit in records:
            parents = _stored_parents(scratch, commit)
            if len(parents) == 2:
                changed |= _unresolved_merge_code(scratch, branch, commit, parents, records)
            else:
                changed |= _commit_code_paths(scratch, commit)
    return tip, sorted(changed)


def _is_unforged_ancestor(repo_dir: str, ancestor: str, descendant: str) -> bool:
    return (
        _run_unforged_git(repo_dir, ["merge-base", "--is-ancestor", ancestor, descendant], check=False).returncode == 0
    )


def _unpublished_plan_target_merge_head(context: FlowContext, branch: str) -> str | None:
    repo_dir = context.target_worktree
    if not _has_origin_remote(repo_dir):
        return None
    local = _rev_sha(repo_dir, f"refs/heads/{branch}")
    if not local or local == _rev_sha(repo_dir, f"refs/remotes/origin/{branch}"):
        return None
    tip = _origin_branch_tip(repo_dir, branch, context.log)
    if tip:
        _fetch_missing_commit(repo_dir, branch, tip)
    if tip == local or (tip and not _is_unforged_ancestor(repo_dir, tip, local)):
        return None
    target_tip = _target_tip(context)
    if not target_tip:
        detail = "it cannot be read, so the unpublished commits of the plan branch cannot be compared with it"
        raise HostRemoteError("comparison", context.target_branch, "origin", detail)
    revisions = [local, "--not", target_tip, *([tip] if tip else [])]
    listed = _run_unforged_git(repo_dir, ["rev-list", "--merges", "--format=%P", *revisions, "--"]).stdout.splitlines()
    for parent_line in listed[1::2]:
        parents = parent_line.split()
        if len(parents) == 2 and _is_unforged_ancestor(repo_dir, parents[1], target_tip):
            return local
    return None


def _publish_unpublished_plan_merge(context: FlowContext, branch: str) -> str | None:
    try:
        head = _unpublished_plan_target_merge_head(context, branch)
    except HostRemoteError as exc:
        return str(exc)
    if head is None:
        return None
    try:
        push_commit(context.target_worktree, head, branch, log=context.log)
    except HostRemoteError as exc:
        return f"push of the target sync merge commit of '{branch}' to origin failed: {exc}"
    return None


def _leave_out_unpublished_code(context: FlowContext, branch: str) -> str | None:
    repo_dir = context.target_worktree
    git = functools.partial(run_git, cwd=repo_dir, check=False)
    try:
        # why: settling would drop staged changes, and setting the branch back could clean the worktree unsettled
        if git_out(repo_dir, "status", "--porcelain", "--untracked-files=no").strip():
            return f"plan branch '{branch}' has uncommitted tracked changes; commit them before the target sync"
        # why: settling puts the branch on the commit an agent-writable record names, so it comes before the comparison
        settle_leftover_merge(git)
        local = run_git(["rev-parse", "HEAD"], cwd=repo_dir).stdout.strip()
        tip, code = _unpublished_code(context, branch, local)
    except (HostRemoteError, MergeGuardError) as exc:
        return str(exc)
    if not code:
        return None
    if not tip:
        return f"plan branch '{branch}' is not on origin and changes code, so it is not published: {', '.join(code)}"
    # why: Stage 5 trusts origin's plan branch, so code that only the agent-writable local branch holds stays out of it
    reset = run_git(["checkout", "-q", "-B", branch, tip], cwd=repo_dir, check=False)
    if reset.returncode != 0:
        return f"could not set plan branch '{branch}' back to origin's {tip[:12]}: {(reset.stderr or '').strip()}"
    context.log(
        f"[Target Sync] set plan branch '{branch}' back from {local[:12]} to origin's {tip[:12]}: "
        f"its unpublished commits change code: {', '.join(code)}"
    )
    return None
