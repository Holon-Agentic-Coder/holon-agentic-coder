from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass

from sandbox_executor.orchestration.superseded_pr_settlement import REPLACEMENT_CLOSED_UNMERGED, REPLACEMENT_MERGED
from sandbox_executor.orchestration.superseded_prs import SupersedeRecord

SETTLED_REPLACEMENT_STATES = frozenset({REPLACEMENT_MERGED, REPLACEMENT_CLOSED_UNMERGED})
_OUTCOME_BY_STATE = {REPLACEMENT_MERGED: "merged", REPLACEMENT_CLOSED_UNMERGED: "closed without merging"}


@dataclass(frozen=True)
class SupersededDrift:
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


@dataclass(frozen=True)
class DriftReport:
    drift: tuple[SupersededDrift, ...]
    unreadable: tuple[int, ...]


def superseded_drift(records: Iterable[SupersedeRecord], replacement_state: Callable[[int], str | None]) -> DriftReport:
    supersede_records = tuple(records)
    states = {number: replacement_state(number) for number in sorted({r.replacement for r in supersede_records})}
    settled = {
        number: state for number, state in states.items() if state is not None and state in SETTLED_REPLACEMENT_STATES
    }
    drift = (
        SupersededDrift(record.card_id, record.superseded, record.replacement, settled[record.replacement])
        for record in supersede_records
        if record.replacement in settled
    )
    return DriftReport(
        drift=tuple(sorted(drift, key=lambda found: (found.superseded, found.replacement))),
        unreadable=tuple(number for number, state in states.items() if state is None),
    )
