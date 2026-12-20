from __future__ import annotations

import re
from collections.abc import Mapping

from sandbox_executor.touch_set import TouchSet, TouchSetEntry
from sandbox_executor.touch_set_overlap import broad_entries

_NEW_SUFFIX_RE = re.compile(r"\s+\(new\)$", re.IGNORECASE)


def _clean_scope_entry(entry: str) -> str:
    return _NEW_SUFFIX_RE.sub("", entry.strip()).strip()


def is_file_scoped_intent(intent_data: Mapping | None) -> bool:
    if not isinstance(intent_data, Mapping):
        return False
    scope = intent_data.get("scope")
    if not isinstance(scope, list) or not scope or not all(isinstance(item, str) for item in scope):
        return False
    cleaned = [_clean_scope_entry(item) for item in scope]
    if not all(cleaned):
        return False
    return not broad_entries(TouchSet(tuple(TouchSetEntry(path) for path in cleaned)))


def reject_broad_entries_for_file_scope(touch_set: TouchSet, intent_data: Mapping | None) -> None:
    if (broad := broad_entries(touch_set)) and is_file_scoped_intent(intent_data):
        joined = ", ".join(broad)
        raise ValueError(
            f"the plan's touch set collapses a file-scoped intent into folder or wildcard entries ({joined}); "
            "list concrete file paths instead"
        )
