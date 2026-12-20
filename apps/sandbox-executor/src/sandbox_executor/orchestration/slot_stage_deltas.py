from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any


def _integer_count(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _recorded_count(rows: list[Mapping[str, Any]], card_id: str, stage: str, field: str) -> int:
    values = (row.get(field) for row in rows if row.get("card_id") == card_id and row.get("stage") == stage)
    return sum(_integer_count(value) or 0 for value in values)


def _stage_totals(entry: object) -> tuple[int, int] | None:
    if not isinstance(entry, Mapping):
        return None
    tokens_in, tokens_out = _integer_count(entry.get("tokens_in")), _integer_count(entry.get("tokens_out"))
    if tokens_in is None or tokens_out is None:
        return None
    return tokens_in, tokens_out


def stage_token_deltas(
    flow_state: Mapping[str, Any], recorded_rows: Iterable[Mapping[str, Any]], card_id: str
) -> dict[str, tuple[int, int]]:
    stage_totals = flow_state.get("stage_token_totals")
    if not isinstance(stage_totals, Mapping):
        return {}
    rows = list(recorded_rows)
    deltas: dict[str, tuple[int, int]] = {}
    for stage, entry in stage_totals.items():
        totals = _stage_totals(entry) if isinstance(stage, str) else None
        if totals is None:
            continue
        delta_in = max(totals[0] - _recorded_count(rows, card_id, stage, "tokens_in"), 0)
        delta_out = max(totals[1] - _recorded_count(rows, card_id, stage, "tokens_out"), 0)
        if delta_in or delta_out:
            deltas[stage] = (delta_in, delta_out)
    return deltas
