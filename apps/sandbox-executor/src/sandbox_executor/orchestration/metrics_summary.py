from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import sandbox_executor.orchestration.stage_metrics as sm
from sandbox_executor.orchestration.slot_idle_causes import IDLE_CAUSES, documented_cause
from sandbox_executor.orchestration.slot_running_time import project_slot_time_rows

_WALL_TIME_FIELDS = ("working_seconds", "ci_wait_seconds", "human_wait_seconds", "idle_seconds")
_PER_SLOT_ROW_KINDS = frozenset({sm.SLOT_IDLE_ROW, sm.SLOT_RUNNING_ROW, sm.SLOT_MISSING_ROW, sm.SLOT_DISABLED_ROW})
_SLOT_TIME_ROW_KINDS = _PER_SLOT_ROW_KINDS | frozenset({sm.ORCHESTRATOR_GAP_ROW})
_FAILURE_MARKER_REASONS = frozenset({"observation_write_failed", "measuring_failed"})
_EPSILON = 1e-9
Span = tuple[float, float]


def _meets_bound(value: Any, bound: float | None, *, at_least: bool) -> bool:
    if bound is None:
        return True
    if not isinstance(value, int | float) or isinstance(value, bool):
        return False
    return float(value) >= bound if at_least else float(value) <= bound


def _usable_number(row: dict[str, Any], field: str) -> float | None:
    value = row.get(field)
    return float(value) if isinstance(value, int | float) and not isinstance(value, bool) else None


