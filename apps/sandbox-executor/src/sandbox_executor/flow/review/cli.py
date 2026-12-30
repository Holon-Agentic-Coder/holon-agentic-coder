from __future__ import annotations

import json
from typing import Any, cast

from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.review.ledger_commit import _push_deferred_ledger_commits
from sandbox_executor.flow.review.loop import run_review_loop
from sandbox_executor.flow.review.records import _bounded_error_context
from sandbox_executor.flow.review.verdict import review_loop_approved, review_summary_lines


def run_review_loop_cli(args: Any, token_reduce: bool = False) -> int:
    target_worktree = getattr(args, "target_worktree", None) or getattr(args, "repo_dir", ".")
    target = getattr(args, "target", "")
    max_iterations = getattr(args, "max_iterations", 25)
    ensemble_size = getattr(args, "ensemble_size", 3)
    auto_pr = getattr(args, "auto_pr", True)
    dry_run = getattr(args, "dry_run", False)
    json_output = getattr(args, "json", False)

    context_kwargs: dict[str, Any] = {}
    # why: main() resolves --agent/--model before dispatch; other callers keep the FlowContext defaults.
    if getattr(args, "agent", None):
        context_kwargs["agent"] = args.agent
    if getattr(args, "model", None):
        context_kwargs["model"] = args.model
    context = FlowContext(
        target_worktree=cast("str", target_worktree),
        execution_branch=target,
        dry_run=dry_run,
        max_review_iterations=max_iterations,
        token_reduce=token_reduce,
        targeted_execute_tests=True,
        targeted_review_tests=True,
        **context_kwargs,
    )

    loop_res = run_review_loop(
        context=context,
        target=target,
        max_iterations=max_iterations,
        ensemble_size=ensemble_size,
        auto_pr=auto_pr,
        dry_run=dry_run,
        skip_post=getattr(args, "skip_post", False),
    )
    _push_deferred_ledger_commits(context)

    consensus = loop_res.get("consensus", {})
    approved = review_loop_approved(loop_res)

    if json_output:
        print(json.dumps(loop_res, indent=2))
    else:
        print("\n================== Holon Review Loop Summary ==================")
        print(f"  Target         : {target}")
        print(f"  Iterations     : {consensus.get('iterations', 1)} / {loop_res.get('max_iterations', max_iterations)}")
        ci = loop_res.get("ci_checks", {})
        print(
            f"  CI Checks      : {ci.get('total', 0)} total, {ci.get('passed', 0)} passed, "
            f"{ci.get('failed', 0)} failed, {ci.get('pending', 0)} pending ({ci.get('source', 'unknown')})"
        )
        for line in review_summary_lines(loop_res):
            print(line)
        print(f"  Consensus      : {consensus.get('status', 'unknown').upper()}")
        print("===============================================================\n")
        if approved:
            print(
                "[REVIEW APPROVED] Review Loop reached consensus approval; "
                "do not merge before the independent acceptance check has passed (the flow never merges to main)."
            )
            print()
        else:
            print(f"Review Loop did not reach consensus approval (status={consensus.get('status')}).")
            if loop_res.get("error"):
                print(f"Reason: {_bounded_error_context(str(loop_res['error']))}")
            print()

    return 0 if approved else 1
