from __future__ import annotations

import math
from collections.abc import Callable
from typing import Any

import sandbox_executor.orchestration.stage_metrics as sm
from sandbox_executor.orchestration.slot_idle_causes import IDLE_CAUSES, documented_cause
from sandbox_executor.orchestration.slot_running_time import project_slot_time_rows
from sandbox_executor.orchestration.slot_time_completeness import (
    SlotTimeContext,
    row_span,
    summarise_slot_time,
    timed_rows,
    usable_number,
)

_WALL_TIME_FIELDS = ("working_seconds", "ci_wait_seconds", "human_wait_seconds", "idle_seconds")


def _meets_bound(value: Any, bound: float | None, *, at_least: bool) -> bool:
    if bound is None:
        return True
    if not isinstance(value, int | float) or isinstance(value, bool):
        return False
    return float(value) >= bound if at_least else float(value) <= bound


def _group_totals(attempt_rows: list[dict[str, Any]]) -> dict[str, object]:
    settled = [row for row in attempt_rows if row.get(sm.TOKEN_DELTA_FIELD) is not True]
    unmeasured = sum(sm.NOT_MEASURED in (row.get("tokens_in"), row.get("tokens_out")) for row in attempt_rows)
    clean = sum(row.get("exit_class") in sm.CLEAN_EXIT_CLASSES for row in settled)
    wall = {f: sum(v for r in attempt_rows if (v := usable_number(r, f)) is not None) for f in _WALL_TIME_FIELDS}
    return {
        "attempts": len(settled),
        "seconds": sum(s[1] - s[0] for r in attempt_rows if (s := row_span(r)) is not None),
        **sm.int_counter_totals(attempt_rows, ("tokens_in", "tokens_out", "cached_tokens")),
        "unmeasured_attempts": unmeasured,
        "clean_finish_rate": round(clean / len(settled), 4) if settled else 0.0,
        "review_iterations": sum(row.get("stage") == "review" for row in settled),
        **wall,
    }


def _groups_by(
    attempt_rows: list[dict[str, Any]], group_key: Callable[[dict[str, Any]], str]
) -> dict[str, dict[str, object]]:
    grouped: dict[str, list[dict[str, Any]]] = {}
    for row in attempt_rows:
        grouped.setdefault(group_key(row), []).append(row)
    return {name: _group_totals(grouped[name]) for name in sorted(grouped)}


def _seconds_counted_once(
    rows: list[dict[str, Any]], since: float | None, until: float | None
) -> list[tuple[dict[str, Any], float]]:
    w_start, w_end, counted_until = (
        (-math.inf if since is None else since),
        (math.inf if until is None else until),
        -math.inf,
    )
    counted: list[tuple[dict[str, Any], float]] = []
    for row in rows:
        start = max(float(row["started_at"]), counted_until, w_start)
        end = min(float(row["ended_at"]), w_end)
        counted_until = max(counted_until, float(row["ended_at"]))
        if end > start:
            counted.append((row, end - start))
    return counted


def _slot_idle_totals(counted: list[tuple[dict[str, Any], float]]) -> dict[str, object]:
    by_cause = {
        cause: secs
        for cause in IDLE_CAUSES
        if (secs := math.fsum(s for row, s in counted if documented_cause(str(row.get("idle_cause"))) == cause)) > 0
    }
    return {"idle_seconds": math.fsum(by_cause.values()), "by_cause": by_cause}


def _idle_per_slot(
    rows: list[dict[str, Any]], since: float | None, until: float | None
) -> dict[str, dict[str, object]]:
    by_slot: dict[str, list[dict[str, Any]]] = {}
    for row in timed_rows(rows, sm.SLOT_IDLE_ROW):
        by_slot.setdefault(str(row.get("slot_id", "")), []).append(row)
    return {
        slot_id: _slot_idle_totals(counted)
        for slot_id in sorted(by_slot)
        if (counted := _seconds_counted_once(by_slot[slot_id], since, until))
    }


def summarise(
    source: list[dict[str, Any]] | sm.MetricsLogRead,
    *,
    since: float | None = None,
    until: float | None = None,
    now: float | None = None,
) -> dict[str, object]:
    if isinstance(source, sm.MetricsLogRead):
        rows, malformed_lines, unreadable = source.rows, source.malformed_lines, source.unreadable
    else:
        rows, malformed_lines, unreadable = source, 0, False
    attempt_rows = [
        row
        for row in rows
        if row.get("kind") == sm.STAGE_ATTEMPT_ROW
        and _meets_bound(row.get("started_at"), since, at_least=True)
        and _meets_bound(row.get("ended_at"), until, at_least=False)
    ]
    projected = project_slot_time_rows(rows)
    gaps = _seconds_counted_once(timed_rows(projected, sm.ORCHESTRATOR_GAP_ROW), since, until)
    ctx = SlotTimeContext(since, until, malformed_lines, unreadable, now)
    return {
        "window": {"since": since, "until": until},
        "orchestrator_tokens": 0,
        "per_slot": _groups_by(attempt_rows, lambda row: str(row.get("slot_id", ""))),
        "per_agent_model": _groups_by(attempt_rows, lambda row: f"{row.get('agent', '')}/{row.get('model', '')}"),
        "per_card": _groups_by(attempt_rows, lambda row: str(row.get("card_id", ""))),
        "slot_idle": {
            "per_slot": _idle_per_slot(projected, since, until),
            "no_orchestrator_seconds": math.fsum(seconds for _gap, seconds in gaps),
        },
        "slot_time": summarise_slot_time(projected, attempt_rows, ctx),
    }
