from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.acceptance_contract import normalised_criterion
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.criterion_evidence import AskedIssueState, read_asked_issue_state
from sandbox_executor.flow.issue_criteria import (
    _ATTESTED_REASON,
    _NO_INTENT_MATCH_REASON,
    _SLICE_CARD_REASON,
    _unasked_criteria,
    asked_criteria,
    collect_issue_boxes,
    is_superseded,
)

LISTED = ("The handler returns the greeting", "The greeting names the caller", "The greeting is logged once")
WITH_A_TRAILING_NOTE = f"{LISTED[2]} (see the logging guide)"
ISSUE_NUMBER = 42
ISSUE_READ = ["issue", "view", str(ISSUE_NUMBER), "--json", "body,comments"]


def _box(text: str, checked: bool = False, source: str = "body") -> dict[str, Any]:
    return {"source": source, "comment_id": None, "line_index": 0, "checked": checked, "text": text}


def _named(unasked: Any) -> list[tuple[str, str]]:
    return [(str(box["text"]), str(box["reason"])) for box in unasked]


def _issue_text(*lines: str) -> str:
    return "## Acceptance\n\n" + "\n".join(line if line.startswith("- [") else f"- [ ] {line}" for line in lines)


@dataclass
class RecordingForge:
    body: str = ""
    comments: list[str] = field(default_factory=list)
    available: bool = True
    exit_code: int = 0
    raised: Exception | None = None
    calls: list[list[str]] = field(default_factory=list)

    def gh(self, args: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        self.calls.append(list(args))
        if self.raised is not None:
            raise self.raised
        issue = {"body": self.body, "comments": [{"body": comment, "id": 7} for comment in self.comments]}
        return subprocess.CompletedProcess(args, self.exit_code, json.dumps(issue) if self.exit_code == 0 else "", "")


def _context(tmp_path: Path, criteria: Any = LISTED, **fields: Any) -> FlowContext:
    intent = {"slug": "greeting", "work_item": ISSUE_NUMBER, "target_branch": "main"}
    if criteria is not None:
        intent["acceptance_criteria"] = list(criteria)
    return FlowContext(target_worktree=str(tmp_path), intent_data=intent, **fields)


def test_criteria_the_intent_lists_are_all_asked_and_none_is_named() -> None:
    boxes = [_box(text) for text in LISTED]

    assert _unasked_criteria(boxes, LISTED, ()) == ()
    assert asked_criteria(boxes, LISTED, ()) == boxes


def test_criteria_the_intent_does_not_list_are_all_named_as_unmatched() -> None:
    boxes = [_box("Rewrite the scheduler"), _box("Retire the old queue")]

    unasked = _unasked_criteria(boxes, LISTED, ())

    assert _named(unasked) == [(box["text"], _NO_INTENT_MATCH_REASON) for box in boxes]
    assert asked_criteria(boxes, LISTED, ()) == []


def test_an_intent_without_criteria_matches_every_criterion() -> None:
    boxes = [_box("Rewrite the scheduler"), _box(LISTED[0])]

    assert _unasked_criteria(boxes, (), ()) == ()


def test_a_criterion_that_differs_by_a_trailing_note_in_brackets_is_named_as_unmatched() -> None:
    boxes = [_box(LISTED[0]), _box(LISTED[1]), _box(WITH_A_TRAILING_NOTE)]

    unasked = _unasked_criteria(boxes, LISTED, ())

    assert _named(unasked) == [(WITH_A_TRAILING_NOTE, _NO_INTENT_MATCH_REASON)]
    assert unasked[0]["checked"] is False


def test_a_sliced_criterion_is_named_with_its_slice_card() -> None:
    boxes = [_box(LISTED[0]), _box(f"{LISTED[1]} (slice: #11)")]

    assert _named(_unasked_criteria(boxes, LISTED, ())) == [(f"{LISTED[1]} (slice: #11)", _SLICE_CARD_REASON)]


def test_a_superseded_criterion_is_neither_named_nor_asked() -> None:
    boxes = [_box(LISTED[0]), _box(f"~~{LISTED[1]}~~ superseded by #12")]

    assert _unasked_criteria(boxes, LISTED, ()) == ()
    assert asked_criteria(boxes, LISTED, ()) == boxes[:1]


def test_a_ticked_and_attested_criterion_is_named_as_attested() -> None:
    boxes = [_box(LISTED[0], checked=True), _box(LISTED[1])]

    unasked = _unasked_criteria(boxes, LISTED, {normalised_criterion(LISTED[0])})

    assert _named(unasked) == [(LISTED[0], _ATTESTED_REASON)]


def test_a_ticked_criterion_without_attestation_that_the_intent_lists_is_asked() -> None:
    boxes = [_box(LISTED[0], checked=True), _box(LISTED[1])]

    assert _unasked_criteria(boxes, LISTED, ()) == ()
    assert asked_criteria(boxes, LISTED, ()) == boxes


def test_a_ticked_criterion_without_attestation_that_the_intent_does_not_list_is_named_as_ticked() -> None:
    boxes = [_box(LISTED[0]), _box("Rewrite the scheduler", checked=True)]

    (unasked,) = _unasked_criteria(boxes, LISTED, ())

    assert (unasked["text"], unasked["reason"], unasked["checked"]) == (boxes[1]["text"], _NO_INTENT_MATCH_REASON, True)


def test_a_criterion_in_the_body_and_in_a_comment_is_named_once() -> None:
    boxes = [_box("Rewrite the scheduler", checked=True, source="comment"), _box("Rewrite the `scheduler`.")]

    (unasked,) = _unasked_criteria(boxes, LISTED, ())

    assert (unasked["text"], unasked["checked"]) == ("Rewrite the `scheduler`.", False)


def test_a_wording_asked_through_one_box_is_not_named_through_another() -> None:
    boxes = [_box(LISTED[0]), _box(f"{LISTED[0]} (slice: #11)")]

    assert _unasked_criteria(boxes, LISTED, ()) == ()
    assert asked_criteria(boxes, LISTED, ()) == boxes[:1]


def test_a_struck_criterion_without_a_superseding_reference_follows_the_other_rules() -> None:
    struck = _box(f"~~{LISTED[0]}~~")
    assert not is_superseded(struck["text"])

    assert _named(_unasked_criteria([struck], LISTED, ())) == [(struck["text"], _NO_INTENT_MATCH_REASON)]
    assert _unasked_criteria([struck], (), ()) == ()
    assert asked_criteria([struck], (), ()) == [struck]


MIXED_BOXES = [
    _box(LISTED[0]),
    _box(LISTED[0], checked=True, source="comment"),
    _box(f"{LISTED[1]} (slice: #11)"),
    _box(LISTED[2], checked=True),
    _box(WITH_A_TRAILING_NOTE),
    _box("Rewrite the scheduler", checked=True),
    _box("Rewrite the scheduler"),
    _box("~~Retire the old queue~~ superseded by #12"),
    _box("Retire the new queue (slice: #13)", checked=True),
]
ATTESTED_WORDINGS = {normalised_criterion(LISTED[2])}


@pytest.mark.parametrize("intent_criteria", [LISTED, LISTED[:1], ()], ids=["all-listed", "one-listed", "none-listed"])
def test_every_criterion_that_is_not_superseded_is_either_asked_or_named(intent_criteria: tuple[str, ...]) -> None:
    asked = {
        normalised_criterion(box["text"]) for box in asked_criteria(MIXED_BOXES, intent_criteria, ATTESTED_WORDINGS)
    }
    unasked = [
        normalised_criterion(box["text"]) for box in _unasked_criteria(MIXED_BOXES, intent_criteria, ATTESTED_WORDINGS)
    ]
    counted = {normalised_criterion(box["text"]) for box in MIXED_BOXES if not is_superseded(box["text"])}

    assert len(unasked) == len(set(unasked))
    assert asked.isdisjoint(unasked)
    assert asked | set(unasked) == counted


def test_the_issue_state_carries_the_criteria_that_are_not_asked(tmp_path: Path) -> None:
    forge = RecordingForge(_issue_text(LISTED[0], LISTED[1], WITH_A_TRAILING_NOTE))

    state = read_asked_issue_state(_context(tmp_path), forge)

    assert isinstance(state, AskedIssueState)
    assert state.criteria == list(LISTED[:2])
    assert _named(state.unasked) == [(WITH_A_TRAILING_NOTE, _NO_INTENT_MATCH_REASON)]
    assert collect_issue_boxes({"body": forge.body})[2] == {k: v for k, v in state.unasked[0].items() if k != "reason"}


def test_an_issue_state_built_from_three_values_names_no_unasked_criterion() -> None:
    assert AskedIssueState((), {}, ()).unasked == ()
