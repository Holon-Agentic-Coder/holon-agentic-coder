from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence

from sandbox_executor.excluded_paths import excluded_file_refusals
from sandbox_executor.touch_set import TouchSetEntry, entry_matches

# why: callers written against the earlier name keep importing it from this module.
_excluded_path_refusals = excluded_file_refusals


def _scope_violations(
    paths: Sequence[str],
    scope: Sequence[TouchSetEntry],
    expansions: Sequence[TouchSetEntry],
    excluded: Collection[str],
) -> list[str]:
    # why: an excluded path wins over every scope, root_scope or expansion entry that covers it.
    return [
        path
        for path in paths
        if path in excluded or (bool(scope) and not any(entry_matches(entry, path) for entry in (*scope, *expansions)))
    ]


def _plan_exclusion_failure_message(plan_branch: str, refusals: Mapping[str, str]) -> str:
    return (
        f"Plan stage failed: plan {plan_branch} lists ## Touch Set path(s) the intent excludes: "
        f"{'; '.join(refusals.values())}. Remove them from ## Touch Set; a recorded scope expansion never admits a "
        "path on the intent's out_of_scope or reserved list."
    )
