from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass, field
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
    return acceptance_record(HEAD, asked, [CriterionVerdict(text, "met", "the diff shows it") for text in asked])


def _counted(asked: Any, *unasked: str, unmet: Any = ()) -> dict[str, Any]:
    return _counted_record(_judged(asked), _state(asked, *unasked), HEAD, unmet)


def test_the_met_line_states_two_of_three_and_names_the_third_behind_the_words_of_today() -> None:
    record = _counted(LISTED[:2], WITH_A_TRAILING_NOTE)

    assert _met_line(record, HEAD) == f"{MET_WORDS} {HEAD}.{TWO_OF_THREE}"
    assert _met_line(record, HEAD).startswith(met_note(record, HEAD))


def test_the_met_line_states_three_of_three_without_a_list() -> None:
    assert _met_line(_counted(LISTED), HEAD) == f"{MET_WORDS} {HEAD}. Asked 3 of 3 criteria of the linked issue."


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


def _part_state(**fields: Any) -> AskedIssueState:
    return AskedIssueState((), {}, LISTED, split_part="first-part", judged_at_root=LISTED, **fields)


def test_the_record_and_the_line_of_a_part_of_a_split_flow_stay_as_today() -> None:
    left_out = ({**_box(WITH_A_TRAILING_NOTE), "reason": _NO_INTENT_MATCH_REASON},)

    record = _counted_record(_judged(()), _part_state(unasked=left_out), HEAD, ())

    assert record == evaluated_asked_record(_judged(()), _part_state(), HEAD, ())
    assert (record[SPLIT_PART_KEY], _UNASKED_CRITERIA_KEY in record) == ("first-part", False)
    assert _met_line(record, HEAD) == met_note(record, HEAD)
    assert "Asked" not in _met_line(record, HEAD)


def test_a_part_does_not_keep_the_list_an_earlier_evaluation_left() -> None:
    of_the_root = _counted((), *LISTED)

    record = _counted_record(of_the_root, _part_state(), HEAD, ())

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

    def through_the_engine(self) -> dict[str, Any]:
        return _run_engine_review_loop(self.context, github=self.forge, run_acceptance_check_fn=self.judge)

    def through_the_review_loop(self) -> dict[str, Any]:
        return run_review_loop(
            self.context,
            target="feature",
            auto_pr=False,
            skip_post=True,
            github=self.forge,
            run_ensemble_fn=self._no_reviewer,
            run_acceptance_check_fn=self.judge,
        )

    def _no_reviewer(self, *_args: Any, **_kwargs: Any) -> list[Any]:
        raise AssertionError("a resumed approved head dispatches no reviewer")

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


@pytest.mark.parametrize("entry", ["through_the_engine", "through_the_review_loop"])
@pytest.mark.parametrize("stored_record", [True, False], ids=["covering-record", "no-record"])
def test_a_resumed_approved_head_states_the_count_behind_its_met_line(
    tmp_path: Path, entry: str, stored_record: bool
) -> None:
    resumed = _resumed_head(tmp_path, stored_record)

    result = getattr(resumed, entry)()

    assert result["approved"] is True
    assert resumed.asked == ([] if stored_record else [[RESUMED_ASKED]])
    assert resumed.result_lines == [f"{MET_WORDS} {resumed.head}.{RESUMED_ONE_OF_TWO}"]
    recorded = result["consensus"][ACCEPTANCE_RECORD_KEY]
    assert recorded[_UNASKED_CRITERIA_KEY] == [[RESUMED_UNMATCHED, _NO_INTENT_MATCH_REASON]]


def test_a_resumed_approved_head_states_the_count_behind_its_unmet_line(tmp_path: Path) -> None:
    resumed = _resumed_head(tmp_path, stored_record=False, unmet=True)

    result = resumed.through_the_engine()

    assert result["approved"] is False
    assert f"1 acceptance criteria unmet: {RESUMED_ASKED}" in result["error"] and "Asked" not in result["error"]
    (line,) = resumed.result_lines
    assert line.startswith(f"{UNMET_WORDS}: {RESUMED_ASKED} (") and line.endswith(f").{RESUMED_ONE_OF_TWO}")
    assert "handing them to the resolver" not in line
