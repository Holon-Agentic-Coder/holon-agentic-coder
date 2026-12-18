from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from sandbox_executor.out_of_touch_set_evidence import (
    ExcludedEntry,
    excluded_intent_entries,
    exclusion_refusal,
    intent_scope_entries,
)
from sandbox_executor.touch_set import TouchSetEntry, entry_matches


def _excluded_path_refusals(intent_data: Mapping[str, Any] | None, paths: Sequence[str]) -> dict[str, str]:
    excluded = excluded_intent_entries(intent_data)
    scope = intent_scope_entries((intent_data or {}).get("scope"))
    # why: a path the intent scope names is no widening, so it is not checked for exclusion (as in _scope_violations).
    outside_scope = [path for path in paths if not _matches_any(scope, path)]
    refusals = ((path, exclusion_refusal(path, excluded)) for path in outside_scope)
    return {path: refusal for path, refusal in refusals if refusal is not None}


def _matches_any(entries: Sequence[TouchSetEntry], path: str) -> bool:
    return any(entry_matches(entry, path) for entry in entries)


def _scope_violations(
    paths: Sequence[str],
    scope: Sequence[TouchSetEntry],
    expansions: Sequence[TouchSetEntry],
    excluded: Sequence[ExcludedEntry],
) -> list[str]:
    # why: a path the intent scope names is no widening, so only a path outside the scope is checked for exclusion.
    outside_scope = [path for path in paths if not _matches_any(scope, path)]
    return [
        path
        for path in outside_scope
        if exclusion_refusal(path, excluded) is not None or (bool(scope) and not _matches_any(expansions, path))
    ]


def _plan_exclusion_failure_message(plan_branch: str, refusals: Mapping[str, str]) -> str:
    return (
        f"Plan stage failed: plan {plan_branch} lists ## Touch Set path(s) the intent excludes: "
        f"{'; '.join(refusals.values())}. Remove them from ## Touch Set; a recorded scope expansion never admits a "
        "path on the intent's out_of_scope or reserved list."
    )
