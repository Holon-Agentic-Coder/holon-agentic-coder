from __future__ import annotations

from sandbox_executor.acceptance_contract import normalised_criterion
from sandbox_executor.flow.criterion_evidence import AskedIssueState, read_asked_issue_state, read_pull_request_base
from sandbox_executor.flow.review.acceptance_check import ACCEPTANCE_FINDING_PREFIX, _pr_number_of, unmet_findings
from sandbox_executor.flow.review.loop_runtime import _LoopRuntime
from sandbox_executor.flow.review.loop_state import _ReviewLoopState
from sandbox_executor.flow.review.split_acceptance import _claimed_criteria, _split_part_reviewed_on
from sandbox_executor.split_part import SplitPart

# why: the summary of a finding is written in one place, so its lead is read from there and cannot drift from it
_UNMET_SUMMARY_LEAD = unmet_findings(0, [("", "")])[0].summary


def _still_asked_of_the_part(rt: _LoopRuntime, part: SplitPart, pr_number: str, criteria: list[str]) -> set[int]:
    if not part.owned_criteria:
        return set()
    card = read_asked_issue_state(rt.context, rt.github, pr_number)
    if not isinstance(card, AskedIssueState):
        # why: the later check reports the card that cannot be read, and until then no finding the part owns is lost
        return _claimed_criteria(criteria, part.owned_criteria)
    on_the_card = card.criteria
    asked = {normalised_criterion(on_the_card[place]) for place in _claimed_criteria(on_the_card, part.owned_criteria)}
    return {place for place, text in enumerate(criteria) if normalised_criterion(text) in asked}


def _forget_dropped_findings(state: _ReviewLoopState, dropped_rows: set[int], kept_criteria: set[str]) -> None:
    state.carried_rows = [row for row in state.carried_rows if id(row) not in dropped_rows]
    state.acceptance_unmet = tuple(
        (criterion, reason)
        for criterion, reason in state.acceptance_unmet
        if normalised_criterion(criterion) in kept_criteria
    )


# why: a part saved the criteria of other parts as findings before it knew its own, and a resume would build them here
def drop_carried_criteria_of_a_part(rt: _LoopRuntime, state: _ReviewLoopState) -> None:
    carried = [row for row in state.carried_rows if row.id.startswith(f"{ACCEPTANCE_FINDING_PREFIX}-")]
    pr_number = _pr_number_of(state)
    if rt.effective_dry_run or not carried or not pr_number:
        return
    part = _split_part_reviewed_on(rt.context, read_pull_request_base(rt.github, pr_number))
    if part is None:
        return
    criteria = [row.summary.removeprefix(_UNMET_SUMMARY_LEAD) for row in carried]
    kept = _still_asked_of_the_part(rt, part, pr_number, criteria)
    dropped = [row for place, row in enumerate(carried) if place not in kept]
    if not dropped:
        return
    _forget_dropped_findings(
        state, {id(row) for row in dropped}, {normalised_criterion(criteria[place]) for place in kept}
    )
    rt.context.log(
        f"[Review Loop] Part '{part.slug}' of a split intent drops {len(dropped)} carried acceptance finding(s) that "
        f"are not asked of it: {'; '.join(row.summary for row in dropped)}"
    )
