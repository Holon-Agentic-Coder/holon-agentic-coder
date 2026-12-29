from __future__ import annotations

from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.criterion_evidence import AskedIssueState, read_asked_issue_state
from sandbox_executor.flow.github.forge import GitForge
from sandbox_executor.flow.issue_criteria import _NO_INTENT_MATCH_REASON, resolve_issue_number
from sandbox_executor.flow.review.split_acceptance import part_reviewed_on

_LINE_PREFIX = "[Review Loop] Acceptance criteria: "


def _held_at_the_gate_line(issue_number: int | None, state: AskedIssueState) -> str | None:
    unmatched = [
        str(box["text"]) for box in state.unasked if not box["checked"] and box["reason"] == _NO_INTENT_MATCH_REASON
    ]
    if not unmatched:
        return None
    return (
        f"{_LINE_PREFIX}{len(unmatched)} unticked criteria of linked issue #{issue_number} that no criterion of the "
        "intent matches are not judged by this review, and the terminal gate will hold the pull request for them: "
        f"{'; '.join(unmatched)}"
    )


def _name_criteria_the_review_does_not_judge(context: FlowContext, github: GitForge) -> None:
    # why: a part of a split flow is on purpose not judged against the whole card, so nothing is compared for it
    if context.dry_run or resolve_issue_number(context) is None or part_reviewed_on(context, context.target_branch):
        return
    try:
        state = read_asked_issue_state(context, github)
    except (OSError, ValueError) as exc:
        state = type(exc).__name__
    if state is None:
        return
    if isinstance(state, str):
        not_made = f"the comparison of the issue criteria with the intent was not made: {state}"
        context.log(f"{_LINE_PREFIX}{not_made}; the review goes on.")
        return
    line = _held_at_the_gate_line(resolve_issue_number(context), state)
    if line is not None:
        context.log(line)
