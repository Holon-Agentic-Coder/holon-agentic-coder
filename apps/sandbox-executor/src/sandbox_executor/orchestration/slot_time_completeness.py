from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

import sandbox_executor.orchestration.stage_metrics as sm

_PER_SLOT_ROW_KINDS = frozenset({sm.SLOT_IDLE_ROW, sm.SLOT_RUNNING_ROW, sm.SLOT_MISSING_ROW, sm.SLOT_DISABLED_ROW})
_SLOT_TIME_ROW_KINDS = _PER_SLOT_ROW_KINDS | frozenset({sm.ORCHESTRATOR_GAP_ROW})
_FAILURE_MARKER_REASONS = frozenset({"observation_write_failed", "measuring_failed"})
_EPSILON = 1e-9
Span = tuple[float, float]


@dataclass(frozen=True)
class SlotTimeContext:
    since: float | None
    until: float | None
    malformed_lines: int
    unreadable: bool
    now: float | None = None


@dataclass(frozen=True)
class _WindowBounds:
    start: float | None
    end: float | None
    earliest: float | None
    starts_after: bool
    stopped_span: Span | None
    unaccounted: list[dict[str, object]]


@dataclass(frozen=True)
class _SlotSpanIndex:
    running: dict[str, list[Span]]
    idle: dict[str, list[Span]]
    disabled: dict[str, list[Span]]
    missing: dict[str, list[Span]]
    markers: dict[str, list[float]]


@dataclass(frozen=True)
class _SlotAccountingInput:
    bounds: Span
    gap_spans: list[Span]
    stopped_span: Span | None
    index: _SlotSpanIndex


def usable_number(row: dict[str, Any], field: str) -> float | None:
    value = row.get(field)
    return float(value) if isinstance(value, int | float) and not isinstance(value, bool) else None


def row_span(row: dict[str, Any]) -> Span | None:
    start, end = usable_number(row, "started_at"), usable_number(row, "ended_at")
    return None if start is None or end is None else (start, end)


def timed_rows(rows: list[dict[str, Any]], kind: str) -> list[dict[str, Any]]:
    timed = [r for r in rows if r.get("kind") == kind and row_span(r) is not None]
    return sorted(timed, key=lambda r: (r["started_at"], r["ended_at"]))


def merge_spans(spans: list[Span]) -> list[Span]:
    merged: list[Span] = []
    for start, end in sorted((s, e) for s, e in spans if e > s):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def clip_spans(spans: list[Span], window_start: float, window_end: float) -> list[Span]:
    clipped = [(max(start, window_start), min(end, window_end)) for start, end in spans]
    return merge_spans(clipped)


def subtract_spans(base: list[Span], cut: list[Span]) -> list[Span]:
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
        if cursor < end:
            remaining.append((cursor, end))
    return remaining


def span_seconds(spans: list[Span]) -> float:
    durations = [end - start for start, end in spans]
    return math.fsum(durations)


def _spans_by_slot(rows: list[dict[str, Any]], kind: str) -> dict[str, list[Span]]:
    grouped: dict[str, list[Span]] = {}
    for row in rows:
        if row.get("kind") == kind and (span := row_span(row)) is not None and span[1] > span[0]:
            grouped.setdefault(str(row.get("slot_id", "")), []).append(span)
    return grouped


def _failure_markers(rows: list[dict[str, Any]]) -> tuple[dict[str, list[float]], list[float]]:
    by_slot: dict[str, list[float]] = {}
    all_markers: list[float] = []
    for row in rows:
        if row.get("kind") != sm.SLOT_MISSING_ROW or row.get("reason") not in _FAILURE_MARKER_REASONS:
            continue
        if (span := row_span(row)) is not None and abs(span[1] - span[0]) <= _EPSILON:
            by_slot.setdefault(str(row.get("slot_id", "")), []).append(span[0])
            all_markers.append(span[0])
    return {s: sorted(ts) for s, ts in by_slot.items()}, sorted(all_markers)


