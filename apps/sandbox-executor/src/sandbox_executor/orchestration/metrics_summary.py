from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from sandbox_executor.orchestration.slot_idle_causes import IDLE_CAUSES, documented_cause
from sandbox_executor.orchestration.stage_metrics import (
    CLEAN_EXIT_CLASSES,
    NOT_MEASURED,
    ORCHESTRATOR_GAP_ROW,
    SLOT_IDLE_ROW,
    SLOT_MISSING_ROW,
    SLOT_RUNNING_ROW,
    STAGE_ATTEMPT_ROW,
    TOKEN_DELTA_FIELD,
    int_counter_totals,
)

_WALL_TIME_FIELDS = ("working_seconds", "ci_wait_seconds", "human_wait_seconds", "idle_seconds")
_SLOT_TIME_ROW_KINDS = frozenset({SLOT_IDLE_ROW, SLOT_RUNNING_ROW, ORCHESTRATOR_GAP_ROW, SLOT_MISSING_ROW})
_EPSILON = 1e-9
Span = tuple[float, float]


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


@dataclass(frozen=True)
class _SlotTimeContext:
    since: float | None
    until: float | None
    malformed_lines: int
    unreadable: bool


def _merge_spans(spans: list[Span]) -> list[Span]:
    merged: list[Span] = []
    for start, end in sorted((s, e) for s, e in spans if e > s):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def _clip_spans(spans: list[Span], window_start: float, window_end: float) -> list[Span]:
    clipped = [(max(start, window_start), min(end, window_end)) for start, end in spans]
    return _merge_spans(clipped)


def _subtract_spans(base: list[Span], cut: list[Span]) -> list[Span]:
    if not base or not cut:
        return base
    remaining: list[Span] = []
    for start, end in base:
        cursor = start
        for cut_start, cut_end in cut:
            if cut_end <= cursor:
                continue
            if cut_start >= end:
                break
            if cut_start > cursor:
                remaining.append((cursor, cut_start))
            cursor = max(cursor, cut_end)
            if cursor >= end:
                break
        if cursor < end:
            remaining.append((cursor, end))
    return remaining


def _span_seconds(spans: list[Span]) -> float:
    durations = [end - start for start, end in spans]
    return math.fsum(durations)


def _row_span(row: dict[str, Any]) -> Span | None:
    start, end = _usable_number(row, "started_at"), _usable_number(row, "ended_at")
    return None if start is None or end is None else (start, end)


def _spans_by_slot(rows: list[dict[str, Any]], kind: str) -> dict[str, list[Span]]:
    grouped: dict[str, list[Span]] = {}
    for row in rows:
        if row.get("kind") == kind and (span := _row_span(row)) is not None and span[1] > span[0]:
            grouped.setdefault(str(row.get("slot_id", "")), []).append(span)
    return grouped


def _slot_time_bounds(
    rows: list[dict[str, Any]], since: float | None, until: float | None
) -> tuple[float | None, float | None, float | None]:
    timed_spans = [
        span
        for row in rows
        if row.get("kind") in _SLOT_TIME_ROW_KINDS and (span := _row_span(row)) is not None and span[1] >= span[0]
    ]
    earliest = min((start for start, _end in timed_spans), default=None)
    latest = max((end for _start, end in timed_spans), default=None)
    return (since if since is not None else earliest), (until if until is not None else latest), earliest


def _has_missing_row_in_window(
    rows: list[dict[str, Any]], window_start: float | None, window_end: float | None
) -> bool:
    for row in rows:
        if row.get("kind") != SLOT_MISSING_ROW or (span := _row_span(row)) is None or span[1] < span[0]:
            continue
        if window_start is None or window_end is None:
            return True
        overlaps = (
            span[1] > window_start and span[0] < window_end
            if span[1] > span[0]
            else span[1] >= window_start and span[0] <= window_end
        )
        if overlaps:
            return True
    return False


def _slot_ids_for_time(rows: list[dict[str, Any]], attempt_rows: list[dict[str, Any]], has_window: bool) -> list[str]:
    slot_ids = {
        str(row.get("slot_id", ""))
        for row in rows
        if row.get("kind") in (SLOT_IDLE_ROW, SLOT_RUNNING_ROW, SLOT_MISSING_ROW)
        and (span := _row_span(row)) is not None
        and span[1] >= span[0]
    }
    if not slot_ids and has_window:
        slot_ids = {str(row.get("slot_id", "")) for row in attempt_rows if row.get("slot_id")}
    return sorted(slot_ids)


