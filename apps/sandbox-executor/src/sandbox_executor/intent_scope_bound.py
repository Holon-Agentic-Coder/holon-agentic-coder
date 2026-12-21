from __future__ import annotations

from collections.abc import Mapping
from typing import Any

# why: a sub-intent has no scope; it carries the root intent's approved scope under root_scope.
_SCOPE_BOUND_KEYS = ("scope", "root_scope")


def intent_scope_bound(intent_data: Mapping[str, Any] | None) -> list[Any] | None:
    for key in _SCOPE_BOUND_KEYS:
        bound = (intent_data or {}).get(key)
        if isinstance(bound, list) and bound:
            return list(bound)
    return None
