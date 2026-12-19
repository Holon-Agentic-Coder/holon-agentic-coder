from __future__ import annotations

from sandbox_executor.flow.context import FlowContext
from sandbox_executor.redaction import redact_agent_secrets

_LEDGER_COMMIT_FAILURE = "could not commit the flow's own pending ledger rows before the target sync: "


def _is_own_execution_branch(context: FlowContext, branch: str) -> bool:
    if branch == context.execution_branch:
        return True
    plan_branch = context.plan_branch or ""
    if not plan_branch.endswith("/_"):
        return False
    return branch.startswith(f"{plan_branch.removesuffix('/_')}/E-") and branch.endswith("/_")


def _commit_own_pending_ledger_rows(context: FlowContext) -> str | None:
    # why: container entrypoints import the sync hooks and must not load the host review package
    from sandbox_executor.flow.review.ledger_commit import (
        _checked_out_branch,
        _commit_ledger_rows,
        _ledger_commit_message,
        _pending_ledger_paths,
    )

    worktree = context.target_worktree
    branch = _checked_out_branch(worktree)
    if not branch or not _is_own_execution_branch(context, branch):
        return None
    pending = _pending_ledger_paths(worktree)
    if not pending:
        return None
    try:
        commit = _commit_ledger_rows(worktree, branch, _ledger_commit_message(0, "before target sync"), context.log)
    except RuntimeError as exc:
        return _LEDGER_COMMIT_FAILURE + " ".join(redact_agent_secrets(str(exc)).split())
    if commit is not None:
        paths = ", ".join(pending)
        context.log(
            f"[Target Sync] committed the flow's own pending ledger rows on {branch} ({commit.sha[:12]}): {paths}"
        )
    return None
