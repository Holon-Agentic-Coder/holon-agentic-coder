from __future__ import annotations

from typing import Any

from sandbox_executor.orchestration.metrics_summary import summarise
from sandbox_executor.orchestration.stage_metrics import (
    NOT_MEASURED,
    SLOT_IDLE_ROW,
    SLOT_MISSING_ROW,
    STAGE_ATTEMPT_ROW,
    StageAttempt,
)


def _row(**overrides: Any) -> dict[str, Any]:
    fields: dict[str, Any] = {
        "slot_id": "slot-1",
        "card_id": "card-x",
        "stage": "launch",
        "agent": "codex",
        "model": "gpt-5",
        "started_at": 0.0,
        "ended_at": 10.0,
        "exit_class": "ok",
        "tokens_in": 100,
        "tokens_out": 50,
        "cached_tokens": 10,
        "working_seconds": 6.0,
        "ci_wait_seconds": 2.0,
        "human_wait_seconds": 1.0,
        "idle_seconds": 1.0,
        "idle_cause": "waiting for review",
    }
    fields.update(overrides)
    return StageAttempt(**fields).to_row()


def test_the_empty_rows_give_empty_groups_and_zero_orchestrator_tokens() -> None:
    assert summarise([]) == {
        "window": {"since": None, "until": None},
        "orchestrator_tokens": 0,
        "per_slot": {},
        "per_agent_model": {},
        "per_card": {},
        "slot_idle": {"per_slot": {}, "no_orchestrator_seconds": 0.0},
        "slot_time": {
            "incomplete": False,
            "malformed_lines": 0,
            "window_seconds": 0.0,
            "no_orchestrator_seconds": 0.0,
            "per_slot": {},
            "unaccounted": [],
        },
    }


def test_orchestrator_tokens_is_the_integer_zero_never_an_estimate() -> None:
    payload = summarise([_row()])
    assert payload["orchestrator_tokens"] == 0
    assert isinstance(payload["orchestrator_tokens"], int)


def test_every_group_sums_its_attempts_across_slots_agents_and_cards() -> None:
    rows = [
        _row(slot_id="slot-1", tokens_in=100, tokens_out=50, started_at=0.0, ended_at=10.0),
        _row(
            slot_id="slot-2", agent="claude", model="opus", tokens_in=200, tokens_out=75, started_at=20.0, ended_at=25.0
        ),
        _row(
            slot_id="slot-1", agent="codex", model="gpt-5", tokens_in=25, tokens_out=25, started_at=30.0, ended_at=32.0
        ),
    ]
    payload = summarise(rows)
    slot_totals = payload["per_slot"]["slot-1"]
    assert isinstance(slot_totals, dict)
    assert slot_totals["attempts"] == 2
    assert slot_totals["seconds"] == 12.0
    assert slot_totals["tokens_in"] == 125
    assert slot_totals["tokens_out"] == 75
    assert slot_totals["cached_tokens"] == 20
    agent_model_totals = payload["per_agent_model"]["claude/opus"]
    assert isinstance(agent_model_totals, dict)
    assert agent_model_totals["attempts"] == 1
    assert agent_model_totals["tokens_in"] == 200
    assert payload["per_card"]["card-x"]["attempts"] == 3


def test_groups_are_ordered_by_key() -> None:
    rows = [_row(slot_id="slot-b"), _row(slot_id="slot-a", card_id="card-b"), _row(slot_id="slot-c", card_id="card-a")]
    payload = summarise(rows)
    assert list(payload["per_slot"].keys()) == ["slot-a", "slot-b", "slot-c"]
    assert list(payload["per_card"].keys()) == ["card-a", "card-b", "card-x"]


def test_clean_finish_rate_counts_only_ok_and_finished_exits() -> None:
    rows = [
        _row(exit_class="ok"),
        _row(stage="review", exit_class="ready"),
        _row(stage="recut", exit_class="halted"),
        _row(stage="review", exit_class="awaiting_independent_check"),
    ]
    totals = summarise(rows)["per_slot"]["slot-1"]
    assert isinstance(totals, dict)
    assert totals["clean_finish_rate"] == round(3 / 4, 4)


def test_review_iterations_count_rows_whose_stage_is_review() -> None:
    rows = [
        _row(stage="launch"),
        _row(stage="review"),
        _row(stage="review", slot_id="slot-2"),
    ]
    payload = summarise(rows)
    per_slot = payload["per_slot"]
    slot_one = per_slot["slot-1"]
    assert isinstance(slot_one, dict)
    assert slot_one["review_iterations"] == 1
    assert per_slot["slot-2"]["review_iterations"] == 1
    assert payload["per_card"]["card-x"]["review_iterations"] == 2


