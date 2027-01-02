from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from sandbox_executor.intent_row_names import intent_row_names

# why: the re-cut guard and sub-intent readers read the newest intent row, so an amended sub-intent keeps its lineage
AMENDMENT_LINEAGE_KEYS = (
    "parent_intent_id",
    "parent_intent_branch",
    "deciding_branch",
    "parent_plan_id",
    "parent_execution_id",
    "sub_intent_depth",
    "repairs_base",
)
TAKEN_OVER_AGAIN = "the amendment keeps the path in the intent scope and takes it over again"
# why: these keys differ between two attempts to record one amendment, so they never make a retry a new amendment
_ATTEMPT_KEYS = frozenset({"amended_at", "created_at", "ledger_revision"})
# why: earlier versions omitted these branch-derived names, so a retry still matches and reuses that row unchanged
_DERIVED_NAME_KEYS = frozenset({"intent_id", "intent_branch"})


def amendment_row_names(recorded_branch: str) -> dict[str, str]:
    if not recorded_branch.strip():
        return {"branch": recorded_branch}
    try:
        names = intent_row_names(recorded_branch)
    except ValueError:
        return {"branch": recorded_branch}
    return {**names, "branch": recorded_branch}


def amendment_lineage(checkpoint_intent: Mapping[str, Any]) -> dict[str, Any]:
    return {key: checkpoint_intent[key] for key in AMENDMENT_LINEAGE_KEYS if key in checkpoint_intent}


def retry_stable_fields(row: Mapping[str, Any]) -> dict[str, Any]:
    ignored = _ATTEMPT_KEYS | _DERIVED_NAME_KEYS
    fields = {key: value for key, value in row.items() if key not in ignored}
    widening = fields.pop("scope_widening", None) or []
    # why: these entries come from the host record, which already holds the files when a failed save is retried
    lasting = [entry for entry in widening if not isinstance(entry, Mapping) or entry.get("reason") != TAKEN_OVER_AGAIN]
    return {**fields, "scope_widening": lasting}


def is_same_amendment(recorded: Mapping[str, Any], row: Mapping[str, Any]) -> bool:
    return retry_stable_fields(recorded) == retry_stable_fields(row)
