from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from sandbox_executor.calibration_outcome import is_converged_record, record_exit_code


def _intent_ids(row: Mapping[str, Any]) -> tuple[str, ...]:
    return tuple(dict.fromkeys(str(value) for value in (row.get("intent_id"), row.get("branch")) if value))


def is_row_of_intent_execution(row: Mapping[str, Any], intent_prefix: str) -> bool:
    return str(row.get("entry_type") or "summary") == "summary" and str(row.get("plan_branch") or "").startswith(
        intent_prefix
    )


def _prior_intent_rows(
    work_item: Any, intent_rows: Sequence[Mapping[str, Any]], current_branch: str
) -> list[Mapping[str, Any]]:
    return [
        row
        for row in intent_rows
        if row.get("work_item") == work_item and str(row.get("branch") or "") not in ("", current_branch)
    ]


def _unfinished_prior(
    work_item: Any,
    intent_rows: Sequence[Mapping[str, Any]],
    execution_rows: Sequence[Mapping[str, Any]],
    current_branch: str,
) -> Mapping[str, Any] | None:
    for row in _prior_intent_rows(work_item, intent_rows, current_branch):
        branch = str(row.get("branch"))
        summaries = [r for r in execution_rows if is_row_of_intent_execution(r, f"{branch}/")]
        if not any(is_converged_record(r) and record_exit_code(r) == 0 for r in summaries):
            return row
    return None


def _accepted_recut(payload: Mapping[str, Any], prior_row: Mapping[str, Any]) -> bool:
    recut = payload.get("recut")
    if not isinstance(recut, Mapping):
        return False
    superseded = str(recut.get("supersedes_intent") or "")
    reason = str(recut.get("reason") or "").strip()
    return bool(reason) and superseded in _intent_ids(prior_row)


def recut_refusal(
    payload: Mapping[str, Any],
    intent_rows: Sequence[Mapping[str, Any]],
    execution_rows: Sequence[Mapping[str, Any]],
) -> str | None:
    work_item = payload.get("work_item")
    if work_item is None:
        return None
    prior = _unfinished_prior(work_item, intent_rows, execution_rows, str(payload.get("branch") or ""))
    if prior is None or _accepted_recut(payload, prior):
        return None
    unfinished = _intent_ids(prior)[0] if _intent_ids(prior) else str(prior.get("branch"))
    return (
        f"Intent stage failed: work item {work_item} already has intent '{unfinished}' whose flow did not finish; "
        f"a fresh intent is refused unless the payload carries recut {{supersedes_intent: '{unfinished}', reason: "
        "'...'}} stating that the earlier intent was wrong"
    )
