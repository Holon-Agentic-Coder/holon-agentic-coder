from __future__ import annotations

from dataclasses import dataclass, field

import pytest
from sandbox_executor.orchestration.superseded_pr_settlement import (
    REPLACEMENT_CLOSED_UNMERGED,
    REPLACEMENT_MERGED,
    REPLACEMENT_OPEN,
)
from sandbox_executor.orchestration.superseded_prs import SupersedeRecord
from sandbox_executor.orchestration.superseded_status import STATE_UNKNOWN, SupersededStatusRow, superseded_status


@dataclass
class RecordingStates:
    states: dict[int, str | None]
    looked_up: list[int] = field(default_factory=list)

    def __call__(self, number: int) -> str | None:
        self.looked_up.append(number)
        return self.states[number]


def test_each_record_is_paired_with_its_replacement_state() -> None:
    records = [SupersedeRecord("1730", 10, 11), SupersedeRecord("1731", 12, 13)]

    rows = superseded_status(records, RecordingStates({11: REPLACEMENT_OPEN, 13: REPLACEMENT_MERGED}))

    assert rows == (
        SupersededStatusRow("1730", 10, 11, REPLACEMENT_OPEN),
        SupersededStatusRow("1731", 12, 13, REPLACEMENT_MERGED),
    )


def test_rows_are_sorted_by_superseded_then_replacement() -> None:
    records = [
        SupersedeRecord("c", 30, 41),
        SupersedeRecord("b", 20, 40),
        SupersedeRecord("a", 20, 31),
    ]
    states = RecordingStates({41: REPLACEMENT_OPEN, 40: REPLACEMENT_MERGED, 31: REPLACEMENT_OPEN})

    rows = superseded_status(records, states)

    assert [(row.superseded, row.replacement) for row in rows] == [(20, 31), (20, 40), (30, 41)]


def test_a_replacement_shared_by_two_records_is_read_once() -> None:
    states = RecordingStates({11: REPLACEMENT_OPEN})

    rows = superseded_status([SupersedeRecord("1730", 10, 11), SupersedeRecord("1731", 9, 11)], states)

    assert states.looked_up == [11]
    assert [row.replacement_state for row in rows] == [REPLACEMENT_OPEN, REPLACEMENT_OPEN]


def test_an_unreadable_replacement_state_is_reported_as_unknown() -> None:
    rows = superseded_status([SupersedeRecord("1730", 10, 11)], RecordingStates({11: None}))

    assert rows == (SupersededStatusRow("1730", 10, 11, STATE_UNKNOWN),)


@pytest.mark.parametrize(
    ("state", "outcome"),
    [
        (REPLACEMENT_OPEN, "open"),
        (REPLACEMENT_MERGED, "merged"),
        (REPLACEMENT_CLOSED_UNMERGED, "closed without merging"),
        (STATE_UNKNOWN, "in an unknown state"),
    ],
)
def test_the_description_names_each_replacement_state(state: str, outcome: str) -> None:
    row = SupersededStatusRow("1730", 10, 11, state)

    assert row.describe() == f"pull request #10 is superseded by #11, which is {outcome}"


def test_no_records_give_no_rows() -> None:
    states = RecordingStates({})

    assert superseded_status([], states) == ()
    assert states.looked_up == []


def test_to_dict_carries_the_card_the_pair_and_the_state() -> None:
    row = SupersededStatusRow("1730", 10, 11, REPLACEMENT_MERGED)

    assert row.to_dict() == {
        "card_id": "1730",
        "superseded": 10,
        "replacement": 11,
        "replacement_state": REPLACEMENT_MERGED,
    }
