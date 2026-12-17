from __future__ import annotations

import functools
from collections.abc import Callable

from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.partial_salvage import SalvageError, _salvage_before_plan_checkout
from sandbox_executor.flow.stages.touch_set_guard import _resolve_effective_touch_set
from sandbox_executor.touch_set import out_of_set_files


def _resolve_scope_filter(context: FlowContext) -> Callable[[list[str]], list[str]] | None:
    declared = _resolve_effective_touch_set(context)
    if declared is None:
        # why: without a touch set the matcher admits every path, so nothing can be staged safely
        context.log("Stage 3 resume: skipped partial-work salvage before the target sync: no touch set resolved")
        return None
    return functools.partial(out_of_set_files, declared)


def _salvage_execution_leftovers(context: FlowContext) -> str | None:
    try:
        salvaged = _salvage_before_plan_checkout(context, functools.partial(_resolve_scope_filter, context))
    except SalvageError as exc:
        return "partial-work salvage before the target sync failed: " + " ".join(str(exc).split())
    if salvaged.sha:
        context.log(
            f"Stage 3 resume: committed {len(salvaged.files)} leftover file(s) as partial work on {salvaged.branch} "
            f"({salvaged.sha[:12]}) before the target sync"
        )
    return None
