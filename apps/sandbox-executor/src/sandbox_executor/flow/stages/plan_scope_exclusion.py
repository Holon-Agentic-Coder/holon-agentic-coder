from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from sandbox_executor.intent_payload_rules import scope_path
from sandbox_executor.touch_set import TouchSetEntry, entry_matches, normalise_touch_path

_EXCLUDED_LIST_NAMES = ("out_of_scope", "reserved")


@dataclass(frozen=True)
class _ExcludedEntry:
    path: str
    listed_in: str


def _excluded_entries(intent_data: Mapping[str, Any] | None) -> tuple[_ExcludedEntry, ...]:
    found: list[_ExcludedEntry] = []
    for list_name in _EXCLUDED_LIST_NAMES:
        raw_list = (intent_data or {}).get(list_name)
        for raw in raw_list if isinstance(raw_list, list) else ():
            if isinstance(raw, str) and (clean := normalise_touch_path(scope_path(raw))):
                found.append(_ExcludedEntry(clean, list_name))
    return tuple(found)


def _exclusion_refusal(path: str, excluded: Sequence[_ExcludedEntry]) -> str | None:
    for entry in excluded:
        if entry_matches(TouchSetEntry(entry.path), path):
            return f"{normalise_touch_path(path)} matched the intent's {entry.listed_in} list; excluded by the intent"
    return None


def _scope_violations(
    paths: Sequence[str], allowed: Sequence[TouchSetEntry], excluded: Sequence[_ExcludedEntry]
) -> list[str]:
    violations: list[str] = []
    for path in paths:
        refusal = _exclusion_refusal(path, excluded)
        if refusal is not None:
            violations.append(refusal)
        elif not any(entry_matches(entry, path) for entry in allowed):
            violations.append(path)
    return violations
