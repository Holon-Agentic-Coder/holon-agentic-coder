from __future__ import annotations

from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.host_remote import HostRemoteError, _origin_branch_tip
from sandbox_executor.flow.stage5_base import _fetch_missing_commit, _run_unforged_git, _target_merge_bases
from sandbox_executor.git import run_git
from sandbox_executor.touch_set import code_paths


def _code_changed_between(repo_dir: str, old: str, new: str) -> set[str]:
    args = ["diff-tree", "-r", "--name-only", "--no-renames", "-z", old, new, "--"]
    return set(code_paths([path for path in _run_unforged_git(repo_dir, args).stdout.split("\0") if path]))


def _differing_from_its_target(context: FlowContext, commit: str) -> set[str]:
    bases = _target_merge_bases(context, commit)
    if not bases:
        detail = "the unpublished commits of the plan branch cannot be compared with it"
        raise HostRemoteError("comparison", context.target_branch, "origin", detail)
    return {path for base in bases for path in _code_changed_between(context.target_worktree, base, commit)}


def _unpublished_code(context: FlowContext, tip: str | None, local: str) -> list[str]:
    if tip is None:
        return sorted(_differing_from_its_target(context, local))
    unpublished = _code_changed_between(context.target_worktree, tip, local)
    if not unpublished:
        return []
    # why: a file that is the target's own at both commits only came in with a merge of the target
    own = _differing_from_its_target(context, tip) | _differing_from_its_target(context, local)
    return sorted(unpublished & own)


def _leave_out_unpublished_code(context: FlowContext, branch: str) -> str | None:
    repo_dir = context.target_worktree
    try:
        tip = _origin_branch_tip(repo_dir, branch, context.log)
        if tip:
            _fetch_missing_commit(repo_dir, branch, tip)
        local = run_git(["rev-parse", "HEAD"], cwd=repo_dir).stdout.strip()
        code = _unpublished_code(context, tip, local)
    except HostRemoteError as exc:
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
