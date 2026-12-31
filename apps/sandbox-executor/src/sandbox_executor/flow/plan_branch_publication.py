from __future__ import annotations

import functools

from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.host_remote import HostRemoteError, _origin_branch_tip
from sandbox_executor.flow.merge_git import git_out
from sandbox_executor.flow.stage5_base import _fetch_missing_commit, _merge_bases, _run_unforged_git, _target_tip
from sandbox_executor.git import run_git
from sandbox_executor.merge_commit_guard import MergeGuardError, settle_leftover_merge
from sandbox_executor.touch_set import code_paths


def _own_code(repo_dir: str, commit: str, target_tip: str) -> set[tuple[str, str]]:
    bases = _merge_bases(repo_dir, commit, target_tip)
    if not bases:
        detail = f"commit {commit} of the plan branch has no common commit with the target branch"
        raise HostRemoteError("comparison", "the plan branch", "origin", detail)
    own: set[tuple[str, str]] = set()
    for base in bases:
        args = ["diff-tree", "-r", "--raw", "--no-abbrev", "--no-renames", "-z", base, commit, "--"]
        fields = _run_unforged_git(repo_dir, args).stdout.split("\0")
        own |= {(path, change) for change, path in zip(fields[::2], fields[1::2], strict=False) if code_paths([path])}
    return own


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
    unpublished = ["rev-list", local, "--not", target_tip, *([tip] if tip else []), "--"]
    changed: set[str] = set()
    # why: a change taken back later still hides itself, because its commit becomes the merge base of the execution
    for commit in _run_unforged_git(repo_dir, unpublished).stdout.split():
        published = _merge_bases(repo_dir, commit, tip)[:1] if tip else []
        known = {change for plan in published for change in _own_code(repo_dir, plan, target_tip)}
        changed |= {path for path, _change in _own_code(repo_dir, commit, target_tip) ^ known}
    return tip, sorted(changed)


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
