from __future__ import annotations

from typing import Any

import pytest
from sandbox_executor.orchestration.slot_stage_deltas import stage_token_deltas


def _state(**stage_totals: Any) -> dict[str, Any]:
    return {"status": "halted", "stage_token_totals": stage_totals}


def _row(stage: str, tokens_in: Any, tokens_out: Any, card_id: str = "card-1") -> dict[str, Any]:
    return {
        "kind": "stage_attempt",
        "card_id": card_id,
        "stage": stage,
        "tokens_in": tokens_in,
        "tokens_out": tokens_out,
    }


def test_a_first_state_yields_its_totals() -> None:
    state = _state(execute={"tokens_in": 80, "tokens_out": 20}, review={"tokens_in": 5, "tokens_out": 1})
    assert stage_token_deltas(state, [], "card-1") == {"execute": (80, 20), "review": (5, 1)}


def test_a_repeated_state_yields_nothing() -> None:
    state = _state(execute={"tokens_in": 80, "tokens_out": 20})
    assert stage_token_deltas(state, [_row("execute", 80, 20)], "card-1") == {}


def test_a_growing_state_yields_only_the_growth() -> None:
    state = _state(execute={"tokens_in": 120, "tokens_out": 20})
    assert stage_token_deltas(state, [_row("execute", 80, 20)], "card-1") == {"execute": (40, 0)}


def test_a_restarted_lower_state_yields_nothing() -> None:
    state = _state(execute={"tokens_in": 10, "tokens_out": 5})
    assert stage_token_deltas(state, [_row("execute", 80, 20)], "card-1") == {}


def test_rows_of_other_cards_and_stages_are_ignored() -> None:
    state = _state(execute={"tokens_in": 80, "tokens_out": 20})
    rows = [_row("execute", 80, 20, card_id="card-2"), _row("flow", 80, 20), _row("review", 80, 20)]
    assert stage_token_deltas(state, iter(rows), "card-1") == {"execute": (80, 20)}


def test_unmeasured_rows_count_as_zero() -> None:
    state = _state(execute={"tokens_in": 80, "tokens_out": 20})
    rows = [_row("execute", "not_measured", "not_measured"), _row("execute", True, 1.5)]
    assert stage_token_deltas(state, rows, "card-1") == {"execute": (80, 20)}


@pytest.mark.parametrize(
    "entry",
    [7, None, {"tokens_in": True, "tokens_out": 3}, {"tokens_in": 3.0, "tokens_out": 3}, {"tokens_in": 3}],
)
def test_a_malformed_stage_entry_yields_nothing_for_that_stage(entry: Any) -> None:
    state = _state(execute=entry, review={"tokens_in": 4, "tokens_out": 2})
    assert stage_token_deltas(state, [], "card-1") == {"review": (4, 2)}


@pytest.mark.parametrize("state", [{}, {"stage_token_totals": None}, {"stage_token_totals": [["execute", 3]]}])
def test_a_missing_or_non_mapping_totals_yields_nothing(state: dict[str, Any]) -> None:
    assert stage_token_deltas(state, [], "card-1") == {}


def test_a_non_string_stage_is_skipped() -> None:
    state = {"stage_token_totals": {3: {"tokens_in": 4, "tokens_out": 2}}}
    assert stage_token_deltas(state, [], "card-1") == {}
