from __future__ import annotations

import os
import subprocess

from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.host_remote import HostRemoteError, _origin_branch_tip
from sandbox_executor.git import run_git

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


def _target_merge_bases(context: FlowContext, head_ref: str) -> list[str]:
    repo_dir = context.target_worktree
    target_branch = str((context.intent_data or {}).get("target_branch") or "main")
    try:
        # why: local and remote-tracking refs are agent-writable, so the target is the tip origin itself reports
        tip = _origin_branch_tip(repo_dir, target_branch, context.log)
    except HostRemoteError as exc:
        context.log(f"Stage 5: the target branch '{target_branch}' cannot be read on origin: {exc}")
        return []
    if not tip:
        context.log(f"Stage 5: origin has no target branch '{target_branch}'")
        return []
    _fetch_missing_commit(repo_dir, target_branch, tip)
    found = _run_unforged_git(repo_dir, ["merge-base", "--all", head_ref, tip], check=False)
    bases = found.stdout.split() if found.returncode == 0 else []
    if not bases:
        context.log(f"Stage 5: no merge base of the head and the target branch '{target_branch}'")
    return bases


def _published_plan_base(context: FlowContext, plan_branch: str, head_ref: str) -> str | None:
    repo_dir = context.target_worktree
    try:
        # why: an agent can move the local plan branch past its own change, which would leave an empty diff
        tip = _origin_branch_tip(repo_dir, plan_branch, context.log)
    except HostRemoteError as exc:
        context.log(f"Stage 5: compared with the local plan branch, '{plan_branch}' cannot be read on origin: {exc}")
        return None
    if tip:
        _fetch_missing_commit(repo_dir, plan_branch, tip)
        return tip
    context.log(f"Stage 5: origin has no plan branch '{plan_branch}', so the target branch is the base")
    return next(iter(_target_merge_bases(context, head_ref)), None)
