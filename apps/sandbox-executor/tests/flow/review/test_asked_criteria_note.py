from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass, field, replace
from functools import partial
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.acceptance_contract import (
    ACCEPTANCE_RECORD_KEY,
    CriterionVerdict,
    acceptance_record,
    acceptance_record_reusable,
    normalised_criterion,
    unmet_in_record,
)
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
from sandbox_executor.flow.review.asked_criteria_note import (
    _UNASKED_CRITERIA_KEY,
    _counted_record,
    _met_line,
    _result_line,
    _unmet_line,
)
from sandbox_executor.flow.review.loop import _run_engine_review_loop, run_review_loop
from sandbox_executor.flow.review.split_acceptance import (
    JUDGED_AT_ROOT_KEY,
    SPLIT_PART_KEY,
    evaluated_asked_record,
    met_note,
)
from sandbox_executor.flow.stages import review as review_stage
from sandbox_executor.flow.stages import review_unasked_criteria
from sandbox_executor.flow.stages.review_unasked_criteria import _name_criteria_the_review_does_not_judge

from tests.flow.review import test_split_part_acceptance as split_part
from tests.flow.review.test_acceptance_check import (
    CRITERIA,
    LoopSetup,
    RecordingResolver,
    ScriptedCheck,
    _issue_body,
    run_loop,
    verdicts_reply,
)
from tests.flow.review.test_acceptance_resume import _approved_context, _fake_github, _init_repo
from tests.flow.review.test_split_part_acceptance import review
from tests.flow.stages.test_review import _claude_quota_loop
from tests.process_helpers import write_json_lines

__all__ = ["review"]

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


@pytest.mark.parametrize("annotation", ["", " (slice: #11)"], ids=["plain", "with-a-slice-annotation"])
def test_a_superseded_criterion_is_neither_named_nor_asked(annotation: str) -> None:
    boxes = [_box(LISTED[0]), _box(f"~~{LISTED[1]}~~ superseded by #12{annotation}")]
    assert is_superseded(boxes[1]["text"])

    assert _unasked_criteria(boxes, LISTED, ()) == ()
    assert asked_criteria(boxes, LISTED, ()) == boxes[:1]


def test_a_ticked_and_attested_criterion_is_named_as_attested() -> None:
    boxes = [_box(LISTED[0], checked=True), _box(LISTED[1])]

    unasked = _unasked_criteria(boxes, LISTED, {normalised_criterion(LISTED[0])})

    assert _named(unasked) == [(LISTED[0], _ATTESTED_REASON)]


@pytest.mark.parametrize(
    "attested_text",
    ["Rewrite the scheduler", f"{LISTED[1]} (slice: #11)"],
    ids=["the-intent-does-not-list-it", "with-a-slice-annotation"],
)
def test_a_ticked_and_attested_criterion_is_named_as_attested_before_any_other_reason(attested_text: str) -> None:
    boxes = [_box(LISTED[0]), _box(attested_text, checked=True)]

    unasked = _unasked_criteria(boxes, LISTED, {normalised_criterion(attested_text)})

    assert _named(unasked) == [(attested_text, _ATTESTED_REASON)]
    assert asked_criteria(boxes, LISTED, {normalised_criterion(attested_text)}) == boxes[:1]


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


@pytest.mark.parametrize("sliced_at", [0, 1], ids=["sliced-box-first", "sliced-box-last"])
def test_an_unticked_box_the_intent_does_not_match_stands_for_its_wording_before_a_sliced_one(sliced_at: int) -> None:
    boxes = [_box("Rewrite the scheduler")]
    boxes.insert(sliced_at, _box("Rewrite the scheduler (slice: #11)"))

    assert _named(_unasked_criteria(boxes, LISTED, ())) == [("Rewrite the scheduler", _NO_INTENT_MATCH_REASON)]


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