def _per_slot_time(
    rows: list[dict[str, Any]],
    attempt_rows: list[dict[str, Any]],
    bounds: Span,
    gap_spans: list[Span],
) -> dict[str, dict[str, float]]:
    window_start, window_end = bounds
    window_seconds = window_end - window_start
    no_orchestrator_seconds = _span_seconds(gap_spans)
    running_by_slot, idle_by_slot = _spans_by_slot(rows, SLOT_RUNNING_ROW), _spans_by_slot(rows, SLOT_IDLE_ROW)
    per_slot: dict[str, dict[str, float]] = {}
    for slot_id in _slot_ids_for_time(rows, attempt_rows, True):
        running_spans = _subtract_spans(
            _clip_spans(running_by_slot.get(slot_id, []), window_start, window_end), gap_spans
        )
        covered = _merge_spans([*gap_spans, *running_spans])
        idle_spans = _subtract_spans(_clip_spans(idle_by_slot.get(slot_id, []), window_start, window_end), covered)
        running_seconds, idle_seconds = _span_seconds(running_spans), _span_seconds(idle_spans)
        missing_raw = window_seconds - math.fsum((no_orchestrator_seconds, running_seconds, idle_seconds))
        per_slot[slot_id] = {
            "idle_seconds": idle_seconds,
            "running_seconds": running_seconds,
            "no_orchestrator_seconds": no_orchestrator_seconds,
            "missing_seconds": 0.0 if missing_raw <= _EPSILON else missing_raw,
            "window_seconds": window_seconds,
        }
    return per_slot


def _starts_after_since(ctx: _SlotTimeContext, earliest: float | None) -> bool:
    if ctx.since is None:
        return False
    if earliest is None:
        return ctx.until is None or ctx.until > ctx.since
    return earliest > ctx.since + _EPSILON


def _window_gap_spans(rows: list[dict[str, Any]], window_start: float, window_end: float) -> list[Span]:
    raw_gaps = [span for row in _timed_rows(rows, ORCHESTRATOR_GAP_ROW) if (span := _row_span(row)) is not None]
    return _clip_spans(raw_gaps, window_start, window_end)


def _slot_time_summary(
    rows: list[dict[str, Any]], attempt_rows: list[dict[str, Any]], ctx: _SlotTimeContext
) -> dict[str, object]:
    window_start, window_end, earliest = _slot_time_bounds(rows, ctx.since, ctx.until)
    if window_start is not None and window_end is not None and window_end > window_start:
        gap_spans = _window_gap_spans(rows, window_start, window_end)
        window_seconds = window_end - window_start
        per_slot = _per_slot_time(rows, attempt_rows, (window_start, window_end), gap_spans)
    else:
        gap_spans, window_seconds, per_slot = [], 0.0, {}
    has_missing = any(totals["missing_seconds"] > 0.0 for totals in per_slot.values())
    incomplete = (
        ctx.unreadable
        or ctx.malformed_lines > 0
        or _starts_after_since(ctx, earliest)
        or _has_missing_row_in_window(rows, window_start, window_end)
        or has_missing
    )
    return {
        "incomplete": incomplete,
        "malformed_lines": ctx.malformed_lines,
        "window_seconds": window_seconds,
        "no_orchestrator_seconds": _span_seconds(gap_spans),
        "per_slot": per_slot,
    }


def summarise(
    rows: list[dict[str, Any]],
    *,
    since: float | None = None,
    until: float | None = None,
    malformed_lines: int = 0,
    unreadable: bool = False,
) -> dict[str, object]:
    attempt_rows = [
        row
        for row in _stage_attempt_rows(rows)
        if _meets_bound(row.get("started_at"), since, at_least=True)
        and _meets_bound(row.get("ended_at"), until, at_least=False)
    ]
    gaps = _seconds_counted_once(_timed_rows(rows, ORCHESTRATOR_GAP_ROW), since, until)
    ctx = _SlotTimeContext(since, until, malformed_lines, unreadable)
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
        "slot_time": _slot_time_summary(rows, attempt_rows, ctx),
    }