def test_not_measured_tokens_are_counted_as_unmeasured_and_left_out_of_the_sums() -> None:
    rows = [
        _row(tokens_in=80, tokens_out=40, cached_tokens=NOT_MEASURED),  # type: ignore[arg-type]
        {**_row(tokens_out=30, cached_tokens=NOT_MEASURED), "tokens_in": NOT_MEASURED},  # type: ignore[arg-type]
    ]
    totals = summarise(rows)["per_slot"]["slot-1"]
    assert isinstance(totals, dict)
    assert totals["tokens_in"] == 80
    assert totals["tokens_out"] == 70
    assert totals["cached_tokens"] == 0
    assert totals["unmeasured_attempts"] == 1


def test_not_measured_wall_time_is_left_out_of_the_wall_time_sums() -> None:
    rows = [
        _row(working_seconds=4.0, ci_wait_seconds=1.0, human_wait_seconds=None, idle_seconds=0.5, idle_cause=None),
        _row(
            working_seconds=2.0,
            ci_wait_seconds=NOT_MEASURED,
            human_wait_seconds=1.5,
            idle_seconds=0.5,
        ),  # type: ignore[arg-type]
    ]
    totals = summarise(rows)["per_slot"]["slot-1"]
    assert isinstance(totals, dict)
    assert totals["working_seconds"] == 6.0
    assert totals["ci_wait_seconds"] == 1.0
    assert totals["human_wait_seconds"] == 1.5
    assert totals["idle_seconds"] == 1.0


def test_window_bounds_are_inclusive_on_both_sides() -> None:
    rows = [
        _row(started_at=10.0, ended_at=20.0),
        _row(started_at=30.0, ended_at=40.0, slot_id="slot-2"),
    ]
    payload = summarise(rows, since=10.0, until=20.0)
    assert list(payload["per_slot"].keys()) == ["slot-1"]
    assert payload["window"] == {"since": 10.0, "until": 20.0}


def test_a_window_bound_drops_a_row_without_usable_numbers_and_no_bound_keeps_it() -> None:
    rows = [
        _row(),
        {"kind": STAGE_ATTEMPT_ROW, "slot_id": "slot-9", "tokens_in": 7},
    ]
    assert summarise(rows)["per_slot"]["slot-9"]["attempts"] == 1
    assert "slot-9" not in summarise(rows, since=0.0)["per_slot"]
    assert "slot-9" not in summarise(rows, until=100.0)["per_slot"]


def test_only_stage_attempt_rows_are_summarised() -> None:
    rows = [_row(), {"kind": "launch", "slot_id": "slot-9", "tokens_in": 999}]
    payload = summarise(rows)
    assert "slot-9" not in payload["per_slot"]
    assert payload["per_slot"]["slot-1"]["attempts"] == 1
    assert payload["per_slot"]["slot-1"]["tokens_in"] == 100


def test_a_row_without_usable_timestamps_adds_zero_seconds_but_still_counts() -> None:
    rows = [
        _row(),
        {"kind": STAGE_ATTEMPT_ROW, "slot_id": "slot-1", "started_at": "oops", "ended_at": 3.0},
    ]
    totals = summarise(rows)["per_slot"]["slot-1"]
    assert isinstance(totals, dict)
    assert totals["attempts"] == 2
    assert totals["seconds"] == 10.0


def test_token_delta_rows_add_tokens_but_never_count_as_attempts() -> None:
    rows = [
        _row(stage="flow", exit_class="ok", tokens_in=0, tokens_out=0),
        _row(stage="review", exit_class="halted", tokens_in=40, tokens_out=5, token_delta=True),
    ]
    totals = summarise(rows)["per_card"]["card-x"]
    assert isinstance(totals, dict)
    assert totals["attempts"] == 1
    assert totals["clean_finish_rate"] == 1.0
    assert totals["review_iterations"] == 0
    assert totals["tokens_in"] == 40


def test_positive_length_missing_row_only_marks_strictly_overlapping_windows_incomplete() -> None:
    rows = [
        {
            "kind": SLOT_IDLE_ROW,
            "slot_id": "slot-1",
            "started_at": 40.0,
            "ended_at": 100.0,
            "idle_cause": "queue_empty",
        },
        {"kind": SLOT_MISSING_ROW, "slot_id": "slot-1", "started_at": 100.0, "ended_at": 160.0},
        {
            "kind": SLOT_IDLE_ROW,
            "slot_id": "slot-1",
            "started_at": 160.0,
            "ended_at": 220.0,
            "idle_cause": "queue_empty",
        },
    ]
    assert summarise(rows, since=40.0, until=100.0)["slot_time"]["incomplete"] is False
    assert summarise(rows, since=160.0, until=220.0)["slot_time"]["incomplete"] is False
    assert summarise(rows, since=120.0, until=220.0)["slot_time"]["incomplete"] is True


def test_zero_length_missing_row_marks_boundary_window_incomplete() -> None:
    rows = [
        {"kind": SLOT_MISSING_ROW, "slot_id": "slot-1", "started_at": 100.0, "ended_at": 100.0},
        {
            "kind": SLOT_IDLE_ROW,
            "slot_id": "slot-1",
            "started_at": 100.0,
            "ended_at": 160.0,
            "idle_cause": "queue_empty",
        },
    ]
    assert summarise(rows, since=100.0, until=160.0)["slot_time"]["incomplete"] is True