HEAD = "c" * 40
MET_WORDS = "[Review Loop] Acceptance check: every asked criterion is met at"
NONE_ASKED_WORDS = "[Review Loop] Acceptance check: no criterion was asked at"
UNMET_WORDS = "[Review Loop] Acceptance check: 1 acceptance criteria unmet"
THIRD_NAMED = f"{WITH_A_TRAILING_NOTE} ({_NO_INTENT_MATCH_REASON})"
TWO_OF_THREE = f" Asked 2 of 3 criteria of the linked issue; not asked: {THIRD_NAMED}."
NOT_SHOWN = (LISTED[1], "the diff does not show it")


def _state(asked: Any, *unasked: str, **fields: Any) -> AskedIssueState:
    left_out = tuple({**_box(text), "reason": _NO_INTENT_MATCH_REASON} for text in unasked)
    return AskedIssueState(tuple(_box(text) for text in asked), {}, LISTED, unasked=left_out, **fields)


def _judged(asked: Any) -> dict[str, Any]:
    verdicts = [CriterionVerdict(text, "met", "the diff shows it") for text in asked]
    return acceptance_record(HEAD, asked, verdicts)


def _counted(asked: Any, *unasked: str, unmet: Any = ()) -> dict[str, Any]:
    issue_state = _state(asked, *unasked)
    return _counted_record(_judged(asked), issue_state, HEAD, unmet)


def test_the_met_line_states_two_of_three_and_names_the_third_behind_the_words_of_today() -> None:
    record = _counted(LISTED[:2], WITH_A_TRAILING_NOTE)

    assert _met_line(record, HEAD) == f"{MET_WORDS} {HEAD}.{TWO_OF_THREE}"
    assert _met_line(record, HEAD).startswith(met_note(record, HEAD))


def test_the_met_line_states_three_of_three_without_a_list() -> None:
    assert _met_line(_counted(LISTED), HEAD) == f"{MET_WORDS} {HEAD}. Asked 3 of 3 criteria of the linked issue."


def test_a_superseded_criterion_that_carries_a_slice_annotation_is_left_out_of_the_total(tmp_path: Path) -> None:
    forge = RecordingForge(_issue_text(LISTED[0], f"~~{LISTED[1]}~~ superseded by #12 (slice: #11)"))

    state = read_asked_issue_state(_context(tmp_path), forge)

    assert isinstance(state, AskedIssueState)
    record = _counted_record(_judged(state.criteria), state, HEAD, ())
    assert _met_line(record, HEAD) == f"{MET_WORDS} {HEAD}. Asked 1 of 1 criteria of the linked issue."


def test_criteria_that_differ_only_in_their_marks_are_counted_once() -> None:
    record = _counted((LISTED[0], f"`{LISTED[0]}`."))

    assert _met_line(record, HEAD).endswith(" Asked 1 of 1 criteria of the linked issue.")


def test_the_line_of_a_check_that_asked_nothing_does_not_say_that_every_criterion_is_met() -> None:
    line = _met_line(_counted((), *LISTED), HEAD)

    named = "; ".join(f"{text} ({_NO_INTENT_MATCH_REASON})" for text in LISTED)
    counted = f" Asked 0 of 3 criteria of the linked issue; not asked: {named}."
    assert line == f"{NONE_ASKED_WORDS} {HEAD}, so none was judged.{counted}"
    assert "every asked criterion is met" not in line


def test_the_unmet_line_keeps_its_words_in_front_of_the_count() -> None:
    record = _counted(LISTED[:2], WITH_A_TRAILING_NOTE, unmet=[NOT_SHOWN])
    unmet_named = f"{UNMET_WORDS}: {NOT_SHOWN[0]} ({NOT_SHOWN[1]})"

    assert _result_line(record, [NOT_SHOWN], HEAD) == f"{unmet_named}.{TWO_OF_THREE}"
    in_the_loop = _unmet_line(f"{unmet_named.split(': ', 1)[1]}; handing them to the resolver", record)
    assert in_the_loop == f"{unmet_named}; handing them to the resolver.{TWO_OF_THREE}"


OPEN_FOR_A_PERSON = (LISTED[0], "open for a person: a live run")
OPEN_WORDS = f"1 left open for a person: {OPEN_FOR_A_PERSON[0]} ({OPEN_FOR_A_PERSON[1]})"


