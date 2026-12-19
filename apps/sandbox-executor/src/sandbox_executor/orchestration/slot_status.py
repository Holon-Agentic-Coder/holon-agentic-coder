from __future__ import annotations

from collections.abc import Iterable
from dataclasses import asdict, dataclass

STATE_OPEN = "open"
STATE_RUNNING = "running"
STATE_DRAINING = "draining"
STATE_CLOSED = "closed"


@dataclass(frozen=True)
class SlotStateRow:
    slot_id: str
    state: str
    entry_id: str = ""
    runner_class: str = ""


@dataclass(frozen=True)
class WaitingEntry:
    entry_id: str
    pick_class: str
    reason: str


def build_status_payload(*, slots: Iterable[SlotStateRow], queue: Iterable[WaitingEntry]) -> dict[str, object]:
    slot_rows = tuple(slots)
    return {
        "slots": [asdict(row) for row in slot_rows],
        "queue": [asdict(entry) for entry in queue],
        "all_idle": not any(row.state in (STATE_RUNNING, STATE_DRAINING) for row in slot_rows),
    }
