from __future__ import annotations

from dataclasses import dataclass

from sandbox_executor.orchestration.card_moves import (
    COLUMN_READY,
    CardMover,
    CardMoveRequest,
    CardMoveResult,
    move_card_for_event,
)
from sandbox_executor.orchestration.github_budget import GitHubRequestBudget
from sandbox_executor.orchestration.launch_ledger import LAUNCH_ROW, LAUNCHED_OUTCOME, LaunchLedger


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

    def park_recorded_since_launch(self, slot_id: str) -> bool:
        launches = [
            float(row["timestamp"])
            for row in self.ledger.rows()
            if row.get("kind") == LAUNCH_ROW
            and row.get("outcome") == LAUNCHED_OUTCOME
            and row.get("slot_id") == slot_id
        ]
        if not launches:
            return False
        # why: a Ready row at or before the last launch belongs to an earlier cycle of this slot, not this launch
        last_launch = max(launches)
        return any(
            row.get("slot_id") == slot_id
            and row.get("column") == COLUMN_READY
            and float(row["timestamp"]) > last_launch
            for row in self.ledger.card_move_rows()
        )
