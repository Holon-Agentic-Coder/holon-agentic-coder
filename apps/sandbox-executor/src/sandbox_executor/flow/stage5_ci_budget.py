from __future__ import annotations

from collections.abc import Callable
from typing import TypeVar

from sandbox_executor.budgets import current_stage_timer
from sandbox_executor.flow.context import FlowContext

_EXCLUDED_TOTAL_KEY = "_stage5_excluded_ci_wait_seconds"
_T = TypeVar("_T")


def _outside_stage_budget(
    context: FlowContext, label: str, wait: Callable[[], _T], *, starts_total: bool = False
) -> _T:
    if starts_total:
        # why: a resumed or re-run stage reuses the same context, so each run starts its own total.
        vars(context)[_EXCLUDED_TOTAL_KEY] = 0.0
    timer = current_stage_timer()
    if timer is None:
        return wait()
    started = timer.now()
    try:
        return wait()
    finally:
        waited = max(0.0, timer.now() - started)
        timer.credit(waited)
        vars(context)[_EXCLUDED_TOTAL_KEY] = vars(context).get(_EXCLUDED_TOTAL_KEY, 0.0) + waited
        if waited > 0:
            context.log(f"Stage 5 budget excludes {waited:.1f}s of external CI wait ({label}).")


def _excluded_ci_wait_seconds(context: FlowContext) -> float:
    return round(float(vars(context).get(_EXCLUDED_TOTAL_KEY, 0.0)), 3)
