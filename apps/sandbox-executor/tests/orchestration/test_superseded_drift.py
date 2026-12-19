from __future__ import annotations

from dataclasses import dataclass, field

from sandbox_executor.orchestration.superseded_drift import DriftReport, SupersededDrift, superseded_drift
from sandbox_executor.orchestration.superseded_pr_settlement import (
    REPLACEMENT_CLOSED_UNMERGED,
    REPLACEMENT_MERGED,
    REPLACEMENT_OPEN,
)
from sandbox_executor.orchestration.superseded_prs import SupersedeRecord


@dataclass
class CountingStates:
    states: dict[int, str | None]
    looked_up: list[int] = field(default_factory=list)

    def __call__(self, number: int) -> str | None:
        self.looked_up.append(number)
        return self.states[number]


def test_a_merged_replacement_is_drift() -> None:
    report = superseded_drift([SupersedeRecord("1730", 10, 11)], CountingStates({11: REPLACEMENT_MERGED}))

    assert report == DriftReport(drift=(SupersededDrift("1730", 10, 11, REPLACEMENT_MERGED),), unreadable=())


def test_a_closed_unmerged_replacement_is_drift() -> None:
    report = superseded_drift([SupersedeRecord("1730", 10, 11)], CountingStates({11: REPLACEMENT_CLOSED_UNMERGED}))

    assert report.drift == (SupersededDrift("1730", 10, 11, REPLACEMENT_CLOSED_UNMERGED),)


def test_an_open_replacement_is_not_drift() -> None:
    report = superseded_drift([SupersedeRecord("1730", 10, 11)], CountingStates({11: REPLACEMENT_OPEN}))

    assert report == DriftReport(drift=(), unreadable=())


def test_an_unreadable_replacement_is_listed_and_is_not_drift() -> None:
    report = superseded_drift([SupersedeRecord("1730", 10, 11)], CountingStates({11: None}))

    assert report == DriftReport(drift=(), unreadable=(11,))


def test_a_chain_reports_only_the_record_whose_direct_replacement_merged() -> None:
    records = [SupersedeRecord("1730", 1, 3), SupersedeRecord("1730", 3, 4)]

    report = superseded_drift(records, CountingStates({3: REPLACEMENT_OPEN, 4: REPLACEMENT_MERGED}))

    assert [(found.superseded, found.replacement) for found in report.drift] == [(3, 4)]


def test_each_distinct_replacement_is_looked_up_once() -> None:
    states = CountingStates({11: REPLACEMENT_MERGED})

    superseded_drift([SupersedeRecord("1730", 10, 11), SupersedeRecord("1731", 9, 11)], states)

    assert states.looked_up == [11]


def test_drift_and_unreadable_are_sorted() -> None:
    records = [
        SupersedeRecord("c", 30, 41),
        SupersedeRecord("b", 20, 40),
        SupersedeRecord("a", 20, 31),
        SupersedeRecord("d", 50, 60),
        SupersedeRecord("e", 45, 55),
        SupersedeRecord("f", 46, 55),
    ]
    states = CountingStates(
        {41: REPLACEMENT_MERGED, 40: REPLACEMENT_CLOSED_UNMERGED, 31: REPLACEMENT_MERGED, 60: None, 55: None}
    )

    report = superseded_drift(records, states)

    assert [(found.superseded, found.replacement) for found in report.drift] == [(20, 31), (20, 40), (30, 41)]
    assert report.unreadable == (55, 60)


def test_describe_names_a_merged_replacement() -> None:
    drift = SupersededDrift("1730", 10, 11, REPLACEMENT_MERGED)

    assert drift.describe() == "pull request #10 is superseded by #11, which is merged"


def test_describe_names_a_replacement_closed_without_merging() -> None:
    drift = SupersededDrift("1730", 10, 11, REPLACEMENT_CLOSED_UNMERGED)

    assert drift.describe() == "pull request #10 is superseded by #11, which is closed without merging"


def test_no_records_give_an_empty_report_without_lookups() -> None:
    states = CountingStates({})

    assert superseded_drift([], states) == DriftReport(drift=(), unreadable=())
    assert states.looked_up == []
