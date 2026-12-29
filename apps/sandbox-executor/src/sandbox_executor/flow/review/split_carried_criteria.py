from __future__ import annotations

from sandbox_executor.flow.criterion_evidence import read_pull_request_base
from sandbox_executor.flow.review.acceptance_check import (
    ACCEPTANCE_FINDING_PREFIX,
    _pr_number_of,
    clear_unmet_on_new_head,
)
from sandbox_executor.flow.review.loop_runtime import _LoopRuntime
from sandbox_executor.flow.review.loop_state import _ReviewLoopState
from sandbox_executor.flow.review.split_acceptance import part_reviewed_on


# why: a part checked before this rule saved the criteria of other parts as findings, and a resume would build them here
def drop_carried_criteria_of_a_part(rt: _LoopRuntime, state: _ReviewLoopState) -> None:
    carried = [row.summary for row in state.carried_rows if row.id.startswith(f"{ACCEPTANCE_FINDING_PREFIX}-")]
    pr_number = _pr_number_of(state)
    if rt.effective_dry_run or not carried or not pr_number:
        return
    part = part_reviewed_on(rt.context, read_pull_request_base(rt.github, pr_number))
    if not part:
        return
    clear_unmet_on_new_head(state)
    rt.context.log(
        f"[Review Loop] Part '{part}' of a split intent drops {len(carried)} carried acceptance finding(s), judged at "
        f"the root: {'; '.join(carried)}"
    )
