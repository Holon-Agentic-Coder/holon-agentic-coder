from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass

from sandbox_executor.orchestration.superseded_pr_settlement import (
    REPLACEMENT_CLOSED_UNMERGED,
    REPLACEMENT_MERGED,
    REPLACEMENT_OPEN,
)
from sandbox_executor.orchestration.superseded_prs import SupersedeRecord

STATE_UNKNOWN = "unknown"
_OUTCOME_BY_STATE = {
    REPLACEMENT_OPEN: "open",
    REPLACEMENT_MERGED: "merged",
    REPLACEMENT_CLOSED_UNMERGED: "closed without merging",
    STATE_UNKNOWN: "in an unknown state",
}


@dataclass(frozen=True)
class SupersededStatusRow:
    card_id: str
    superseded: int
    replacement: int
    replacement_state: str

    def describe(self) -> str:
        outcome = _OUTCOME_BY_STATE[self.replacement_state]
        return f"pull request #{self.superseded} is superseded by #{self.replacement}, which is {outcome}"

    def to_dict(self) -> dict[str, object]:
        return {
            "card_id": self.card_id,
            "superseded": self.superseded,
            "replacement": self.replacement,
            "replacement_state": self.replacement_state,
        }


def _known_state(state: str | None) -> str:
    return STATE_UNKNOWN if state is None else state


def superseded_status(
    records: Iterable[SupersedeRecord], replacement_state: Callable[[int], str | None]
) -> tuple[SupersededStatusRow, ...]:
    supersede_records = tuple(records)
    states = {
        number: _known_state(replacement_state(number))
        for number in sorted({record.replacement for record in supersede_records})
    }
    rows = (
        SupersededStatusRow(record.card_id, record.superseded, record.replacement, states[record.replacement])
        for record in supersede_records
    )
    return tuple(sorted(rows, key=lambda row: (row.superseded, row.replacement)))
