from __future__ import annotations

from collections.abc import Mapping
from typing import Any

# why: a sub-intent has no scope; it carries the root intent's approved scope under root_scope.
_SCOPE_BOUND_KEYS = ("scope", "root_scope")


def _non_empty_list(intent_data: Mapping[str, Any] | None, key: str) -> list[Any] | None:
    value = (intent_data or {}).get(key)
    return list(value) if isinstance(value, list) and value else None


def intent_scope_bound(intent_data: Mapping[str, Any] | None) -> list[Any] | None:
    for key in _SCOPE_BOUND_KEYS:
        if (bound := _non_empty_list(intent_data, key)) is not None:
            return bound
    return None


def inherited_root_scope(intent_data: Mapping[str, Any] | None) -> list[Any] | None:
    if _non_empty_list(intent_data, "scope") is not None:
        return None
    return _non_empty_list(intent_data, "root_scope")
