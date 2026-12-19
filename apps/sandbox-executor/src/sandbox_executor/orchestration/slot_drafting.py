from __future__ import annotations

from typing import Protocol

from sandbox_executor.orchestration.slot_table import SlotRow
from sandbox_executor.orchestration.work_queue import WorkEntry

DRAFTING_PICK_CLASS = "drafting"


class DraftDispatcher(Protocol):
    def draft(self, row: SlotRow, entry: WorkEntry) -> bool: ...
