from __future__ import annotations

import json
import re
from pathlib import Path

from sandbox_executor.orchestration import SlotQueueItem

# why: slot_ids become lease file names on shared hosts, so queue rows may only carry plain tokens
_SAFE_SLOT_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")


class _InvalidQueueError(Exception):
    pass


def _queue_item(index: int, row: object) -> SlotQueueItem:
    if not isinstance(row, dict):
        raise _InvalidQueueError(f"row {index} must be an object, got {type(row).__name__}: {row!r}")
    slot_id = row.get("slot_id")
    if not isinstance(slot_id, str) or not slot_id:
        raise _InvalidQueueError(f"row {index} needs a non-empty string 'slot_id': {row!r}")
    if not _SAFE_SLOT_ID.fullmatch(slot_id):
        raise _InvalidQueueError(f"row {index} has an unsafe 'slot_id' token: {slot_id!r}")
    files = row.get("files", [])
    if not isinstance(files, list):
        raise _InvalidQueueError(f"row {index} ('{slot_id}') has a non-list 'files': {files!r}")
    return SlotQueueItem(slot_id=slot_id, files=tuple(str(entry) for entry in files))


def _queue_rows(queue_path: Path) -> list[object]:
    try:
        raw = json.loads(queue_path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise _InvalidQueueError(f"cannot be read ({exc})") from exc
    except json.JSONDecodeError as exc:
        raise _InvalidQueueError(f"is not valid JSON ({exc})") from exc
    if not isinstance(raw, list):
        raise _InvalidQueueError(f"expected a JSON list of objects, got {type(raw).__name__}")
    return raw


def load_queue(queue_path: Path) -> list[SlotQueueItem]:
    try:
        return [_queue_item(index, row) for index, row in enumerate(_queue_rows(queue_path))]
    except _InvalidQueueError as exc:
        raise SystemExit(f"watch-slots: invalid queue {queue_path}: {exc}") from exc