def _group_totals(attempt_rows: list[dict[str, Any]]) -> dict[str, object]:
    settled = [row for row in attempt_rows if row.get(sm.TOKEN_DELTA_FIELD) is not True]
    unmeasured = sum(sm.NOT_MEASURED in (row.get("tokens_in"), row.get("tokens_out")) for row in attempt_rows)
    clean = sum(row.get("exit_class") in sm.CLEAN_EXIT_CLASSES for row in settled)
    wall = {f: sum(v for r in attempt_rows if (v := _usable_number(r, f)) is not None) for f in _WALL_TIME_FIELDS}
    return {
        "attempts": len(settled),
        "seconds": sum(s[1] - s[0] for r in attempt_rows if (s := _row_span(r)) is not None),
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


def _timed_rows(rows: list[dict[str, Any]], kind: str) -> list[dict[str, Any]]:
    timed = [r for r in rows if r.get("kind") == kind and _row_span(r) is not None]
    return sorted(timed, key=lambda r: (r["started_at"], r["ended_at"]))


def _seconds_counted_once(
    timed_rows: list[dict[str, Any]], since: float | None, until: float | None
) -> list[tuple[dict[str, Any], float]]:
    w_start, w_end, counted_until = (
        (-math.inf if since is None else since),
        (math.inf if until is None else until),
        -math.inf,
    )
    counted: list[tuple[dict[str, Any], float]] = []
    for row in timed_rows:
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
    for row in _timed_rows(rows, sm.SLOT_IDLE_ROW):
        by_slot.setdefault(str(row.get("slot_id", "")), []).append(row)
    return {
        slot_id: _slot_idle_totals(counted)
        for slot_id in sorted(by_slot)
        if (counted := _seconds_counted_once(by_slot[slot_id], since, until))
    }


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


def _failure_markers(rows: list[dict[str, Any]]) -> tuple[dict[str, list[float]], list[float]]:
    by_slot: dict[str, list[float]] = {}
    all_markers: list[float] = []
    for row in rows:
        if row.get("kind") != sm.SLOT_MISSING_ROW or row.get("reason") not in _FAILURE_MARKER_REASONS:
            continue
        if (span := _row_span(row)) is not None and abs(span[1] - span[0]) <= _EPSILON:
            by_slot.setdefault(str(row.get("slot_id", "")), []).append(span[0])
            all_markers.append(span[0])
    return {s: sorted(ts) for s, ts in by_slot.items()}, sorted(all_markers)


def _truncate_at_markers(spans: list[Span], markers: list[float]) -> list[Span]:
    if not spans or not markers:
        return spans
    return _merge_spans(
        [(s, cut) for s, e in spans if (cut := next((m for m in markers if s + _EPSILON < m < e - _EPSILON), e)) > s]
    )


def _trim_gaps_after_recorded(gap_spans: list[Span], recorded_spans: list[Span]) -> list[Span]:
    if not gap_spans or not recorded_spans:
        return gap_spans
    trimmed: list[Span] = []
    for g_start, g_end in gap_spans:
        start = max(
            (r_end for r_start, r_end in recorded_spans if r_start < g_end and g_start < r_end < g_end), default=g_start
        )
        if g_end > start:
            trimmed.append((start, g_end))
    return _merge_spans(trimmed)


def _slot_time_bounds(
    rows: list[dict[str, Any]], since: float | None, until: float | None
) -> tuple[float | None, float | None, float | None]:
    timed = [
        s for r in rows if r.get("kind") in _SLOT_TIME_ROW_KINDS and (s := _row_span(r)) is not None and s[1] >= s[0]
    ]
    earliest, latest = min((s for s, _ in timed), default=None), max((e for _, e in timed), default=None)
    return (since if since is not None else earliest), (until if until is not None else latest), earliest


def _has_missing_row_in_window(
    rows: list[dict[str, Any]], window_start: float | None, window_end: float | None
) -> bool:
    for row in rows:
        if row.get("kind") != sm.SLOT_MISSING_ROW or (span := _row_span(row)) is None or span[1] < span[0]:
            continue
        if window_start is None or window_end is None:
            return True
        if (
            span[1] > window_start and span[0] < window_end
            if span[1] > span[0]
            else window_start <= span[0] <= window_end
        ):
            return True
    return False


def _slot_earliest(rows: list[dict[str, Any]], attempt_rows: list[dict[str, Any]]) -> dict[str, float | None]:
    earliest: dict[str, float | None] = {}
    for row in rows:
        if row.get("kind") in _PER_SLOT_ROW_KINDS and (span := _row_span(row)) is not None and span[1] >= span[0]:
            slot_id = str(row.get("slot_id", ""))
            prev = earliest.get(slot_id)
            earliest[slot_id] = span[0] if prev is None else min(prev, span[0])
    if not earliest:
        for row in attempt_rows:
            if row.get("slot_id"):
                earliest.setdefault(str(row["slot_id"]), None)
    return earliest


def _per_slot_time(
    rows: list[dict[str, Any]],
    attempt_rows: list[dict[str, Any]],
    bounds: Span,
    gap_spans: list[Span],
    *,
    log_covers_start: bool,
) -> dict[str, dict[str, float]]:
    w_start, w_end = bounds
    running_by_slot, idle_by_slot = _spans_by_slot(rows, sm.SLOT_RUNNING_ROW), _spans_by_slot(rows, sm.SLOT_IDLE_ROW)
    disabled_by_slot = _spans_by_slot(rows, sm.SLOT_DISABLED_ROW)
    missing_by_slot = _spans_by_slot(rows, sm.SLOT_MISSING_ROW)
    markers_by_slot, _ = _failure_markers(rows)
    per_slot: dict[str, dict[str, float]] = {}
    for slot_id, slot_earliest in sorted(_slot_earliest(rows, attempt_rows).items()):
        late_start = log_covers_start and slot_earliest is not None and slot_earliest > w_start + _EPSILON
        slot_start = min(w_end, slot_earliest) if late_start and slot_earliest is not None else w_start
        slot_markers = markers_by_slot.get(slot_id, [])
        disabled_spans = _clip_spans(disabled_by_slot.get(slot_id, []), w_start, w_end)
        raw_run = _truncate_at_markers(running_by_slot.get(slot_id, []), slot_markers)
        running_spans = _clip_spans(raw_run, w_start, w_end)
        base_enabled = _subtract_spans([(slot_start, w_end)] if w_end > slot_start else [], disabled_spans)
        slot_window = _span_seconds(_merge_spans([*base_enabled, *running_spans]))
        if slot_window <= _EPSILON and not running_spans and not missing_by_slot.get(slot_id):
            continue
        idle_raw = _clip_spans(_truncate_at_markers(idle_by_slot.get(slot_id, []), slot_markers), slot_start, w_end)
        idle_spans = _subtract_spans(idle_raw, _merge_spans([*running_spans, *disabled_spans]))
        occupied = _merge_spans([*running_spans, *idle_spans, *disabled_spans])
        slot_gap_spans = _subtract_spans(_clip_spans(gap_spans, slot_start, w_end), occupied)
        run_s, idle_s, gap_s = _span_seconds(running_spans), _span_seconds(idle_spans), _span_seconds(slot_gap_spans)
        missing_raw = slot_window - math.fsum((gap_s, run_s, idle_s))
        per_slot[slot_id] = {
            "idle_seconds": idle_s,
            "running_seconds": run_s,
            "no_orchestrator_seconds": gap_s,
            "missing_seconds": 0.0 if missing_raw <= _EPSILON else missing_raw,
            "window_seconds": slot_window,
        }
    return per_slot


def _slot_time_summary(
    rows: list[dict[str, Any]], attempt_rows: list[dict[str, Any]], ctx: _SlotTimeContext
) -> dict[str, object]:
    w_start, w_end, earliest = _slot_time_bounds(rows, ctx.since, ctx.until)
    starts_after = (
        False
        if ctx.since is None
        else ((ctx.until is None or ctx.until > ctx.since) if earliest is None else earliest > ctx.since + _EPSILON)
    )
    if w_start is not None and w_end is not None and w_end > w_start:
        _, all_markers = _failure_markers(rows)
        recorded = [
            s
            for kind in (sm.SLOT_RUNNING_ROW, sm.SLOT_IDLE_ROW)
            for spans in _spans_by_slot(rows, kind).values()
            for s in spans
        ]
        raw_gaps = [(float(r["started_at"]), float(r["ended_at"])) for r in _timed_rows(rows, sm.ORCHESTRATOR_GAP_ROW)]
        trimmed_gaps = _trim_gaps_after_recorded(_truncate_at_markers(raw_gaps, all_markers), recorded)
        gap_spans, window_seconds = _clip_spans(trimmed_gaps, w_start, w_end), w_end - w_start
        per_slot = _per_slot_time(rows, attempt_rows, (w_start, w_end), gap_spans, log_covers_start=not starts_after)
    else:
        gap_spans, window_seconds, per_slot = [], 0.0, {}
    incomplete = any(
        (
            ctx.unreadable,
            ctx.malformed_lines > 0,
            starts_after,
            _has_missing_row_in_window(rows, w_start, w_end),
            any(totals["missing_seconds"] > 0.0 for totals in per_slot.values()),
        )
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
        for row in rows
        if row.get("kind") == sm.STAGE_ATTEMPT_ROW
        and _meets_bound(row.get("started_at"), since, at_least=True)
        and _meets_bound(row.get("ended_at"), until, at_least=False)
    ]
    projected = project_slot_time_rows(rows)
    gaps = _seconds_counted_once(_timed_rows(projected, sm.ORCHESTRATOR_GAP_ROW), since, until)
    ctx = _SlotTimeContext(since, until, malformed_lines, unreadable)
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
        "slot_time": _slot_time_summary(projected, attempt_rows, ctx),
    }
