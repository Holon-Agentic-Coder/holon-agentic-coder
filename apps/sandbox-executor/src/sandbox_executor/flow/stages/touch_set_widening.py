from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from sandbox_executor.intent_refresh import (
    ENGINE_RECORDED_STAGE_KEY,
    SCOPE_EXPANSION_FIELD,
    is_engine_recorded_expansion,
    listed_expansion_path,
)

_EXECUTE_WIDENING_STAGE = "execute"
_PLAN_WIDENING_STAGE = "plan"


def _widening_entries(paths: Iterable[str], reason: str, stage: str) -> list[dict[str, str]]:
    return [{"path": path, "reason": reason, ENGINE_RECORDED_STAGE_KEY: stage} for path in paths]


def _stored_expansions(intent_data: Mapping[str, Any] | None) -> list[Any]:
    stored = (intent_data or {}).get(SCOPE_EXPANSION_FIELD)
    if isinstance(stored, list):
        return list(stored)
    return [] if stored is None else [stored]


def _record_scope_expansion(intent_data: dict[str, Any], entries: Sequence[Mapping[str, str]]) -> None:
    expansions = _stored_expansions(intent_data)
    listed = {listed_expansion_path(item) for item in expansions}
    for entry in entries:
        if listed_expansion_path(entry) not in listed:
            listed.add(listed_expansion_path(entry))
            expansions.append(dict(entry))
    intent_data[SCOPE_EXPANSION_FIELD] = expansions


def _follows_touch_set_violation(intent_data: Mapping[str, Any] | None) -> bool:
    return any(
        is_engine_recorded_expansion(item) and item.get(ENGINE_RECORDED_STAGE_KEY) == _EXECUTE_WIDENING_STAGE
        for item in _stored_expansions(intent_data)
    )
