from __future__ import annotations

import math
from collections.abc import Callable
from typing import Any

from sandbox_executor.orchestration.slot_idle_causes import IDLE_CAUSES, documented_cause
from sandbox_executor.orchestration.stage_metrics import (
    CLEAN_EXIT_CLASSES,
    NOT_MEASURED,
    ORCHESTRATOR_GAP_ROW,
    SLOT_IDLE_ROW,
    STAGE_ATTEMPT_ROW,
    TOKEN_DELTA_FIELD,
    int_counter_totals,
)

_WALL_TIME_FIELDS = ("working_seconds", "ci_wait_seconds", "human_wait_seconds", "idle_seconds")


def _stage_attempt_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [row for row in rows if row.get("kind") == STAGE_ATTEMPT_ROW]


def _meets_bound(value: Any, bound: float | None, *, at_least: bool) -> bool:
    if bound is None:
        return True
    try:
        number = float(value)
    except (TypeError, ValueError):
        return False
    return number >= bound if at_least else number <= bound


def _row_seconds(row: dict[str, Any]) -> float:
    try:
        return float(row["ended_at"]) - float(row["started_at"])
    except (KeyError, TypeError, ValueError):
        return 0.0


def _usable_number(row: dict[str, Any], field: str) -> float | None:
    value = row.get(field)
    return float(value) if isinstance(value, int | float) else None


def _numeric_sum(attempt_rows: list[dict[str, Any]], field: str) -> float:
    values = [_usable_number(row, field) for row in attempt_rows]
    return sum(value for value in values if value is not None)


def _is_unmeasured_attempt(row: dict[str, Any]) -> bool:
    return row.get("tokens_in") == NOT_MEASURED or row.get("tokens_out") == NOT_MEASURED


def _clean_finish_rate(attempt_rows: list[dict[str, Any]]) -> float:
    if not attempt_rows:
        return 0.0
    clean = sum(1 for row in attempt_rows if row.get("exit_class") in CLEAN_EXIT_CLASSES)
    return round(clean / len(attempt_rows), 4)


def _settled_attempts(attempt_rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [row for row in attempt_rows if row.get(TOKEN_DELTA_FIELD) is not True]


def _group_totals(attempt_rows: list[dict[str, Any]]) -> dict[str, object]:
    settled = _settled_attempts(attempt_rows)
    return {
        "attempts": len(settled),
        "seconds": sum(_row_seconds(row) for row in attempt_rows),
        **int_counter_totals(attempt_rows, ("tokens_in", "tokens_out", "cached_tokens")),
        "unmeasured_attempts": sum(1 for row in attempt_rows if _is_unmeasured_attempt(row)),
        "clean_finish_rate": _clean_finish_rate(settled),
        "review_iterations": sum(1 for row in settled if row.get("stage") == "review"),
        **{field: _numeric_sum(attempt_rows, field) for field in _WALL_TIME_FIELDS},
    }


def _agent_model_key(row: dict[str, Any]) -> str:
    return f"{row.get('agent', '')}/{row.get('model', '')}"


def _groups_by(
    attempt_rows: list[dict[str, Any]], group_key: Callable[[dict[str, Any]], str]
) -> dict[str, dict[str, object]]:
    grouped: dict[str, list[dict[str, Any]]] = {}
    for row in attempt_rows:
        grouped.setdefault(group_key(row), []).append(row)
    return {name: _group_totals(grouped[name]) for name in sorted(grouped)}


def _timed_rows(rows: list[dict[str, Any]], kind: str) -> list[dict[str, Any]]:
    timed = [
        row
        for row in rows
        if row.get("kind") == kind
        and _usable_number(row, "started_at") is not None
        and _usable_number(row, "ended_at") is not None
    ]
    return sorted(timed, key=lambda row: (row["started_at"], row["ended_at"]))


def _seconds_counted_once(
    timed_rows: list[dict[str, Any]], since: float | None, until: float | None
) -> list[tuple[dict[str, Any], float]]:
    window_start = -math.inf if since is None else since
    window_end = math.inf if until is None else until
    counted_until = -math.inf
    counted: list[tuple[dict[str, Any], float]] = []
    for row in timed_rows:
        start = max(float(row["started_at"]), counted_until, window_start)
        end = min(float(row["ended_at"]), window_end)
        counted_until = max(counted_until, float(row["ended_at"]))
        if end > start:
            counted.append((row, end - start))
    return counted


def _slot_idle_totals(counted: list[tuple[dict[str, Any], float]]) -> dict[str, object]:
    seconds_by_cause = {
        cause: math.fsum(seconds for row, seconds in counted if documented_cause(str(row.get("idle_cause"))) == cause)
        for cause in IDLE_CAUSES
    }
    by_cause = {cause: seconds for cause, seconds in seconds_by_cause.items() if seconds > 0}
    return {"idle_seconds": math.fsum(by_cause.values()), "by_cause": by_cause}


def _idle_per_slot(
    rows: list[dict[str, Any]], since: float | None, until: float | None
) -> dict[str, dict[str, object]]:
    rows_by_slot: dict[str, list[dict[str, Any]]] = {}
    for row in _timed_rows(rows, SLOT_IDLE_ROW):
        rows_by_slot.setdefault(str(row.get("slot_id", "")), []).append(row)
    counted_by_slot = {
        slot_id: _seconds_counted_once(rows_by_slot[slot_id], since, until) for slot_id in sorted(rows_by_slot)
    }
    return {slot_id: _slot_idle_totals(counted) for slot_id, counted in counted_by_slot.items() if counted}


def summarise(
    rows: list[dict[str, Any]], *, since: float | None = None, until: float | None = None
) -> dict[str, object]:
    attempt_rows = [
        row
        for row in _stage_attempt_rows(rows)
        if _meets_bound(row.get("started_at"), since, at_least=True)
        and _meets_bound(row.get("ended_at"), until, at_least=False)
    ]
    gaps = _seconds_counted_once(_timed_rows(rows, ORCHESTRATOR_GAP_ROW), since, until)
    return {
        "window": {"since": since, "until": until},
        "orchestrator_tokens": 0,
        "per_slot": _groups_by(attempt_rows, lambda row: str(row.get("slot_id", ""))),
        "per_agent_model": _groups_by(attempt_rows, _agent_model_key),
        "per_card": _groups_by(attempt_rows, lambda row: str(row.get("card_id", ""))),
        "slot_idle": {
            "per_slot": _idle_per_slot(rows, since, until),
            "no_orchestrator_seconds": math.fsum(seconds for _gap, seconds in gaps),
        },
    }
