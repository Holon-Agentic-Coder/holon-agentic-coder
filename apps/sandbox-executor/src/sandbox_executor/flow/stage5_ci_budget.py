from __future__ import annotations

from collections.abc import Callable

from sandbox_executor.budgets import _ACTIVE_STAGE_TIMER
from sandbox_executor.budgets_timer import OutsideBudgetCredit
from sandbox_executor.flow.context import FlowContext

_EXCLUDED_TOTAL_KEY = "_stage5_excluded_ci_wait_seconds"


def _outside_stage_budget[T](
    context: FlowContext, label: str, wait: Callable[[], T], *, starts_total: bool = False
) -> T:
    if starts_total:
        # why: a resumed or re-run stage reuses the same context, so each run starts its own total.
        vars(context)[_EXCLUDED_TOTAL_KEY] = 0.0
    timer = _ACTIVE_STAGE_TIMER.get()
    if timer is None:
        return wait()
    # why: the timer clips a credited span at stop(), so post-stop waits are never credited to an ended budget.
    excluded = OutsideBudgetCredit()
    try:
        with timer.excluding_outside_budget_wait() as excluded:
            return wait()
    finally:
        waited = excluded.credited_seconds
        vars(context)[_EXCLUDED_TOTAL_KEY] = vars(context).get(_EXCLUDED_TOTAL_KEY, 0.0) + waited
        if waited > 0:
            context.log(f"Stage 5 budget excludes {waited:.1f}s of external CI wait ({label}).")