def _truncate_at_markers(spans: list[Span], markers: list[float]) -> list[Span]:
    if not spans or not markers:
        return spans
    return merge_spans(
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
    return merge_spans(trimmed)


def effective_allowed_silence(rows: list[dict[str, Any]]) -> float:
    allowed = sm.DEFAULT_ALLOWED_SILENCE_SECONDS
    for row in rows:
        if row.get("kind") in _SLOT_TIME_ROW_KINDS:
            value = usable_number(row, sm.ALLOWED_GAP_FIELD)
            if value is not None and math.isfinite(value) and value > 0.0:
                allowed = value
    return allowed


def _stretch_entry(kind: str, start: float, end: float, **extra: object) -> dict[str, object]:
    return {"kind": kind, "started_at": start, "ended_at": end, "seconds": end - start, **extra}


def _stopped_entry(w_start: float | None, latest: float, end: float) -> tuple[Span | None, list[dict[str, object]]]:
    stopped_start = max(w_start, latest) if w_start is not None else latest
    if end <= stopped_start:
        return None, []
    return (stopped_start, end), [_stretch_entry("orchestrator_stopped", stopped_start, end)]


def _resolve_end_bound(
    ctx: SlotTimeContext, w_start: float | None, latest: float | None, allowed_silence: float
) -> tuple[float | None, Span | None, list[dict[str, object]]]:
    if ctx.until is not None:
        if latest is not None and ctx.until - latest > sm.CLOCK_NOISE_TOLERANCE_SECONDS:
            stopped_span, entries = _stopped_entry(w_start, latest, ctx.until)
            return ctx.until, stopped_span, entries
        if latest is None and ctx.since is not None and ctx.until - ctx.since > sm.CLOCK_NOISE_TOLERANCE_SECONDS:
            return ctx.until, None, [_stretch_entry("window_start_unrecorded", ctx.since, ctx.until)]
        return ctx.until, None, []
    if ctx.now is not None and latest is not None and ctx.now - latest > allowed_silence:
        stopped_span, entries = _stopped_entry(w_start, latest, ctx.now)
        return ctx.now, stopped_span, entries
    return latest, None, []


def slot_time_bounds(rows: list[dict[str, Any]], ctx: SlotTimeContext, allowed_silence: float) -> _WindowBounds:
    timed = [
        s for r in rows if r.get("kind") in _SLOT_TIME_ROW_KINDS and (s := row_span(r)) is not None and s[1] >= s[0]
    ]
    earliest, latest = min((s for s, _ in timed), default=None), max((e for _, e in timed), default=None)
    w_start = ctx.since if ctx.since is not None else earliest
    w_end, stopped_span, unaccounted = _resolve_end_bound(ctx, w_start, latest, allowed_silence)
    starts_after = False
    if ctx.since is not None:
        if earliest is None:
            starts_after = ctx.until is None or ctx.until > ctx.since + sm.CLOCK_NOISE_TOLERANCE_SECONDS
        elif earliest > ctx.since + sm.CLOCK_NOISE_TOLERANCE_SECONDS:
            starts_after = True
            end_bound = earliest if w_end is None else min(w_end, earliest)
            if end_bound > ctx.since:
                unaccounted.append(_stretch_entry("window_start_unrecorded", ctx.since, end_bound))
    return _WindowBounds(w_start, w_end, earliest, starts_after, stopped_span, unaccounted)


def _missing_row_entries(
    rows: list[dict[str, Any]], window_start: float | None, window_end: float | None
) -> list[dict[str, object]]:
    entries: list[dict[str, object]] = []
    for row in rows:
        if row.get("kind") != sm.SLOT_MISSING_ROW or (span := row_span(row)) is None or span[1] < span[0]:
            continue
        slot_id, reason = str(row.get("slot_id", "")), str(row.get("reason", ""))
        if window_start is None or window_end is None:
            s, e = span
        elif span[1] > span[0] and span[1] > window_start and span[0] < window_end:
            s, e = max(span[0], window_start), min(span[1], window_end)
        elif span[1] == span[0] and window_start <= span[0] <= window_end:
            s, e = span
        else:
            continue
        entries.append(_stretch_entry("slot_missing", s, e, slot_id=slot_id, reason=reason))
    return entries


def _slot_earliest(rows: list[dict[str, Any]], attempt_rows: list[dict[str, Any]]) -> dict[str, float | None]:
    earliest: dict[str, float | None] = {}
    for row in rows:
        if row.get("kind") in _PER_SLOT_ROW_KINDS and (span := row_span(row)) is not None and span[1] >= span[0]:
            slot_id = str(row.get("slot_id", ""))
            prev = earliest.get(slot_id)
            earliest[slot_id] = span[0] if prev is None else min(prev, span[0])
    if not earliest:
        earliest = {str(r["slot_id"]): None for r in attempt_rows if r.get("slot_id")}
    return earliest


def _account_one_slot(
    slot_id: str, slot_earliest: float | None, data: _SlotAccountingInput
) -> tuple[dict[str, float] | None, list[dict[str, object]]]:
    w_start, w_end = data.bounds
    if slot_earliest is not None and slot_earliest >= w_end:
        return None, []
    markers = data.index.markers.get(slot_id, [])
    disabled = clip_spans(data.index.disabled.get(slot_id, []), w_start, w_end)
    running = clip_spans(_truncate_at_markers(data.index.running.get(slot_id, []), markers), w_start, w_end)
    expected = merge_spans([*subtract_spans([(w_start, w_end)], disabled), *running])
    slot_window = span_seconds(expected)
    clipped_missing = clip_spans(data.index.missing.get(slot_id, []), w_start, w_end)
    if slot_window <= _EPSILON and not running and not clipped_missing:
        return None, []
    idle_raw = clip_spans(_truncate_at_markers(data.index.idle.get(slot_id, []), markers), w_start, w_end)
    idle = subtract_spans(idle_raw, merge_spans([*running, *disabled]))
    occupied = merge_spans([*running, *idle, *disabled])
    slot_gaps = subtract_spans(clip_spans(data.gap_spans, w_start, w_end), occupied)
    # why: judge clock-noise tolerance per uncovered interval so sub-second drift across passes never accumulates
    missing = [
        (s, e)
        for s, e in subtract_spans(expected, merge_spans([*occupied, *slot_gaps]))
        if e - s > sm.CLOCK_NOISE_TOLERANCE_SECONDS
    ]
    unaccounted: list[dict[str, object]] = []
    explained: list[Span] = list(clipped_missing)
    if slot_earliest is not None and slot_earliest > w_start + sm.CLOCK_NOISE_TOLERANCE_SECONDS:
        for s, e in clip_spans(missing, w_start, min(w_end, slot_earliest)):
            if e - s > sm.CLOCK_NOISE_TOLERANCE_SECONDS:
                explained.append((s, e))
                unaccounted.append(
                    _stretch_entry("slot_recorded_late", s, e, slot_id=slot_id, recorded_from=slot_earliest)
                )
    if data.stopped_span is not None:
        explained.append(data.stopped_span)
    for gap_start, gap_end in subtract_spans(missing, merge_spans(explained)):
        if gap_end - gap_start > sm.CLOCK_NOISE_TOLERANCE_SECONDS:
            unaccounted.append(_stretch_entry("slot_gap", gap_start, gap_end, slot_id=slot_id))
    return {
        "idle_seconds": span_seconds(idle),
        "running_seconds": span_seconds(running),
        "no_orchestrator_seconds": span_seconds(slot_gaps),
        "missing_seconds": span_seconds(missing),
        "window_seconds": slot_window,
    }, unaccounted


def _per_slot_time(
    rows: list[dict[str, Any]],
    attempt_rows: list[dict[str, Any]],
    bounds: Span,
    gap_spans: list[Span],
    stopped_span: Span | None,
) -> tuple[dict[str, dict[str, float]], list[dict[str, object]]]:
    markers_by_slot, _ = _failure_markers(rows)
    index = _SlotSpanIndex(
        _spans_by_slot(rows, sm.SLOT_RUNNING_ROW),
        _spans_by_slot(rows, sm.SLOT_IDLE_ROW),
        _spans_by_slot(rows, sm.SLOT_DISABLED_ROW),
        _spans_by_slot(rows, sm.SLOT_MISSING_ROW),
        markers_by_slot,
    )
    accounting_input = _SlotAccountingInput(bounds, gap_spans, stopped_span, index)
    per_slot: dict[str, dict[str, float]] = {}
    unaccounted: list[dict[str, object]] = []
    for slot_id, earliest in sorted(_slot_earliest(rows, attempt_rows).items()):
        totals, slot_unaccounted = _account_one_slot(slot_id, earliest, accounting_input)
        if totals is not None:
            per_slot[slot_id] = totals
        unaccounted.extend(slot_unaccounted)
    return per_slot, unaccounted


def _unaccounted_sort_key(entry: dict[str, object]) -> tuple[float, float, str, str, str]:
    s, e = entry["started_at"], entry["ended_at"]
    return (
        float(s) if isinstance(s, int | float) else 0.0,
        float(e) if isinstance(e, int | float) else 0.0,
        str(entry.get("kind", "")),
        str(entry.get("slot_id", "")),
        str(entry.get("reason", "")),
    )


def summarise_slot_time(
    rows: list[dict[str, Any]], attempt_rows: list[dict[str, Any]], ctx: SlotTimeContext
) -> dict[str, object]:
    wb = slot_time_bounds(rows, ctx, effective_allowed_silence(rows))
    unaccounted = list(wb.unaccounted)
    if wb.start is not None and wb.end is not None and wb.end > wb.start:
        _, all_markers = _failure_markers(rows)
        recorded = [
            s
            for k in (sm.SLOT_RUNNING_ROW, sm.SLOT_IDLE_ROW)
            for spans in _spans_by_slot(rows, k).values()
            for s in spans
        ]
        raw_gaps = [(float(r["started_at"]), float(r["ended_at"])) for r in timed_rows(rows, sm.ORCHESTRATOR_GAP_ROW)]
        trimmed = _trim_gaps_after_recorded(_truncate_at_markers(raw_gaps, all_markers), recorded)
        gap_spans, window_seconds = clip_spans(trimmed, wb.start, wb.end), wb.end - wb.start
        per_slot, slot_unaccounted = _per_slot_time(rows, attempt_rows, (wb.start, wb.end), gap_spans, wb.stopped_span)
        unaccounted.extend(slot_unaccounted)
    else:
        gap_spans, window_seconds, per_slot = [], 0.0, {}
    unaccounted.extend(_missing_row_entries(rows, wb.start, wb.end))
    unaccounted.sort(key=_unaccounted_sort_key)
    has_missing = any(totals["missing_seconds"] > 0.0 for totals in per_slot.values())
    incomplete = ctx.unreadable or ctx.malformed_lines > 0 or wb.starts_after or bool(unaccounted) or has_missing
    return {
        "incomplete": incomplete,
        "malformed_lines": ctx.malformed_lines,
        "window_seconds": window_seconds,
        "no_orchestrator_seconds": span_seconds(gap_spans),
        "per_slot": per_slot,
        "unaccounted": unaccounted,
    }
