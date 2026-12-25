from __future__ import annotations

import os
import re

from sandbox_executor.flow.context import FlowContext
from sandbox_executor.git import run_git
from sandbox_executor.plan_ledger_agent_edit import range_plan_ledger_refusal
from sandbox_executor.plan_paths import HISTORICAL_PLANS_VIOLATION, historical_plan_refusal
from sandbox_executor.review_target import ReviewTarget

_OBJECT_ID = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})\Z")


def _is_checkable_range(context: FlowContext, base_sha: str, head_sha: str) -> bool:
    if not (_OBJECT_ID.match(base_sha) and _OBJECT_ID.match(head_sha)):
        return False
    repo_dir = context.target_worktree
    return bool(repo_dir) and os.path.exists(os.path.join(repo_dir, ".git"))


def _resolver_historical_plan_refusal(
    context: FlowContext, target: ReviewTarget, base_sha: str, head_sha: str
) -> str | None:
    if not _is_checkable_range(context, base_sha, head_sha):
        return None
    res = run_git(["diff", "--name-only", base_sha, head_sha, "--"], cwd=context.target_worktree, check=False)
    if res.returncode != 0 or not isinstance(res.stdout, str):
        return f"{HISTORICAL_PLANS_VIOLATION}: could not list files changed since {base_sha[:12]}"
    branch = (
        target.head_branch
        or context.execution_branch
        or context.plan_branch
        or str((context.intent_data or {}).get("branch") or "")
    )
    return historical_plan_refusal(res.stdout.splitlines(), branch)


def _resolver_commit_refusal(context: FlowContext, target: ReviewTarget, base_sha: str, head_sha: str) -> str | None:
    historical = _resolver_historical_plan_refusal(context, target, base_sha, head_sha)
    if historical is not None or not _is_checkable_range(context, base_sha, head_sha):
        return historical
    return range_plan_ledger_refusal(context.target_worktree, base_sha, head_sha)
