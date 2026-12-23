from __future__ import annotations

import argparse
import functools
import os
import sys

from sandbox_executor import cli, git_flow, git_flow_worktrees
from sandbox_executor.cli.commands._host_publish import push_checked_out_branch, slug_of_branch
from sandbox_executor.cli.commands._role import prepare_role_execution
from sandbox_executor.cli.options import add_role_options
from sandbox_executor.entrypoint.executor import OVER_BUDGET_EXIT_CODE
from sandbox_executor.ledger import read_merged_rows_at_ref
from sandbox_executor.ref_names import from_branch_ref

ORDER = 30


def register(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    parser = subparsers.add_parser("execute", help="Run Sandbox Executor to execute code changes for a plan.")
    parser.add_argument("plan_branch", help="Target plan branch name")
    add_role_options(parser)
    parser.set_defaults(_run=run)


def execution_worktree(plan_branch: str, target_worktree: str | None) -> str:
    shared_ref_worktree = target_worktree or os.getcwd()
    git_flow_worktrees.fetch_origin_branch(shared_ref_worktree, plan_branch)
    git_flow_worktrees.fetch_origin_branch(shared_ref_worktree, target_branch(shared_ref_worktree, plan_branch))
    if git_flow.is_default_branch_worktree(
        shared_ref_worktree, git_flow.repository_default_branch(shared_ref_worktree)
    ):
        intent_slug = _recorded_intent_value(
            shared_ref_worktree, plan_branch, field="slug", fallback=slug_of_branch(plan_branch)
        )
        return git_flow_worktrees.ensure_flow_worktree_off_default(shared_ref_worktree, intent_slug, None)
    return shared_ref_worktree


def _recorded_intent_value(worktree: str, plan_branch: str, *, field: str, fallback: str) -> str:
    intent = plan_branch.split("/", 1)[0]
    rows = read_merged_rows_at_ref(worktree, f"origin/{plan_branch}", "intents.jsonl")
    recorded = next((row for row in reversed(rows) if from_branch_ref(str(row.get("branch") or "")) == intent), {})
    return str(recorded.get(field) or fallback)


target_branch = functools.partial(_recorded_intent_value, field="target_branch", fallback="main")


def _push_branch_preserving_failure_exit(worktree: str, dispatch_exit_code: int) -> int:
    try:
        push_checked_out_branch(worktree)
    except RuntimeError as exc:
        # why: after a failed dispatch there may be no branch to push; a push error must not bury the run's exit code
        if dispatch_exit_code == 0:
            print(f"Error: {cli.redact_cli_error(exc)}", file=sys.stderr)
            return 1
    return dispatch_exit_code


def run(args: argparse.Namespace) -> int | None:
    common_kwargs = prepare_role_execution(args)
    if common_kwargs is None:
        return None
    try:
        common_kwargs["target_worktree"] = execution_worktree(args.plan_branch, common_kwargs.get("target_worktree"))
    except (RuntimeError, ValueError) as exc:
        print(f"Error: {cli.redact_cli_error(exc)}", file=sys.stderr)
        sys.exit(1)
    exit_code = cli.dispatch_role_agent(
        "executor",
        args.agent,
        args.model,
        [args.plan_branch, args.agent, args.model],
        **common_kwargs,
    )
    exit_code = _push_branch_preserving_failure_exit(common_kwargs["target_worktree"], exit_code)
    if exit_code == OVER_BUDGET_EXIT_CODE:
        print(
            f"Error: plan {args.plan_branch} is over its entropy budget and was not executed (exit code "
            f"{exit_code}); its execution branch records the over_budget row. Re-plan it within the budget, or "
            "add an explicit sub-intent list.",
            file=sys.stderr,
        )
    sys.exit(exit_code)
    return None
