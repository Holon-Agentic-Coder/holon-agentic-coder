from __future__ import annotations

from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.host_remote import new_local_child_branches


def _local_executions_before_dispatch(context: FlowContext, plan_prefix: str, existing: set[str]) -> set[str]:
    # why: a failed run's rowless local branch is not this dispatch's execution and must not halt its verification
    predates = set(new_local_child_branches(context.target_worktree, plan_prefix, "E", existing))
    for branch in sorted(predates):
        context.log(
            f"Stage 3: execution branch '{branch}' predates this dispatch; it is not the execution being verified."
        )
    return predates


def _log_adopted_execution(context: FlowContext, exec_id: str) -> None:
    checkpoint_branch = context.execution_branch
    checkpoint_id = checkpoint_branch.removesuffix("/_").rsplit("/", 1)[-1] if checkpoint_branch else None
    if checkpoint_id and checkpoint_id != exec_id:
        context.log(
            f"Stage 3: verifying execution {exec_id} that the executor ran, not the checkpoint's {checkpoint_id}."
        )
    else:
        context.log(f"Stage 3: verifying execution {exec_id}.")