@pytest.mark.parametrize(
    ("unmet", "words"),
    [
        ([OPEN_FOR_A_PERSON], f"[Review Loop] Acceptance check: {OPEN_WORDS}"),
        ([OPEN_FOR_A_PERSON, NOT_SHOWN], f"{UNMET_WORDS}: {NOT_SHOWN[0]} ({NOT_SHOWN[1]}). {OPEN_WORDS}"),
    ],
    ids=["only-open", "mixed"],
)
def test_the_result_line_names_what_waits_for_a_person_apart_from_what_code_can_meet(unmet: Any, words: str) -> None:
    record = _counted(LISTED[:2], WITH_A_TRAILING_NOTE, unmet=unmet)

    assert _result_line(record, unmet, HEAD) == f"{words}.{TWO_OF_THREE}"


KEPT_BEFORE_THE_COUNT = {
    "no-key": _judged(LISTED),
    "list-is-a-text": {**_judged(LISTED), _UNASKED_CRITERIA_KEY: THIRD_NAMED},
    "entry-without-reason": {**_judged(LISTED), _UNASKED_CRITERIA_KEY: [[WITH_A_TRAILING_NOTE]]},
    "entry-is-not-text": {**_judged(LISTED), _UNASKED_CRITERIA_KEY: [[WITH_A_TRAILING_NOTE, 3]]},
}


@pytest.mark.parametrize("record", KEPT_BEFORE_THE_COUNT.values(), ids=KEPT_BEFORE_THE_COUNT.keys())
def test_a_record_that_does_not_name_what_was_left_out_gets_the_text_of_today(record: dict[str, Any]) -> None:
    assert _met_line(record, HEAD) == met_note(record, HEAD) == f"{MET_WORDS} {HEAD}."
    assert _result_line(record, [NOT_SHOWN], HEAD) == f"{UNMET_WORDS}: {NOT_SHOWN[0]} ({NOT_SHOWN[1]})."


def test_a_check_without_a_record_gets_the_text_of_today() -> None:
    assert _met_line(None, HEAD) == met_note(None, HEAD)


def test_the_record_names_each_criterion_that_was_not_asked_with_its_reason() -> None:
    record = _counted(LISTED[:2], WITH_A_TRAILING_NOTE)

    assert record[_UNASKED_CRITERIA_KEY] == [[WITH_A_TRAILING_NOTE, _NO_INTENT_MATCH_REASON]]
    assert {key: value for key, value in record.items() if key != _UNASKED_CRITERIA_KEY} == evaluated_asked_record(
        _judged(LISTED[:2]), _state(LISTED[:2]), HEAD, ()
    )


@pytest.mark.parametrize("now_unasked", [(), ("Rewrite the scheduler",)], ids=["none-left-out", "another-left-out"])
def test_a_second_evaluation_replaces_the_list_of_the_first(now_unasked: tuple[str, ...]) -> None:
    first = _counted(LISTED[:2], WITH_A_TRAILING_NOTE)

    second = _counted_record(first, _state(LISTED[:2], *now_unasked), HEAD, ())

    assert second[_UNASKED_CRITERIA_KEY] == [[text, _NO_INTENT_MATCH_REASON] for text in now_unasked]


def test_a_record_with_the_list_is_reused_and_read_as_before() -> None:
    record = _counted(LISTED[:2], WITH_A_TRAILING_NOTE, unmet=[NOT_SHOWN])

    assert acceptance_record_reusable(record, LISTED[:2], HEAD, lambda _recorded, _current: False) is True
    assert unmet_in_record(record) == [NOT_SHOWN]
    assert unmet_in_record(_counted(LISTED[:2], WITH_A_TRAILING_NOTE)) == []


PART_STATE = AskedIssueState((), {}, LISTED, split_part="first-part", judged_at_root=LISTED)


def test_the_record_and_the_line_of_a_part_of_a_split_flow_stay_as_today() -> None:
    left_out = ({**_box(WITH_A_TRAILING_NOTE), "reason": _NO_INTENT_MATCH_REASON},)

    record = _counted_record(_judged(()), replace(PART_STATE, unasked=left_out), HEAD, ())

    assert record == evaluated_asked_record(_judged(()), PART_STATE, HEAD, ())
    assert (record[SPLIT_PART_KEY], _UNASKED_CRITERIA_KEY in record) == ("first-part", False)
    assert _met_line(record, HEAD) == met_note(record, HEAD)
    assert "Asked" not in _met_line(record, HEAD)


