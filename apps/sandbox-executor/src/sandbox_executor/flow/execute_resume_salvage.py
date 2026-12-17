from __future__ import annotations

import functools

from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.partial_salvage import SalvageError, _salvage_before_plan_checkout
from sandbox_executor.flow.stages.touch_set_guard import _resolve_effective_touch_set, touch_set_violation


def _paths_outside_touch_set(context: FlowContext, paths: list[str]) -> list[str]:
    if _resolve_effective_touch_set(context) is None:
        # why: without a touch set the matcher admits every path, so nothing is staged
        return list(paths)
    return touch_set_violation(context, paths)


def _salvage_execution_leftovers(context: FlowContext) -> str | None:
    try:
        salvaged = _salvage_before_plan_checkout(context, functools.partial(_paths_outside_touch_set, context))
    except SalvageError as exc:
        return "partial-work salvage before the target sync failed: " + " ".join(str(exc).split())
    if salvaged.sha:
        context.log(
            f"Stage 3 resume: committed {len(salvaged.files)} leftover file(s) as partial work on {salvaged.branch} "
            f"({salvaged.sha[:12]}) before the target sync"
        )
    return None
