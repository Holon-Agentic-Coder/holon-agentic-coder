from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol

from sandbox_executor.orchestration.slot_table import SlotRow
from sandbox_executor.orchestration.work_queue import WorkEntry

DEFAULT_REDRAFT_CAP = 2


class RefusalAwareDrafter(Protocol):
    def draft_with_refusal(self, row: SlotRow, entry: WorkEntry, refusal: str | None) -> bool: ...


class IntentReadiness(Protocol):
    def refusal(self, entry: WorkEntry) -> str | None: ...


@dataclass(frozen=True)
class ParkedDraft:
    entry_id: str
    reason: str
    attempts: int


class RedraftingDispatcher:
    def __init__(
        self,
        drafter: RefusalAwareDrafter,
        readiness: IntentReadiness,
        park: Callable[[ParkedDraft], None],
        retry_cap: int = DEFAULT_REDRAFT_CAP,
    ) -> None:
        if retry_cap < 0:
            raise ValueError(f"redraft retry_cap must be at least 0, got {retry_cap}")
        self._drafter = drafter
        self._readiness = readiness
        self._park = park
        self._retry_cap = retry_cap

    def draft(self, row: SlotRow, entry: WorkEntry) -> bool:
        if not self._drafter.draft_with_refusal(row, entry, None):
            return False
        refusal = self._readiness.refusal(entry)
        for _redraft in range(self._retry_cap):
            if refusal is None:
                return True
            if not self._drafter.draft_with_refusal(row, entry, refusal):
                return False
            refusal = self._readiness.refusal(entry)
        if refusal is None:
            return True
        # why: a drafting failure keeps its existing meaning, so only a refusal that outlives every redraft is parked
        self._park(ParkedDraft(entry_id=entry.entry_id, reason=refusal, attempts=self._retry_cap + 1))
        return False
