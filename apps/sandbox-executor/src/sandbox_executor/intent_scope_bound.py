from __future__ import annotations

from collections.abc import Mapping
from typing import Any


def _non_empty_list(intent_data: Mapping[str, Any] | None, key: str) -> list[Any] | None:
    value = (intent_data or {}).get(key)
    return list(value) if isinstance(value, list) and value else None


def intent_scope_bound(intent_data: Mapping[str, Any] | None) -> list[Any] | None:
    # why: a sub-intent has no scope; it carries the root intent's approved scope under root_scope.
    return _non_empty_list(intent_data, "scope") or _non_empty_list(intent_data, "root_scope")


def inherited_root_scope(intent_data: Mapping[str, Any] | None) -> list[Any] | None:
    if _non_empty_list(intent_data, "scope") is not None:
        return None
    return _non_empty_list(intent_data, "root_scope")
