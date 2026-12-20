from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.orchestration.card_moves import (
    CAUSE_MOVE_FAILED,
    COLUMN_DONE,
    COLUMN_IN_PROGRESS,
    COLUMN_READY,
    EVENT_LAUNCH,
    EVENT_PARK,
    EVENT_POST_MERGE,
    CardMoveError,
    CardMoveRequest,
    column_for_event,
    move_card_for_event,
)
from sandbox_executor.orchestration.github_budget import (
    BACKOFF_CAUSE,
    QUOTA_EXHAUSTED_CAUSE,
    GitHubRequestBudget,
)
from sandbox_executor.orchestration.launch_ledger import LaunchLedger


class RecordingMover:
    def __init__(self, fails: bool = False) -> None:
        self.calls: list[tuple[str, str]] = []
        self.fails = fails

    def move(self, card_id: str, column: str) -> None:
        self.calls.append((card_id, column))
        if self.fails:
            raise CardMoveError("card move rejected")


def _budget_with_remaining(remaining: int) -> GitHubRequestBudget:
    def read_json(_key: str) -> Any:
        return None

    return GitHubRequestBudget(read_json=read_json, remaining_calls=lambda: remaining)


def _launch_request(timestamp: float = 10.0) -> CardMoveRequest:
    return CardMoveRequest(event=EVENT_LAUNCH, card_id="card-1", slot_id="slot-1", timestamp=timestamp)


def test_launch_moves_the_card_to_in_progress(tmp_path: Path) -> None:
    mover = RecordingMover()
    result = move_card_for_event(
        request=_launch_request(),
        mover=mover,
        budget=_budget_with_remaining(500),
        ledger=LaunchLedger(tmp_path / "launches.jsonl"),
    )
    assert mover.calls == [("card-1", COLUMN_IN_PROGRESS)]
    assert result.card_id == "card-1"
    assert result.column == COLUMN_IN_PROGRESS
    assert result.moved is True
    assert result.cause is None


def test_park_moves_the_card_back_to_ready(tmp_path: Path) -> None:
    mover = RecordingMover()
    request = CardMoveRequest(event=EVENT_PARK, card_id="card-1", slot_id="slot-1", timestamp=10.0)
    result = move_card_for_event(
        request=request,
        mover=mover,
        budget=_budget_with_remaining(500),
        ledger=LaunchLedger(tmp_path / "launches.jsonl"),
    )
    assert mover.calls == [("card-1", COLUMN_READY)]
    assert result.column == COLUMN_READY
    assert result.moved is True
    assert result.cause is None


def test_unknown_event_raises_and_writes_nothing(tmp_path: Path) -> None:
    mover = RecordingMover()
    ledger = LaunchLedger(tmp_path / "launches.jsonl")
    request = CardMoveRequest(event="re-launch", card_id="card-1", slot_id="slot-1", timestamp=10.0)
    with pytest.raises(ValueError) as raised:
        move_card_for_event(
            request=request,
            mover=mover,
            budget=_budget_with_remaining(500),
            ledger=ledger,
        )
    assert str(raised.value) == "unknown card move event: re-launch"
    assert mover.calls == []
    assert ledger.rows() == []


def test_exhausted_budget_skips_the_move_and_records_the_cause(tmp_path: Path) -> None:
    mover = RecordingMover()
    ledger = LaunchLedger(tmp_path / "launches.jsonl")
    result = move_card_for_event(
        request=_launch_request(),
        mover=mover,
        budget=_budget_with_remaining(0),
        ledger=ledger,
    )
    assert mover.calls == []
    assert result.moved is False
    assert result.cause == QUOTA_EXHAUSTED_CAUSE
    rows = ledger.card_move_rows()
    assert len(rows) == 1
    assert rows[0]["moved"] is False
    assert rows[0]["cause"] == QUOTA_EXHAUSTED_CAUSE


def test_backed_off_budget_skips_the_move_and_records_the_cause(tmp_path: Path) -> None:
    mover = RecordingMover()
    ledger = LaunchLedger(tmp_path / "launches.jsonl")
    result = move_card_for_event(
        request=_launch_request(),
        mover=mover,
        budget=_budget_with_remaining(10),
        ledger=ledger,
    )
    assert mover.calls == []
    assert result.moved is False
    assert result.cause == BACKOFF_CAUSE
    rows = ledger.card_move_rows()
    assert len(rows) == 1
    assert rows[0]["moved"] is False
    assert rows[0]["cause"] == BACKOFF_CAUSE


def test_a_failing_mover_is_recorded_once_and_not_retried(tmp_path: Path) -> None:
    mover = RecordingMover(fails=True)
    ledger = LaunchLedger(tmp_path / "launches.jsonl")
    result = move_card_for_event(
        request=_launch_request(),
        mover=mover,
        budget=_budget_with_remaining(500),
        ledger=ledger,
    )
    assert mover.calls == [("card-1", COLUMN_IN_PROGRESS)]
    assert result.moved is False
    assert result.cause == CAUSE_MOVE_FAILED
    rows = ledger.card_move_rows()
    assert len(rows) == 1
    assert rows[0]["moved"] is False
    assert rows[0]["cause"] == CAUSE_MOVE_FAILED


def test_every_move_is_recorded_in_the_launch_ledger(tmp_path: Path) -> None:
    ledger = LaunchLedger(tmp_path / "launches.jsonl")
    request = CardMoveRequest(event=EVENT_LAUNCH, card_id="card-7", slot_id="slot-3", timestamp=42.5)
    move_card_for_event(
        request=request,
        mover=RecordingMover(),
        budget=_budget_with_remaining(500),
        ledger=ledger,
    )
    rows = LaunchLedger(tmp_path / "launches.jsonl").card_move_rows()
    assert rows == [
        {
            "kind": "card_move",
            "slot_id": "slot-3",
            "card_id": "card-7",
            "column": COLUMN_IN_PROGRESS,
            "moved": True,
            "cause": None,
            "timestamp": 42.5,
        }
    ]


def test_post_merge_maps_to_the_done_column() -> None:
    assert column_for_event(EVENT_POST_MERGE) == COLUMN_DONE == "Done"


def test_post_merge_moves_the_card_to_done_and_records_the_move(tmp_path: Path) -> None:
    mover = RecordingMover()
    ledger = LaunchLedger(tmp_path / "launches.jsonl")
    request = CardMoveRequest(event=EVENT_POST_MERGE, card_id="card-1", slot_id="slot-1", timestamp=10.0)
    move_card_for_event(request=request, mover=mover, budget=_budget_with_remaining(500), ledger=ledger)
    assert mover.calls == [("card-1", COLUMN_DONE)]
    (row,) = ledger.card_move_rows()
    assert (row["card_id"], row["column"], row["moved"]) == ("card-1", COLUMN_DONE, True)
