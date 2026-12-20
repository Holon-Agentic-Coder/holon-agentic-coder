from __future__ import annotations

from collections.abc import Callable
from typing import Any

from sandbox_executor.orchestration.stage_metrics import (
    CLEAN_EXIT_CLASSES,
    NOT_MEASURED,
    STAGE_ATTEMPT_ROW,
    TOKEN_DELTA_FIELD,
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


def _within_window(row: dict[str, Any], since: float | None, until: float | None) -> bool:
    return _meets_bound(row.get("started_at"), since, at_least=True) and _meets_bound(
        row.get("ended_at"), until, at_least=False
    )


def _row_seconds(row: dict[str, Any]) -> float:
    try:
        return float(row["ended_at"]) - float(row["started_at"])
    except (KeyError, TypeError, ValueError):
        return 0.0


def _usable_number(row: dict[str, Any], field: str) -> float | None:
    value = row.get(field)
    return float(value) if isinstance(value, int | float) else None


def _int_counter_sum(attempt_rows: list[dict[str, Any]], field: str) -> int:
    return sum(int(row[field]) for row in attempt_rows if isinstance(row.get(field), int))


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
        "tokens_in": _int_counter_sum(attempt_rows, "tokens_in"),
        "tokens_out": _int_counter_sum(attempt_rows, "tokens_out"),
        "cached_tokens": _int_counter_sum(attempt_rows, "cached_tokens"),
        "unmeasured_attempts": sum(1 for row in attempt_rows if _is_unmeasured_attempt(row)),
        "clean_finish_rate": _clean_finish_rate(settled),
        "review_iterations": sum(1 for row in settled if row.get("stage") == "review"),
        **{field: _numeric_sum(attempt_rows, field) for field in _WALL_TIME_FIELDS},
    }


def _slot_key(row: dict[str, Any]) -> str:
    return str(row.get("slot_id", ""))


def _card_key(row: dict[str, Any]) -> str:
    return str(row.get("card_id", ""))


def _agent_model_key(row: dict[str, Any]) -> str:
    return f"{row.get('agent', '')}/{row.get('model', '')}"


def _groups_by(
    attempt_rows: list[dict[str, Any]], group_key: Callable[[dict[str, Any]], str]
) -> dict[str, dict[str, object]]:
    grouped: dict[str, list[dict[str, Any]]] = {}
    for row in attempt_rows:
        grouped.setdefault(group_key(row), []).append(row)
    return {name: _group_totals(grouped[name]) for name in sorted(grouped)}


def summarise(
    rows: list[dict[str, Any]], *, since: float | None = None, until: float | None = None
) -> dict[str, object]:
    attempt_rows = [row for row in _stage_attempt_rows(rows) if _within_window(row, since, until)]
    return {
        "window": {"since": since, "until": until},
        "orchestrator_tokens": 0,
        "per_slot": _groups_by(attempt_rows, _slot_key),
        "per_agent_model": _groups_by(attempt_rows, _agent_model_key),
        "per_card": _groups_by(attempt_rows, _card_key),
    }
