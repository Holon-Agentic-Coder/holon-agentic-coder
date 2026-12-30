from __future__ import annotations

import statistics
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

NOT_MEASURED = "not_measured"
TOKEN_FIELDS: tuple[str, ...] = ("tokens_in", "tokens_out", "tokens_cached_read", "tokens_cache_write")
_BUCKETS = ("model_wait", "read", "search", "edit", "shell", "test_run", "idle")


def _map(val: Any) -> Mapping[str, Any]:
    return val if isinstance(val, Mapping) else {}


def _as_float(val: Any) -> float | None:
    return float(val) if not isinstance(val, bool) and isinstance(val, (int, float)) and val >= 0 else None


def _as_int(val: Any) -> int | None:
    return val if not isinstance(val, bool) and isinstance(val, int) and val >= 0 else None


def _collect_stage_samples(stage_rows: Sequence[Mapping[str, Any]]) -> dict[str, list[float]]:
    samples: dict[str, list[float]] = {b: [] for b in _BUCKETS}
    for row in stage_rows:
        for b, key in (("model_wait", "model_wait_seconds"), ("idle", "idle_seconds")):
            if (val := _as_float(row.get(key))) is not None:
                samples[b].append(val)
        for tc in row.get("tool_calls") or ():
            m = _map(tc)
            if (k := m.get("kind")) in samples and (d := _as_float(m.get("duration_seconds"))) is not None:
                samples[str(k)].append(d)
    return samples


def _complete_token_sum(turn_rows: Sequence[Mapping[str, Any]], token_field: str) -> int | str:
    counts = [count for row in turn_rows if (count := _as_int(row.get(token_field))) is not None]
    return sum(counts) if turn_rows and len(counts) == len(turn_rows) else NOT_MEASURED


def _named_model(model: Any) -> str:
    return model if isinstance(model, str) and model.strip() else NOT_MEASURED


def _counts_by_model(turn_row: Mapping[str, Any]) -> dict[str, Mapping[str, Any]]:
    reported = _map(turn_row.get("tokens_by_model"))
    if not any(isinstance(counts, Mapping) for counts in reported.values()):
        return {_named_model(turn_row.get("model")): turn_row}
    # why: the counts of a turn that used several models add those models up, so each model takes its own share.
    return {_named_model(model): _map(counts) for model, counts in reported.items()}


def _model_token_figures(model: str, model_rows: Sequence[Mapping[str, Any]]) -> dict[str, int | str]:
    # why: turns that name no model may come from different models, so their counts are never added up.
    summable_rows = model_rows if model != NOT_MEASURED else ()
    return {"turns": len(model_rows), **{field: _complete_token_sum(summable_rows, field) for field in TOKEN_FIELDS}}


def _tokens_by_model(stage_rows: Sequence[Mapping[str, Any]]) -> dict[str, dict[str, int | str]]:
    rows_by_model: dict[str, list[Mapping[str, Any]]] = {}
    for row in stage_rows:
        for model, counts in _counts_by_model(row).items():
            rows_by_model.setdefault(model, []).append(counts)
    return {model: _model_token_figures(model, model_rows) for model, model_rows in rows_by_model.items()}


def _summarise_stage(stage_rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    wall = round(sum(v for r in stage_rows if (v := _as_float(r.get("wall_seconds"))) is not None), 6)
    totals = {b: round(sum(vs), 6) for b, vs in _collect_stage_samples(stage_rows).items() if vs}
    buckets: dict[str, Any] = {b: {"seconds": NOT_MEASURED, "percent": NOT_MEASURED} for b in _BUCKETS}
    for b, secs in totals.items():
        buckets[b] = {"seconds": secs, "percent": round(secs / wall * 100.0, 2) if wall > 0 else NOT_MEASURED}
    return {
        "turns": len(stage_rows),
        "wall_seconds": wall,
        "tokens_in": _complete_token_sum(stage_rows, "tokens_in"),
        "tokens_out": _complete_token_sum(stage_rows, "tokens_out"),
        "buckets": buckets,
        "largest_bucket": max(totals, key=lambda k: totals[k]) if totals else NOT_MEASURED,
        "tokens_by_model": _tokens_by_model(stage_rows),
    }


def _cycle_signals(row: Mapping[str, Any]) -> tuple[float, bool, list[Mapping[str, Any]]]:
    tool_kinds = [_map(tc).get("kind") for tc in (row.get("tool_calls") or ())]
    test_runs = [tr for tr in (row.get("test_runs") or ()) if isinstance(tr, Mapping)]
    return _as_float(row.get("wall_seconds")) or 0.0, bool(row.get("edits")) or "edit" in tool_kinds, test_runs


def _summarise_cycles(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    durations, first_green, elapsed, c_wall, active, saw_edit = [], None, 0.0, 0.0, False, False
    for row in rows:
        wall, has_edit, trs = _cycle_signals(row)
        elapsed += wall
        active, c_wall, saw_edit = (True, wall, has_edit) if not active else (True, c_wall + wall, saw_edit or has_edit)
        if saw_edit and trs:
            durations.append(round(c_wall, 6))
            active, c_wall, saw_edit = False, 0.0, False
        if first_green is None and any(tr.get("passed") is True for tr in trs):
            first_green = round(elapsed, 6)
    return {
        "cycle_count": len(durations),
        "median_cycle_seconds": round(statistics.median(durations), 6) if durations else NOT_MEASURED,
        "time_to_first_green_seconds": first_green if first_green is not None else NOT_MEASURED,
    }


def summarise_flow_observability(rows: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    grouped: dict[str, list[Mapping[str, Any]]] = {}
    for row in (row_list := list(rows)):
        grouped.setdefault(str(row.get("stage") or "turn"), []).append(row)
    return {"stages": {s: _summarise_stage(r) for s, r in grouped.items()}, "cycles": _summarise_cycles(row_list)}
