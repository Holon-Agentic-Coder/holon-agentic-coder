from __future__ import annotations

import os
import subprocess

from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.host_remote import HostRemoteError, _origin_branch_tip
from sandbox_executor.git import run_git
from sandbox_executor.plan_paths import bare_branch, split_plan_branch

# why: a replace reference or a graft can make a change look like content of the plan or the target branch
_UNREPLACED = ("--no-replace-objects", "-c", "advice.graftFileDeprecated=false")


def _run_unforged_git(repo_dir: str, args: list[str], check: bool = True) -> subprocess.CompletedProcess[str]:
    ungrafted = {**os.environ, "GIT_GRAFT_FILE": os.devnull}
    return run_git([*_UNREPLACED, *args], cwd=repo_dir, check=check, env=ungrafted)


def _fetch_missing_commit(repo_dir: str, branch: str, commit: str) -> None:
    present = ["cat-file", "-e", f"{commit}^{{commit}}"]
    if run_git(present, cwd=repo_dir, check=False).returncode == 0:
        return
    fetched = run_git(["fetch", "--no-tags", "--", "origin", commit], cwd=repo_dir, check=False, timeout=300)
    if fetched.returncode != 0 or run_git(present, cwd=repo_dir, check=False).returncode != 0:
        detail = (
            f"commit {commit} of '{branch}' cannot be fetched, so the changed files were not compared with it; "
            f"resume from calibrate once origin serves it: {(fetched.stderr or '').strip()}"
        )
        raise HostRemoteError("fetch", branch, "origin", detail)


def _target_tip(context: FlowContext) -> str | None:
    repo_dir = context.target_worktree
    target_branch = str((context.intent_data or {}).get("target_branch") or "main")
    try:
        # why: local and remote-tracking refs are agent-writable, so the target is the tip origin itself reports
        tip = _origin_branch_tip(repo_dir, target_branch, context.log)
    except HostRemoteError as exc:
        context.log(f"The target branch '{target_branch}' cannot be read on origin: {exc}")
        return None
    if not tip:
        context.log(f"Origin has no target branch '{target_branch}'")
        return None
    _fetch_missing_commit(repo_dir, target_branch, tip)
    return tip


def _merge_bases(repo_dir: str, one: str, other: str) -> list[str]:
    found = _run_unforged_git(repo_dir, ["merge-base", "--all", one, other], check=False)
    return found.stdout.split() if found.returncode == 0 else []


def _target_merge_bases(context: FlowContext, head_ref: str) -> list[str]:
    tip = _target_tip(context)
    bases = _merge_bases(context.target_worktree, head_ref, tip) if tip else []
    if tip and not bases:
        context.log(f"No merge base of {head_ref} and the target branch '{context.target_branch}'")
    return bases


def _is_split(context: FlowContext, plan_branch: str) -> bool:
    if "/" in split_plan_branch(plan_branch)[0]:
        return True
    # why: only the host publishes branches below a plan, so an agent cannot make its flow look split
    plan = bare_branch(plan_branch)
    parts = (f"{plan}/P-*", f"{plan}--*")
    return any(_origin_branch_tip(context.target_worktree, part, context.log) for part in parts)


def _fork_from_target(context: FlowContext, head_ref: str) -> str | None:
    repo_dir, tip = context.target_worktree, _target_tip(context)
    bases = _merge_bases(repo_dir, head_ref, tip) if tip else []
    if not bases:
        return None
    if len(bases) > 1:
        shared = _run_unforged_git(repo_dir, ["merge-base", "--octopus", *bases], check=False).stdout.strip()
        return shared or bases[0]
    # why: a merge of the target is part of the flow, so the base is where the flow left the target and not that merge
    own = _run_unforged_git(repo_dir, ["rev-list", "--first-parent", head_ref, "--not", str(tip), "--"]).stdout.split()
    start = [f"{own[-1]}^1"] if own else [head_ref]
    forked = _run_unforged_git(repo_dir, ["rev-parse", "--verify", "--quiet", *start], check=False).stdout.strip()
    return forked or bases[0]


def _published_base(context: FlowContext, plan_branch: str | None, head_ref: str) -> str | None:
    target_base = _fork_from_target(context, head_ref)
    if not plan_branch or (target_base and not _is_split(context, plan_branch)):
        return target_base
    return _published_plan_base(context, plan_branch, target_base)


def _published_plan_base(context: FlowContext, plan_branch: str, target_base: str | None) -> str | None:
    repo_dir = context.target_worktree
    try:
        # why: an agent can move the local plan branch past its own change, which would leave an empty diff
        tip = _origin_branch_tip(repo_dir, plan_branch, context.log)
    except HostRemoteError as exc:
        context.log(f"Stage 5: the target branch is the base, '{plan_branch}' cannot be read on origin: {exc}")
    else:
        if tip:
            _fetch_missing_commit(repo_dir, plan_branch, tip)
            return tip
        context.log(f"Stage 5: origin has no plan branch '{plan_branch}', so the target branch is the base")
    return target_base
