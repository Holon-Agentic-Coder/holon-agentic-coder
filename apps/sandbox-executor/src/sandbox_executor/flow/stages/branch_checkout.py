from __future__ import annotations

from collections.abc import Callable
from typing import Any, cast

from sandbox_executor.flow.calibrate_sync import record_starting_branch
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.git import run_git
from sandbox_executor.redaction import redact_agent_secrets
from sandbox_executor.submodule_gitfile import repair_submodule_gitfiles
from sandbox_executor.worktree_head import ReattachStatus, reattach_branch


def _checkout_execution_branch(context: FlowContext, *, run: Callable[..., Any] = run_git) -> str | None:
    record_starting_branch(context, run)
    repo_dir = context.target_worktree
    repair = repair_submodule_gitfiles(repo_dir, run=run)
    if repair.error is not None:
        return redact_agent_secrets(repair.error)
    if repair.repaired:
        context.log(f"Repaired submodule gitfile(s) before checkout: {', '.join(repair.repaired)}")
    if reattach_branch(repo_dir, cast("str", context.execution_branch), run).status is not ReattachStatus.REFUSED:
        return None
    co_res = run(["checkout", context.execution_branch], cwd=repo_dir, check=False)
    if co_res.returncode == 0:
        return None
    stderr = co_res.stderr.strip() if isinstance(co_res.stderr, str) else ""
    return redact_agent_secrets(stderr) or f"exit code {co_res.returncode}"
