from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sandbox_executor.calibration_rows import ROW_STAGE_REVIEW, is_infrastructure_failure, row_stage
from sandbox_executor.git import EMPTY_DIFF_FAILURE_REASON

# why: mirrors Stage 3's pre-push sync conflict status; kept literal to avoid an entrypoint import.
SYNC_CONFLICT_STATUS = "sync_conflict"

# why: mirrors the flow engine's touch set guard; kept literal to avoid a flow engine import.
TOUCH_SET_FAILURE_REASON = "touch_set_violation"

_SUPERSEDABLE_REFUSAL_REASONS: frozenset[str] = frozenset({EMPTY_DIFF_FAILURE_REASON, TOUCH_SET_FAILURE_REASON})
_ATTEMPT_FIGURE_KEYS = ("elapsed_seconds", "tokens")

_EARLIEST = datetime.min.replace(tzinfo=UTC)

# why: 'halted_for_human' is kept for historical ledger rows.
CONVERGED_SUMMARY_STATUSES: frozenset[str] = frozenset({"success", "approved", "halted_for_human"})


# why: an integrated ``decomposed`` row supersedes its children once the plan branch merged and carries no exit code.
def is_converged_record(record: dict[str, Any]) -> bool:
    status = str(record.get("status", "success"))
    return status in CONVERGED_SUMMARY_STATUSES or (status == "decomposed" and record.get("integrated") is True)


def record_exit_code(record: dict[str, Any]) -> int:
    ok = is_converged_record(record) or str(record.get("status", "success")) == "decomposed"
    return int(record.get("exit_code", 0 if ok else 1))


def _created_at_instant(record: dict[str, Any]) -> datetime:
    raw = str(record.get("created_at", "") or "").strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        instant = datetime.fromisoformat(raw)
    except ValueError:
        return _EARLIEST
    return instant if instant.tzinfo is not None else instant.replace(tzinfo=UTC)


def summary_row_order_key(record: dict[str, Any]) -> tuple[datetime, int]:
    try:
        revision = int(record.get("ledger_revision") or 1)
    except (TypeError, ValueError):
        revision = 1
    return (_created_at_instant(record), revision)


def latest_summary_row(records: list[dict[str, Any]]) -> dict[str, Any] | None:
    return sorted(records, key=summary_row_order_key)[-1] if records else None


def _delivered_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [row for row in rows if is_converged_record(row) and record_exit_code(row) == 0]


def _is_sync_conflict(record: dict[str, Any]) -> bool:
    return str(record.get("status", "")) == SYNC_CONFLICT_STATUS


def _counts_as_failure(record: dict[str, Any]) -> bool:
    status = str(record.get("status", "success"))
    return status == "failed" or _is_sync_conflict(record) or record_exit_code(record) != 0


# why: Stage 4 resolves a resumable ``sync_conflict`` and approves the head, so any later delivered plan row clears it.
def _is_superseded_failure(
    record: dict[str, Any], later_records: list[dict[str, Any]], later_plan_rows: list[dict[str, Any]]
) -> bool:
    later_rows = [*later_records, *later_plan_rows] if _is_sync_conflict(record) else later_records
    return bool(_delivered_rows(later_rows))