def test_a_part_does_not_keep_the_list_an_earlier_evaluation_left() -> None:
    of_the_root = _counted((), *LISTED)

    record = _counted_record(of_the_root, PART_STATE, HEAD, ())

    assert _UNASKED_CRITERIA_KEY not in record
    assert _met_line(record, HEAD) == met_note(record, HEAD)


LOOP_UNMATCHED = f"{CRITERIA[2]} (see the halt guide)"
LOOP_ISSUE = _issue_body((*CRITERIA[:2], LOOP_UNMATCHED))
LOOP_INTENT = {"acceptance_criteria": list(CRITERIA)}
LOOP_TWO_OF_THREE = (
    f" Asked 2 of 3 criteria of the linked issue; not asked: {LOOP_UNMATCHED} ({_NO_INTENT_MATCH_REASON})."
)


def _lines_holding(context: Any, phrase: str) -> list[str]:
    return [line[line.index("[Review Loop]") :] for line in context.logs if phrase in line]


def test_the_loop_states_two_of_three_behind_a_met_check(tmp_path: Path) -> None:
    check = ScriptedCheck(verdicts_reply())

    result, context = run_loop(tmp_path, check, LoopSetup(body=LOOP_ISSUE), intent_data=dict(LOOP_INTENT))

    assert [call["criteria"] for call in check.calls] == [list(CRITERIA[:2])]
    assert result["consensus"]["approved"] is True
    (line,) = _lines_holding(context, "Acceptance check:")
    assert line == f"{MET_WORDS} {check.calls[0]['head_sha']}.{LOOP_TWO_OF_THREE}"
    recorded = result["consensus"][ACCEPTANCE_RECORD_KEY]
    assert recorded[_UNASKED_CRITERIA_KEY] == [[LOOP_UNMATCHED, _NO_INTENT_MATCH_REASON]]
    assert recorded["criteria"] == list(CRITERIA[:2])


def test_the_loop_states_the_count_behind_an_unmet_check_and_blocks_as_today(tmp_path: Path) -> None:
    check, resolver = ScriptedCheck(verdicts_reply(CRITERIA[1])), RecordingResolver(disposition="rejected")
    setup = LoopSetup(body=LOOP_ISSUE, resolver=resolver, max_iterations=1)

    result, context = run_loop(tmp_path, check, setup, intent_data=dict(LOOP_INTENT))

    (line, *_later) = _lines_holding(context, "Acceptance check:")
    assert line.startswith(f"{UNMET_WORDS}: {CRITERIA[1]} (")
    assert line.endswith(f"; handing them to the resolver.{LOOP_TWO_OF_THREE}")
    assert result["consensus"]["approved"] is False
    assert [text for text, _reason in unmet_in_record(result["consensus"][ACCEPTANCE_RECORD_KEY]) or []] == [
        CRITERIA[1]
    ]
    (blocker,) = result["consensus_blockers"]
    assert blocker == line.removeprefix("[Review Loop] Acceptance check: ").split("; handing them")[0]
    assert "Asked" not in blocker and LOOP_UNMATCHED not in blocker


def test_the_loop_approves_as_today_when_no_criterion_is_asked_and_does_not_call_the_judge(tmp_path: Path) -> None:
    check = ScriptedCheck(verdicts_reply())
    intent = {"acceptance_criteria": ["Rewrite the scheduler"]}

    result, context = run_loop(tmp_path, check, LoopSetup(body=_issue_body()), intent_data=intent)

    assert (check.calls, result["consensus"]["approved"]) == ([], True)
    (line,) = _lines_holding(context, "Acceptance check:")
    assert line.startswith(f"{NONE_ASKED_WORDS} ")
    assert ", so none was judged. Asked 0 of 3 criteria of the linked issue; not asked: " in line
    assert all(f"{text} ({_NO_INTENT_MATCH_REASON})" in line for text in CRITERIA)
    assert not _lines_holding(context, "every asked criterion is met")


