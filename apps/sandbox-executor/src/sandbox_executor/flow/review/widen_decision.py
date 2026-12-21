from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from sandbox_executor.intent_scope_bound import inherited_root_scope, intent_scope_bound
from sandbox_executor.out_of_touch_set_evidence import (
    OutOfTouchSetRequest,
    WidenDecision,
    decide,
    excluded_intent_entries,
    intent_scope_entries,
)
from sandbox_executor.touch_set import TouchSet, entry_matches


def _paths_outside_root_scope(root_scope: list[Any], paths: Sequence[str]) -> list[str]:
    declared = intent_scope_entries(root_scope)
    return [path for path in paths if not any(entry_matches(entry, path) for entry in declared)]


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
