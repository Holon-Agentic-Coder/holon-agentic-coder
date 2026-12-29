from __future__ import annotations

from collections.abc import Iterable
from dataclasses import replace
from typing import Any

from sandbox_executor.acceptance_contract import evaluated_record
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.criterion_evidence import AskedIssueState
from sandbox_executor.plan_paths import bare_branch
from sandbox_executor.split_part import split_part_of

JUDGED_AT_ROOT_KEY = "judged_at_root"
SPLIT_PART_KEY = "split_part"


def part_reviewed_on(context: FlowContext, base_branch: str | None) -> str:
    part = split_part_of(context.target_worktree, context.intent_data)
    # why: only a pull request into the plan branch that made the split is followed by one that judges every criterion
    return part.slug if part is not None and bare_branch(base_branch or "") == part.plan_branch else ""


def asked_on(context: FlowContext, issue_state: AskedIssueState, base_branch: str | None) -> AskedIssueState:
    part = part_reviewed_on(context, base_branch)
    if not part:
        return issue_state
    return replace(issue_state, boxes=(), split_part=part, judged_at_root=tuple(issue_state.criteria))


def evaluated_asked_record(
    record: dict[str, Any], issue_state: AskedIssueState, head_sha: str, unmet: Iterable[tuple[str, str]]
) -> dict[str, Any]:
    evaluated = evaluated_record(record, head_sha, unmet)
    if not issue_state.split_part:
        return evaluated
    return {**evaluated, SPLIT_PART_KEY: issue_state.split_part, JUDGED_AT_ROOT_KEY: list(issue_state.judged_at_root)}


def met_note(record: dict[str, Any] | None, head_sha: str | None) -> str:
    part = (record or {}).get(SPLIT_PART_KEY)
    if record is None or not part:
        return f"[Review Loop] Acceptance check: every asked criterion is met at {head_sha}."
    left = record[JUDGED_AT_ROOT_KEY]
    return (
        f"[Review Loop] Acceptance check: no criterion of the card is asked of part '{part}' at {head_sha}; "
        f"{len(left)} judged at the root: {'; '.join(left)}"
    )