def test_a_part_of_a_split_flow_gets_the_line_and_the_record_of_today_from_the_loop(review: Any) -> None:
    flow = review(split_part.CHILD_INTENT, split_part.PLAN_BRANCH)

    (line,) = _lines_holding(flow.context, "Acceptance check:")
    assert line == met_note(flow.record, "reviewed-head")
    assert set(flow.record) == {*_judged(()), "evaluated_unmet", SPLIT_PART_KEY, JUDGED_AT_ROOT_KEY}
    assert "Asked" not in flow.log and "not asked" not in flow.log


RESUMED_ASKED = "Add `feature.py`"
RESUMED_UNMATCHED = "Rewrite the scheduler"
RESUMED_ONE_OF_TWO = (
    f" Asked 1 of 2 criteria of the linked issue; not asked: {RESUMED_UNMATCHED} ({_NO_INTENT_MATCH_REASON})."
)


@dataclass
class ResumedHead:
    context: FlowContext
    forge: Any
    head: str
    asked: list[list[str]] = field(default_factory=list)
    unmet: bool = False

    def judge(self, _context: FlowContext, target: Any, criteria: list[str], _base: str) -> dict[str, Any]:
        self.asked.append(list(criteria))
        return verdicts_reply(*(criteria if self.unmet else ()), evidence=("feature.py",))(target.head_sha, criteria)

    @property
    def result_lines(self) -> list[str]:
        return _lines_holding(self.context, "Acceptance check:")


def _resumed_head(tmp_path: Path, stored_record: bool, **fields: Any) -> ResumedHead:
    repo, head = _init_repo(tmp_path)
    judged = [CriterionVerdict(RESUMED_ASKED, "met", "present", ("feature.py",))]
    record = acceptance_record(head, [RESUMED_ASKED], judged) if stored_record else None
    context = _approved_context(repo, head, record=record)
    context.intent_data["acceptance_criteria"] = [RESUMED_ASKED]
    return ResumedHead(context, _fake_github(repo, [RESUMED_ASKED, RESUMED_UNMATCHED]), head, **fields)


def _no_reviewer(*_args: Any, **_kwargs: Any) -> list[Any]:
    raise AssertionError("a resumed approved head dispatches no reviewer")


RESUMED_THROUGH = {
    "through_the_engine": _run_engine_review_loop,
    "through_the_review_loop": partial(
        run_review_loop, target="feature", auto_pr=False, skip_post=True, run_ensemble_fn=_no_reviewer
    ),
}


@pytest.mark.parametrize("entry", RESUMED_THROUGH.values(), ids=RESUMED_THROUGH.keys())
@pytest.mark.parametrize("stored_record", [True, False], ids=["covering-record", "no-record"])
def test_a_resumed_approved_head_states_the_count_behind_its_met_line(
    tmp_path: Path, entry: Any, stored_record: bool
) -> None:
    resumed = _resumed_head(tmp_path, stored_record)

    result = entry(resumed.context, github=resumed.forge, run_acceptance_check_fn=resumed.judge)

    assert result["approved"] is True
    assert resumed.asked == ([] if stored_record else [[RESUMED_ASKED]])
    assert resumed.result_lines == [f"{MET_WORDS} {resumed.head}.{RESUMED_ONE_OF_TWO}"]
    recorded = result["consensus"][ACCEPTANCE_RECORD_KEY]
    assert recorded[_UNASKED_CRITERIA_KEY] == [[RESUMED_UNMATCHED, _NO_INTENT_MATCH_REASON]]


def test_a_resumed_approved_head_states_the_count_behind_its_unmet_line(tmp_path: Path) -> None:
    resumed = _resumed_head(tmp_path, stored_record=False, unmet=True)

    result = _run_engine_review_loop(resumed.context, github=resumed.forge, run_acceptance_check_fn=resumed.judge)

    assert result["approved"] is False
    assert f"1 acceptance criteria unmet: {RESUMED_ASKED}" in result["error"] and "Asked" not in result["error"]
    (line,) = resumed.result_lines
    assert line.startswith(f"{UNMET_WORDS}: {RESUMED_ASKED} (") and line.endswith(f").{RESUMED_ONE_OF_TWO}")
    assert "handing them to the resolver" not in line


