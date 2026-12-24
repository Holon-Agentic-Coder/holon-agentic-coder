from __future__ import annotations

import dataclasses
from typing import Any

from sandbox_executor.flow.git_refs import _append_ledger_row, _parse_ledger_revision, _resolve_branch_ref
from sandbox_executor.flow.review.loop_runtime import _LoopRuntime
from sandbox_executor.flow.review.out_of_touch_set_widening import _unpublished_local_tip_refusal
from sandbox_executor.git import run_git
from sandbox_executor.ledger import read_merged_rows_at_ref
from sandbox_executor.ledger.plan_revisions import next_plan_revision
from sandbox_executor.touch_set import TouchSet


@dataclasses.dataclass(frozen=True)
class _PlanCorrectionFacts:
    rows: list[dict[str, Any]]
    effective: TouchSet | None
    next_revision: int = 0


def _effective_touch_set_at(rt: _LoopRuntime, head_sha: str) -> TouchSet | None:
    # why: lazy import keeps entrypoint.review_loop from loading flow.stages at import time.
    from sandbox_executor.flow.stages.touch_set_guard import _resolve_effective_touch_set

    return _resolve_effective_touch_set(rt.context, head_ref=head_sha or None)


def _plan_correction_facts(rt: _LoopRuntime, head_sha: str) -> _PlanCorrectionFacts:
    # why: lazy import keeps entrypoint.review_loop from loading flow.stages at import time.
    from sandbox_executor.flow.stages.touch_set_guard import _effective_plan_branch, _is_replan_row_for_plan

    repo_dir, plan_branch = rt.context.target_worktree, _effective_plan_branch(rt.context)
    exec_branch = str(rt.context.execution_branch or "")
    ledger_ref = _resolve_branch_ref(repo_dir, exec_branch) if exec_branch and plan_branch else None
    if not ledger_ref or not plan_branch:
        return _PlanCorrectionFacts([], _effective_touch_set_at(rt, head_sha))
    rows = [
        row
        for row in read_merged_rows_at_ref(repo_dir, ledger_ref, "plans.jsonl")
        if _is_replan_row_for_plan(row, plan_branch)
    ]
    next_revision = next_plan_revision(repo_dir, plan_branch, exec_branch)
    return _PlanCorrectionFacts(rows, _effective_touch_set_at(rt, head_sha), next_revision)


def _numbered_correction_row(row: dict[str, Any], next_revision: int) -> dict[str, Any]:
    return {**row, "ledger_revision": max(_parse_ledger_revision(row), next_revision)}


def _push_correction_row(rt: _LoopRuntime, exec_branch: str, row: dict[str, Any], finding_ids: str) -> str | None:
    if unpublished := _unpublished_local_tip_refusal(rt.context, exec_branch):
        return unpublished
    message = f"review: widen touch set for {finding_ids}"
    error = _append_ledger_row(rt.context, exec_branch, "plans.jsonl", row, message)
    return f"recording the plans correction row failed: {error}" if error else None


def _pushed_execution_head(rt: _LoopRuntime, exec_branch: str) -> str:
    ref = _resolve_branch_ref(rt.context.target_worktree, exec_branch) or exec_branch
    res = run_git(["rev-parse", "--verify", f"{ref}^{{commit}}"], cwd=rt.context.target_worktree, check=False)
    return res.stdout.strip() if res.returncode == 0 and isinstance(res.stdout, str) else ""
