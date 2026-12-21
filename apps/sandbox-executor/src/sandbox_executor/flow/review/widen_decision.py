from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from sandbox_executor.intent_scope_bound import inherited_root_scope, intent_scope_bound
from sandbox_executor.out_of_touch_set_evidence import (
    OutOfTouchSetRequest,
    WidenDecision,
    decide,
    excluded_intent_entries,
)
from sandbox_executor.touch_set import TouchSet


def _paths_outside_root_scope(root_scope: list[Any], paths: Sequence[str]) -> list[str]:
    # why: lazy import keeps entrypoint.review_loop from loading flow.stages at import time.
    from sandbox_executor.flow.stages.root_scope_widening import outside_root_scope_files, root_scope_touch_set

    declared = root_scope_touch_set(root_scope)
    return list(paths) if declared is None else outside_root_scope_files(declared, paths)


def _root_scope_refusal(intent_data: Mapping[str, Any], decision: WidenDecision) -> WidenDecision | None:
    root_scope = inherited_root_scope(intent_data)
    if decision.action != "widen" or root_scope is None:
        return None
    outside = _paths_outside_root_scope(root_scope, decision.paths_to_add)
    if not outside:
        return None
    return WidenDecision("halt", (), f"{', '.join(outside)} lie outside the root scope the sub-intent inherits")


def review_widen_decision(
    intent_data: Mapping[str, Any],
    request: OutOfTouchSetRequest,
    effective: TouchSet | None,
    prior_expansions: frozenset[str],
) -> WidenDecision:
    decision = decide(
        request,
        intent_scope_bound(intent_data),
        effective,
        prior_expansions,
        excluded=excluded_intent_entries(intent_data),
    )
    return _root_scope_refusal(intent_data, decision) or decision
