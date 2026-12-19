from __future__ import annotations

from dataclasses import dataclass

from sandbox_executor.orchestration.card_moves import (
    CardMover,
    CardMoveRequest,
    CardMoveResult,
    move_card_for_event,
)
from sandbox_executor.orchestration.github_budget import GitHubRequestBudget
from sandbox_executor.orchestration.launch_ledger import LaunchLedger


def card_id_for_entry(entry_id: str) -> str | None:
    # why: pending entries 'acceptance:<slot>' and 'resume:<slot>' name a slot, not a board card
    return entry_id if ":" not in entry_id else None


@dataclass(frozen=True)
class SlotCardMoves:
    mover: CardMover | None
    budget: GitHubRequestBudget
    ledger: LaunchLedger

    def record(self, event: str, entry_id: str, slot_id: str, timestamp: float) -> CardMoveResult | None:
        if self.mover is None:
            return None
        card_id = card_id_for_entry(entry_id)
        if card_id is None:
            return None
        return move_card_for_event(
            request=CardMoveRequest(event=event, card_id=card_id, slot_id=slot_id, timestamp=timestamp),
            mover=self.mover,
            budget=self.budget,
            ledger=self.ledger,
        )
