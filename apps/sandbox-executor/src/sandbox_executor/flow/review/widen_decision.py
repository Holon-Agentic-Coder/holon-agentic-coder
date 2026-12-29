from __future__ import annotations

import dataclasses
from collections.abc import Mapping, Sequence
from typing import Any

from sandbox_executor.excluded_paths import ExcludedEntry
from sandbox_executor.intent_scope_bound import inherited_root_scope, intent_scope_bound
from sandbox_executor.out_of_touch_set_evidence import (
    OutOfTouchSetRequest,
    WidenDecision,
    decide,
    excluded_intent_entries,
    exclusion_refusal,
    intent_scope_entries,
)
from sandbox_executor.touch_set import TouchSet, entry_matches


def _paths_outside_root_scope(root_scope: list[Any], paths: Sequence[str]) -> list[str]:
    declared = intent_scope_entries(root_scope)
    return [path for path in paths if not any(entry_matches(entry, path) for entry in declared)]


def _root_scope_refusal(root_scope: list[Any] | None, unproven: Sequence[str]) -> str | None:
    if root_scope is None:
        return None
    outside = _paths_outside_root_scope(root_scope, unproven)
    return f"{', '.join(outside)} lie outside the root scope the sub-intent inherits" if outside else None


def _proven_exclusion_refusal(excluded: Sequence[ExcludedEntry], proven: Sequence[str]) -> str | None:
    # why: no request names a proven file, so a scope entry never lifts its exclusion as it does for a requested file.
    return next((refusal for path in proven if (refusal := exclusion_refusal(path, excluded))), None)


def review_widen_decision(
    intent_data: Mapping[str, Any],
    request: OutOfTouchSetRequest,
    effective: TouchSet | None,
    prior_expansions: frozenset[str],
    proven_paths: frozenset[str] = frozenset(),
) -> WidenDecision:
    excluded = excluded_intent_entries(intent_data)
    decision = decide(request, intent_scope_bound(intent_data), effective, prior_expansions, excluded=excluded)
    if decision.action != "widen":
        return decision
    proven = tuple(path for path in decision.paths_to_add if path in proven_paths)
    unproven = [path for path in decision.paths_to_add if path not in proven_paths]
    refusal = _proven_exclusion_refusal(excluded, proven) or _root_scope_refusal(
        inherited_root_scope(intent_data), unproven
    )
    return WidenDecision("halt", (), refusal) if refusal else dataclasses.replace(decision, proven_paths=proven)