EARLY_WORDS = "[Review Loop] Acceptance criteria: "
HELD_AT_THE_GATE = (
    "that no criterion of the intent matches are not judged by this review, "
    "and the terminal gate will hold the pull request for them: "
)
NOT_MADE = f"{EARLY_WORDS}the comparison of the issue criteria with the intent was not made: "
NOT_READ = f"linked issue #{ISSUE_NUMBER} could not be read"
MATCHED_AND_UNMATCHED = (LISTED[0], LISTED[1], WITH_A_TRAILING_NOTE)


def _named_before_the_review(context: FlowContext, forge: RecordingForge) -> list[str]:
    _name_criteria_the_review_does_not_judge(context, forge)
    return _lines_holding(context, "Acceptance criteria:")


def test_an_unticked_criterion_that_the_intent_does_not_match_is_named_with_the_note_about_the_gate(
    tmp_path: Path,
) -> None:
    forge = RecordingForge(_issue_text(*MATCHED_AND_UNMATCHED))

    lines = _named_before_the_review(_context(tmp_path), forge)

    counted = f"1 unticked criteria of linked issue #{ISSUE_NUMBER} "
    assert lines == [f"{EARLY_WORDS}{counted}{HELD_AT_THE_GATE}{WITH_A_TRAILING_NOTE}"]
    assert forge.calls == [ISSUE_READ]


def test_each_unmatched_criterion_is_named_once_in_the_order_of_the_issue(tmp_path: Path) -> None:
    forge = RecordingForge(
        _issue_text("Rewrite the scheduler", LISTED[0], WITH_A_TRAILING_NOTE), ["- [ ] Rewrite the scheduler"]
    )

    (line,) = _named_before_the_review(_context(tmp_path), forge)

    assert line.startswith(f"{EARLY_WORDS}2 unticked criteria of linked issue #{ISSUE_NUMBER} ")
    assert line.endswith(f"{HELD_AT_THE_GATE}Rewrite the scheduler; {WITH_A_TRAILING_NOTE}")


def test_an_unmatched_criterion_listed_behind_a_sliced_box_of_its_wording_is_named(tmp_path: Path) -> None:
    forge = RecordingForge(_issue_text("Rewrite the scheduler (slice: #11)", "Rewrite the scheduler", LISTED[0]))

    (line,) = _named_before_the_review(_context(tmp_path), forge)

    assert line.endswith(f"{HELD_AT_THE_GATE}Rewrite the scheduler")


NOT_NAMED_EARLY = {
    "ticked-without-attestation": "- [x] Rewrite the scheduler",
    "superseded": "~~Rewrite the scheduler~~ superseded by #12",
    "sliced": "Rewrite the scheduler (slice: #11)",
    "matched": LISTED[2],
}


@pytest.mark.parametrize("third", NOT_NAMED_EARLY.values(), ids=NOT_NAMED_EARLY.keys())
def test_a_criterion_the_gate_does_not_hold_the_pull_request_for_is_not_named(tmp_path: Path, third: str) -> None:
    forge = RecordingForge(_issue_text(LISTED[0], LISTED[1], third))

    assert _named_before_the_review(_context(tmp_path), forge) == []
    assert forge.calls == [ISSUE_READ]


@pytest.mark.parametrize("criteria", [None, ()], ids=["no-list", "empty-list"])
def test_an_intent_without_criteria_names_nothing_before_the_review(tmp_path: Path, criteria: Any) -> None:
    forge = RecordingForge(_issue_text(*MATCHED_AND_UNMATCHED, "Rewrite the scheduler"))

    assert _named_before_the_review(_context(tmp_path, criteria), forge) == []


def test_a_dry_run_reads_no_issue_and_names_nothing(tmp_path: Path) -> None:
    forge = RecordingForge(_issue_text(*MATCHED_AND_UNMATCHED))

    assert _named_before_the_review(_context(tmp_path, dry_run=True), forge) == []
    assert forge.calls == []


