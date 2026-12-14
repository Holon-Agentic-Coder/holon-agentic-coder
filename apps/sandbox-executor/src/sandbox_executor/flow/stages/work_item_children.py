from __future__ import annotations

from typing import Any

from sandbox_executor.flow.child_progress import PROGRESS_KEY

WORK_ITEM_CLOSE_FIELD = "work_item_close"


def _marks_the_issue_closed(payload: dict[str, Any], entry: dict[str, Any]) -> bool:
    return int(entry["index"]) >= len(payload[PROGRESS_KEY])


def propagate_work_item(
    context_data: dict[str, Any], child_data: dict[str, Any], payload: dict[str, Any], entry: dict[str, Any]
) -> None:
    work_item = context_data.get("work_item")
    if work_item is None:
        return
    child_data["work_item"] = work_item
    child_data[WORK_ITEM_CLOSE_FIELD] = _marks_the_issue_closed(payload, entry)
