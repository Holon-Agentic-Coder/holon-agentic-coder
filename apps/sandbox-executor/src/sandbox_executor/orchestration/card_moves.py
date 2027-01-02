from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from sandbox_executor.orchestration.github_budget import GitHubRequestBudget
from sandbox_executor.orchestration.launch_ledger import CardMoveRecord, LaunchLedger

COLUMN_IN_PROGRESS = "In progress"
COLUMN_IN_REVIEW = "In review"
COLUMN_READY = "Ready"
COLUMN_DONE = "Done"
EVENT_LAUNCH = "launch"
EVENT_PARK = "park"
EVENT_VERIFY = "verify"
EVENT_POST_MERGE = "post_merge"
CAUSE_MOVE_FAILED = "card_move_failed"

COLUMN_BY_EVENT = {
    EVENT_LAUNCH: COLUMN_IN_PROGRESS,
    EVENT_PARK: COLUMN_READY,
    EVENT_VERIFY: COLUMN_IN_REVIEW,
    EVENT_POST_MERGE: COLUMN_DONE,
}


class CardMoveError(RuntimeError):
    pass


class CardMover(Protocol):
    def move(self, card_id: str, column: str) -> None: ...


@dataclass(frozen=True)
class CardMoveResult:
    card_id: str
    column: str
    moved: bool
    cause: str | None


@dataclass(frozen=True)
class CardMoveRequest:
    event: str
    card_id: str
    slot_id: str
    timestamp: float


def column_for_event(event: str) -> str:
    if event not in COLUMN_BY_EVENT:
        raise ValueError(f"unknown card move event: {event}")
    return COLUMN_BY_EVENT[event]


def _record_move(ledger: LaunchLedger, request: CardMoveRequest, result: CardMoveResult) -> None:
    ledger.append_row(
        CardMoveRecord(
            slot_id=request.slot_id,
            card_id=result.card_id,
            column=result.column,
            moved=result.moved,
            cause=result.cause,
            timestamp=request.timestamp,
        ).to_row()
    )


def move_card_for_event(
    *, request: CardMoveRequest, mover: CardMover, budget: GitHubRequestBudget, ledger: LaunchLedger
) -> CardMoveResult:
    column = column_for_event(request.event)
    budget.refresh()
    idle_cause = budget.idle_cause
    if idle_cause is not None:
        result = CardMoveResult(card_id=request.card_id, column=column, moved=False, cause=idle_cause)
        _record_move(ledger, request, result)
        return result
    try:
        mover.move(request.card_id, column)
    except CardMoveError:
        result = CardMoveResult(card_id=request.card_id, column=column, moved=False, cause=CAUSE_MOVE_FAILED)
        _record_move(ledger, request, result)
        return result
    result = CardMoveResult(card_id=request.card_id, column=column, moved=True, cause=None)
    _record_move(ledger, request, result)
    return result
