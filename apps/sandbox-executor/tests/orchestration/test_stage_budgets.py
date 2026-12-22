from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.orchestration.stage_budgets import (
    LIMIT_SECONDS,
    LIMIT_TOKENS,
    PARK_ROW,
    RESUME_ROW,
    BudgetExceeded,
    BudgetParkLog,
    StageBudget,
    StageSpend,
    exceeded_budget,
    exceeded_text,
    park_if_exceeded,
    spend_of_card_stage,
)
from sandbox_executor.orchestration.stage_metrics import StageAttempt

EXECUTE_TOKEN_BUDGET = [StageBudget("execute", max_tokens=1199)]
RESUME_COMMAND = "holon slots resume card-1"


def _attempt_row(**overrides: Any) -> dict[str, Any]:
    fields: dict[str, Any] = {
        "slot_id": "slot-a",
        "card_id": "card-1",
        "stage": "execute",
        "agent": "claude-agent",
        "model": "claude-opus-5-5",
        "started_at": 100.0,
        "ended_at": 160.0,
        "exit_class": "ok",
        "tokens_in": 1000,
        "tokens_out": 200,
    }
    return StageAttempt(**(fields | overrides)).to_row()


class _ParkFile:
    def __init__(self, tmp_path: Path) -> None:
        self.path = tmp_path / "state" / "budget_parks.jsonl"
        self.log = BudgetParkLog(self.path)

    def rows(self) -> list[dict[str, Any]]:
        return [json.loads(line) for line in self.path.read_text(encoding="utf-8").splitlines()]


def test_every_attempt_of_the_card_counts_toward_the_spend() -> None:
    rows = [
        _attempt_row(slot_id="slot-a"),
        _attempt_row(slot_id="slot-b"),
        _attempt_row(slot_id="slot-c"),
        _attempt_row(card_id="card-2"),
        _attempt_row(stage="review"),
    ]

    assert spend_of_card_stage(rows, "card-1", "execute") == StageSpend(attempts=3, tokens=3600, seconds=180.0)


def test_unmeasured_tokens_count_as_zero_and_never_raise() -> None:
    rows = [_attempt_row(), _attempt_row(tokens_in=None, tokens_out=None)]

    spend = spend_of_card_stage(rows, "card-1", "execute")

    assert spend.tokens == 1200
    assert spend.attempts == 2


def test_a_row_without_timestamps_adds_no_seconds() -> None:
    without_timestamps = _attempt_row()
    del without_timestamps["started_at"]
    del without_timestamps["ended_at"]
    unreadable_end = _attempt_row()
    unreadable_end["ended_at"] = "later"
    rows = [without_timestamps, unreadable_end, _attempt_row()]

    spend = spend_of_card_stage(rows, "card-1", "execute")

    assert spend.seconds == 60.0
    assert spend.attempts == 3


def test_a_spend_equal_to_the_limit_is_not_exceeded() -> None:
    budgets = [StageBudget("execute", max_tokens=1200, max_seconds=60.0)]

    assert exceeded_budget([_attempt_row()], "card-1", budgets) is None


def test_a_token_budget_is_exceeded_above_the_limit() -> None:
    exceeded = exceeded_budget([_attempt_row()], "card-1", EXECUTE_TOKEN_BUDGET)

    assert exceeded == BudgetExceeded("card-1", "execute", LIMIT_TOKENS, 1199, 1200)


def test_a_time_budget_is_exceeded_above_the_limit() -> None:
    budgets = [StageBudget("execute", max_seconds=59.0)]

    exceeded = exceeded_budget([_attempt_row()], "card-1", budgets)

    assert exceeded == BudgetExceeded("card-1", "execute", LIMIT_SECONDS, 59.0, 60.0)


def test_the_first_exceeded_budget_in_the_given_order_is_named() -> None:
    rows = [_attempt_row(stage="execute"), _attempt_row(stage="review")]
    review_first = [StageBudget("review", max_seconds=1.0), StageBudget("execute", max_tokens=1)]
    both_limits = [StageBudget("execute", max_tokens=1, max_seconds=1.0)]

    assert exceeded_budget(rows, "card-1", review_first) == BudgetExceeded("card-1", "review", LIMIT_SECONDS, 1.0, 60.0)
    assert exceeded_budget(rows, "card-1", both_limits) == BudgetExceeded("card-1", "execute", LIMIT_TOKENS, 1, 1200)


def test_a_stage_without_a_budget_is_never_exceeded() -> None:
    rows = [_attempt_row(), _attempt_row(stage="review", ended_at=1_000_000.0, tokens_in=10**9)]
    budgets = [StageBudget("execute", max_tokens=5000, max_seconds=600.0), StageBudget("plan")]

    assert exceeded_budget(rows, "card-1", budgets) is None


def test_the_exceeded_text_states_the_budget_and_the_spend() -> None:
    whole = BudgetExceeded("card-1", "execute", LIMIT_TOKENS, 1199, 1200)
    fractional = BudgetExceeded("card-1", "execute", LIMIT_SECONDS, 59.5, 60.25)

    assert exceeded_text(whole) == "card-1 exceeded the execute tokens budget of 1199 with 1200 spent"
    assert exceeded_text(fractional) == "card-1 exceeded the execute seconds budget of 59.5 with 60.25 spent"


