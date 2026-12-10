from __future__ import annotations

import pytest

from scripts.ci_bookkeeping_chain import Decision
from scripts.merge_queue_head import (
    BUILDING_STATES,
    RUN_RULES,
    SKIP_RULES,
    QueueEntry,
    decide,
    parse_entries,
)

OWN_SHA = "a" * 40
LATER_SHA = "b" * 40
EARLIER_SHA = "c" * 40


def queue_answer(nodes: object) -> dict[str, object]:
    return {"data": {"repository": {"mergeQueue": {"entries": {"nodes": nodes}}}}}


def test_the_last_built_entry_is_the_head_of_the_window() -> None:
    entries = (QueueEntry(1, "MERGEABLE", EARLIER_SHA), QueueEntry(2, "AWAITING_CHECKS", OWN_SHA))

    assert decide(OWN_SHA, entries) == Decision(False, "head-of-window", "entry 2")


@pytest.mark.parametrize("state", sorted(BUILDING_STATES))
def test_a_later_building_entry_skips_and_names_both_positions(state: str) -> None:
    entries = (
        QueueEntry(1, "AWAITING_CHECKS", OWN_SHA),
        QueueEntry(2, "AWAITING_CHECKS", EARLIER_SHA),
        QueueEntry(3, state, LATER_SHA),
    )

    assert decide(OWN_SHA, entries) == Decision(
        True, "later-entry-building", f"entry 1 is in the tree of entry 3 ({state})"
    )


@pytest.mark.parametrize("state", ["QUEUED", "UNMERGEABLE", "LOCKED"])
def test_a_later_entry_that_is_not_building_does_not_skip(state: str) -> None:
    entries = (QueueEntry(1, "AWAITING_CHECKS", OWN_SHA), QueueEntry(2, state, None))

    assert decide(OWN_SHA, entries) == Decision(False, "head-of-window", "entry 1")


def test_only_earlier_building_entries_leave_the_entry_at_the_head() -> None:
    entries = (QueueEntry(1, "MERGEABLE", EARLIER_SHA), QueueEntry(2, "AWAITING_CHECKS", LATER_SHA))
    entries += (QueueEntry(3, "AWAITING_CHECKS", OWN_SHA),)

    assert decide(OWN_SHA, entries).rule == "head-of-window"


@pytest.mark.parametrize(
    "entries",
    [
        (),
        (QueueEntry(1, "AWAITING_CHECKS", LATER_SHA),),
        (QueueEntry(1, "QUEUED", None), QueueEntry(2, "AWAITING_CHECKS", LATER_SHA)),
    ],
)
def test_a_missing_entry_runs_the_legs(entries: tuple[QueueEntry, ...]) -> None:
    assert decide(OWN_SHA, entries) == Decision(False, "entry-not-found", OWN_SHA)


def test_a_well_formed_answer_parses_with_a_null_head_commit() -> None:
    answer = queue_answer(
        [
            {"position": 1, "state": "AWAITING_CHECKS", "headCommit": {"oid": OWN_SHA}},
            {"position": 2, "state": "QUEUED", "headCommit": None},
        ]
    )

    assert parse_entries(answer) == (QueueEntry(1, "AWAITING_CHECKS", OWN_SHA), QueueEntry(2, "QUEUED", None))


@pytest.mark.parametrize(
    "answer",
    [
        [],
        {"errors": [{"type": "FORBIDDEN"}]},
        {"data": None},
        {"data": {"repository": {"mergeQueue": None}}},
        queue_answer({}),
        queue_answer(["not a node"]),
        queue_answer([{"position": "1", "state": "QUEUED", "headCommit": None}]),
        queue_answer([{"position": True, "state": "QUEUED", "headCommit": None}]),
        queue_answer([{"position": 1, "headCommit": None}]),
        queue_answer([{"position": 1, "state": "QUEUED", "headCommit": OWN_SHA}]),
        queue_answer([{"position": 1, "state": "QUEUED", "headCommit": {"oid": 7}}]),
    ],
)
def test_a_refused_or_malformed_answer_is_an_error(answer: object) -> None:
    with pytest.raises(ValueError):
        parse_entries(answer)


def test_the_rule_sets_are_disjoint_and_ordered() -> None:
    assert RUN_RULES == ("not-merge-group", "head-of-window", "entry-not-found", "lookup-failed")
    assert SKIP_RULES == ("later-entry-building",)
    assert not set(RUN_RULES) & set(SKIP_RULES)