def _rows_after(record: dict[str, Any], ordered_rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    index = next((i for i, row in enumerate(ordered_rows) if row is record), None)
    if index is not None:
        return ordered_rows[index + 1 :]
    key = summary_row_order_key(record)
    return [row for row in ordered_rows if summary_row_order_key(row) > key]


def _rows_before(record: dict[str, Any], ordered_rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    index = next(i for i, row in enumerate(ordered_rows) if row is record)
    return ordered_rows[:index]


def _supersedable_refusals(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        row
        for row in rows
        if _counts_as_failure(row) and str(row.get("failure_reason") or "") in _SUPERSEDABLE_REFUSAL_REASONS
    ]


# why: the host writes a failure as a copy of the attempt's success row, so equal figures mark that row.
def _success_rows_restated_by(failure: dict[str, Any], earlier_rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    attempt_rows = [row for row in earlier_rows if row.get("execution_id") == failure.get("execution_id")]
    previous_refusals = _supersedable_refusals(attempt_rows)
    if previous_refusals:
        attempt_rows = _rows_after(previous_refusals[-1], attempt_rows)
    return [
        row
        for row in _delivered_rows(attempt_rows)
        if all(row.get(key) == failure.get(key) for key in _ATTEMPT_FIGURE_KEYS)
    ]


# why: a separate retry can reuse the execution id, so only a failure that restates the success row overturns it.
def _is_overturned_success(success_row: dict[str, Any], ordered_rows: list[dict[str, Any]]) -> bool:
    overturning_failures = [
        row
        for row in _rows_after(success_row, ordered_rows)
        if _counts_as_failure(row) and not _is_sync_conflict(row) and not _supersedable_refusals([row])
    ]
    return any(
        row is success_row
        for failure in overturning_failures
        for row in _success_rows_restated_by(failure, _rows_before(failure, ordered_rows))
    )


def _latest_delivery(delivered_rows: list[dict[str, Any]], ordered_rows: list[dict[str, Any]]) -> dict[str, Any]:
    standing_rows = [row for row in delivered_rows if not _is_overturned_success(row, ordered_rows)]
    return (standing_rows or delivered_rows)[-1]


def _rows_before_last_approval(
    execution_rows: list[dict[str, Any]], plan_rows: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    ordered_plan_rows = sorted(plan_rows, key=summary_row_order_key)
    approvals = [row for row in _delivered_rows(ordered_plan_rows) if row_stage(row) == ROW_STAGE_REVIEW]
    if not approvals:
        return []
    execution_row_ids = {id(row) for row in execution_rows}
    return [row for row in _rows_before(approvals[-1], ordered_plan_rows) if id(row) in execution_row_ids]


def without_superseded_refusals(
    execution_rows: list[dict[str, Any]], plan_rows: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    ordered_rows = sorted(execution_rows, key=summary_row_order_key)
    refusals_with_restated_rows = [
        (refusal, _success_rows_restated_by(refusal, _rows_before(refusal, ordered_rows)))
        for refusal in _supersedable_refusals(ordered_rows)
    ]
    empty_attempt_ids = {
        id(row)
        for refusal, restated_rows in refusals_with_restated_rows
        if refusal.get("failure_reason") == EMPTY_DIFF_FAILURE_REASON
        for row in restated_rows
    }
    approved_rows = _rows_before_last_approval(execution_rows, plan_rows)
    delivered_rows = [row for row in _delivered_rows(approved_rows) if id(row) not in empty_attempt_ids]
    if not delivered_rows:
        return execution_rows
    approved_ids = {id(row) for row in approved_rows}
    superseded_ids = {
        id(row)
        for refusal, restated_rows in refusals_with_restated_rows
        if id(refusal) in approved_ids
        for row in (refusal, *restated_rows)
    }
    # why: an approved touch set refusal leaves the code of its attempt in place, so that attempt can be the delivery.
    superseded_ids.discard(id(_latest_delivery(delivered_rows, approved_rows)))
    return [row for row in execution_rows if id(row) not in superseded_ids]


def latest_row_per_execution(ordered_records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    latest: dict[str, dict[str, Any]] = {}
    for record in sorted(ordered_records, key=summary_row_order_key):
        latest.pop(str(record.get("execution_id") or ""), None)
        latest[str(record.get("execution_id") or "")] = record
    return list(latest.values())


def has_delivered(ordered_records: list[dict[str, Any]], plan_rows: list[dict[str, Any]] | None = None) -> bool:
    ordered_plan_rows = sorted(plan_rows or [], key=summary_row_order_key)
    if _delivered_rows(ordered_records):
        return True
    return any(
        _is_sync_conflict(record) and _delivered_rows(_rows_after(record, ordered_plan_rows))
        for record in ordered_records
    )


def has_unresolved_failure(
    ordered_records: list[dict[str, Any]], plan_rows: list[dict[str, Any]] | None = None
) -> bool:
    ordered_plan_rows = sorted(plan_rows or [], key=summary_row_order_key)
    return any(
        _counts_as_failure(record)
        and not is_infrastructure_failure(record)
        and not _is_superseded_failure(record, ordered_records[index + 1 :], _rows_after(record, ordered_plan_rows))
        for index, record in enumerate(ordered_records)
    )