def test_a_newly_exceeded_card_is_parked_and_reported_once(tmp_path: Path) -> None:
    parks = _ParkFile(tmp_path)
    rows = [_attempt_row()]

    first = park_if_exceeded(rows, "card-1", EXECUTE_TOKEN_BUDGET, parks.log, "2026-12-19T00:00:00Z")
    second = park_if_exceeded(rows, "card-1", EXECUTE_TOKEN_BUDGET, parks.log, "2026-12-19T00:01:00Z")

    assert first == BudgetExceeded("card-1", "execute", LIMIT_TOKENS, 1199, 1200)
    assert second is None
    assert [row["kind"] for row in parks.rows()] == [PARK_ROW]


def test_the_park_row_records_the_budget_and_the_spend(tmp_path: Path) -> None:
    parks = _ParkFile(tmp_path)

    park_if_exceeded([_attempt_row()], "card-1", EXECUTE_TOKEN_BUDGET, parks.log, "2026-12-19T00:00:00Z")

    line = parks.path.read_text(encoding="utf-8").splitlines()[0]
    row = json.loads(line)
    assert row == {
        "kind": PARK_ROW,
        "card_id": "card-1",
        "stage": "execute",
        "limit_name": LIMIT_TOKENS,
        "limit": 1199,
        "spent": 1200,
        "timestamp": "2026-12-19T00:00:00Z",
    }
    assert list(json.loads(line, object_pairs_hook=lambda pairs: [key for key, _ in pairs])) == sorted(row)


def test_a_parked_card_is_not_parked_again_on_a_later_pass(tmp_path: Path) -> None:
    parks = _ParkFile(tmp_path)
    first = park_if_exceeded([_attempt_row()], "card-1", EXECUTE_TOKEN_BUDGET, parks.log, "2026-12-19T00:00:00Z")
    more_rows = [_attempt_row(), _attempt_row(slot_id="slot-b")]

    later = park_if_exceeded(more_rows, "card-1", EXECUTE_TOKEN_BUDGET, parks.log, "2026-12-19T01:00:00Z")

    assert later is None
    assert parks.log.parked("card-1") == first
    assert len(parks.rows()) == 1


def test_a_parked_card_stays_parked_until_an_explicit_resume(tmp_path: Path) -> None:
    parks = _ParkFile(tmp_path)
    park_if_exceeded([_attempt_row()], "card-1", EXECUTE_TOKEN_BUDGET, parks.log, "2026-12-19T00:00:00Z")

    assert parks.log.is_parked("card-1")
    assert park_if_exceeded([], "card-1", EXECUTE_TOKEN_BUDGET, parks.log, "2026-12-19T00:01:00Z") is None
    assert parks.log.is_parked("card-1")

    assert parks.log.resume("card-1", RESUME_COMMAND, "2026-12-19T00:02:00Z") is True
    assert not parks.log.is_parked("card-1")
    assert parks.log.parked("card-1") is None


def test_a_resume_without_a_command_is_refused(tmp_path: Path) -> None:
    parks = _ParkFile(tmp_path)
    park_if_exceeded([_attempt_row()], "card-1", EXECUTE_TOKEN_BUDGET, parks.log, "2026-12-19T00:00:00Z")

    for blank in ("", "   "):
        with pytest.raises(ValueError, match=r"^a resume needs the explicit command that asked for it$"):
            parks.log.resume("card-1", blank, "2026-12-19T00:01:00Z")

    assert parks.log.is_parked("card-1")
    assert len(parks.rows()) == 1


def test_a_resume_of_a_card_that_is_not_parked_writes_nothing(tmp_path: Path) -> None:
    parks = _ParkFile(tmp_path)

    assert parks.log.resume("card-1", RESUME_COMMAND, "2026-12-19T00:00:00Z") is False
    assert not parks.path.exists()

    park_if_exceeded(
        [_attempt_row(card_id="card-2")], "card-2", EXECUTE_TOKEN_BUDGET, parks.log, "2026-12-19T00:01:00Z"
    )

    assert parks.log.resume("card-1", RESUME_COMMAND, "2026-12-19T00:02:00Z") is False
    assert len(parks.rows()) == 1


def test_a_resumed_card_that_still_exceeds_is_parked_again(tmp_path: Path) -> None:
    parks = _ParkFile(tmp_path)
    rows = [_attempt_row()]
    park_if_exceeded(rows, "card-1", EXECUTE_TOKEN_BUDGET, parks.log, "2026-12-19T00:00:00Z")
    parks.log.resume("card-1", RESUME_COMMAND, "2026-12-19T00:01:00Z")

    again = park_if_exceeded(rows, "card-1", EXECUTE_TOKEN_BUDGET, parks.log, "2026-12-19T00:02:00Z")

    assert again == BudgetExceeded("card-1", "execute", LIMIT_TOKENS, 1199, 1200)
    assert [row["kind"] for row in parks.rows()] == [PARK_ROW, RESUME_ROW, PARK_ROW]


def test_a_new_reader_of_the_same_log_sees_the_same_parked_cards(tmp_path: Path) -> None:
    parks = _ParkFile(tmp_path)
    for card_id in ("card-1", "card-2"):
        park_if_exceeded(
            [_attempt_row(card_id=card_id)], card_id, EXECUTE_TOKEN_BUDGET, parks.log, "2026-12-19T00:00:00Z"
        )
    parks.log.resume("card-2", "holon slots resume card-2", "2026-12-19T00:01:00Z")
    with parks.path.open("a", encoding="utf-8") as handle:
        handle.write("{not json\n")

    reader = BudgetParkLog(parks.path)

    assert reader.is_parked("card-1") and parks.log.is_parked("card-1")
    assert not reader.is_parked("card-2") and not parks.log.is_parked("card-2")
    assert (
        reader.parked("card-1")
        == parks.log.parked("card-1")
        == BudgetExceeded("card-1", "execute", LIMIT_TOKENS, 1199, 1200)
    )