def test_a_flow_without_a_linked_issue_reads_no_issue_and_names_nothing(tmp_path: Path) -> None:
    forge, context = RecordingForge(_issue_text(*MATCHED_AND_UNMATCHED)), _context(tmp_path)
    del context.intent_data["work_item"]

    assert _named_before_the_review(context, forge) == []
    assert forge.calls == []


UNREADABLE_ISSUES = {
    "failing-exit-code": ({"exit_code": 1}, f"{NOT_READ} (gh exit code 1)"),
    "unavailable-forge": ({"available": False}, f"{NOT_READ}: the GitHub CLI is unavailable"),
    "raised-error": ({"raised": OSError("the socket closed")}, f"{NOT_READ}: OSError"),
}


@pytest.mark.parametrize(("forge_state", "cause"), UNREADABLE_ISSUES.values(), ids=UNREADABLE_ISSUES.keys())
def test_an_unreadable_issue_is_logged_as_a_comparison_that_was_not_made(
    tmp_path: Path, forge_state: dict[str, Any], cause: str
) -> None:
    forge = RecordingForge(_issue_text(*MATCHED_AND_UNMATCHED), **forge_state)

    assert _named_before_the_review(_context(tmp_path), forge) == [f"{NOT_MADE}{cause}; the review goes on."]


@pytest.mark.parametrize("error", [OSError("the socket closed"), ValueError("an embedded null byte")])
def test_an_error_the_read_does_not_answer_itself_is_logged_by_its_type(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    def failing_read(*_args: Any, **_kwargs: Any) -> None:
        raise error

    monkeypatch.setattr(review_unasked_criteria, "read_asked_issue_state", failing_read)

    lines = _named_before_the_review(_context(tmp_path), RecordingForge())

    assert lines == [f"{NOT_MADE}{type(error).__name__}; the review goes on."]


@pytest.mark.parametrize("own_criteria", [None, split_part.CRITERIA[:1]], ids=["no-own-list", "own-list"])
def test_a_part_of_a_split_flow_reads_no_issue_and_gets_no_line(tmp_path: Path, own_criteria: Any) -> None:
    write_json_lines(tmp_path / split_part.LEDGER / "plans.jsonl", [split_part.PLAN_ROW])
    forge = RecordingForge(_issue_text(*split_part.CRITERIA), available=False)
    context = _context(tmp_path, own_criteria)
    context.intent_data = {**split_part.CHILD_INTENT, **context.intent_data, "slug": split_part.CHILD_INTENT["slug"]}
    context.intent_data["target_branch"] = split_part.PLAN_BRANCH

    assert _named_before_the_review(context, forge) == []
    assert (forge.calls, context.logs) == ([], [])


def test_a_stage_that_steps_down_names_the_criteria_once_and_before_its_first_review(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    forge = RecordingForge(_issue_text(*MATCHED_AND_UNMATCHED))
    context = _context(tmp_path, agent="claude-agent", model="claude-opus-5-5", token_reduce=False)
    approved = {"consensus": {"approved": True}, "pr": None, "reviewers": []}
    scripted, named_when_a_review_starts = [_claude_quota_loop(), approved], []

    def review_loop(call_context: FlowContext, **_kwargs: Any) -> dict[str, Any]:
        named_when_a_review_starts.append(len(_lines_holding(call_context, "Acceptance criteria:")))
        return scripted.pop(0)

    monkeypatch.setattr(review_stage, "GitHubAdapter", lambda *_a, **_kw: forge)
    monkeypatch.setattr(review_stage, "_run_engine_review_loop", review_loop)
    monkeypatch.setattr(review_stage, "hold_superseded_prs", lambda *_a, **_kw: None)

    loop_res, step_downs = review_stage._review_loop_with_step_down(context)

    assert (loop_res, len(step_downs), context.model) == (approved, 1, "claude-sonnet-4-6")
    assert named_when_a_review_starts == [1, 1]
    assert forge.calls == [ISSUE_READ]
