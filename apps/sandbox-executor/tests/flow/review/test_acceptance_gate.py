from __future__ import annotations

from pathlib import Path

import pytest
from sandbox_executor.flow import FlowContext
from sandbox_executor.flow.review.acceptance_gate import (
    AcceptanceGateResult,
    acceptance_gate_blockers,
    evaluate_acceptance_notes,
    resolve_execution_notes_path,
)
from sandbox_executor.flow.review.adjudication import Adjudication
from sandbox_executor.flow.review.approval_gates import (
    APPROVED_REVIEWERS,
    IterationGates,
    diff_gate_of,
    record_iteration_gates,
)
from sandbox_executor.flow.review.verdict import consensus_blockers, decide_returned_consensus
from sandbox_executor.review_ensemble import ConsensusVerdict

from tests.review_fakes import clean_reviewer

BRANCH = "some-intent/P-1797327390-PIA-Q3AOM/E-1797341935-PIA-Q3AOM"
HEAD = "a" * 40
CRITERIA = [
    "Selection coverage reaches the required 35 percent threshold",
    "Unit tests pass on the flow branch",
]
NOTES_REL = "executions/E-1797341935-PIA-Q3AOM.md"
NOTES_WITH_AN_OPEN_BOX = """# Execution Record: E-1797341935

## Summary

The measured selection coverage is 27.8 percent.

## Tests Run

Unit selection tests: 9 failed, 12 passed.

## Acceptance Criteria

- [x] the unit tests pass
- [ ] the selection coverage reaches 35 percent
"""
OPEN_BOX_BLOCKER = f"{NOTES_REL}:14: unchecked acceptance checklist item: the selection coverage reaches 35 percent"
VERDICT_DESCRIPTION_LINES = (
    "  verdict on a criterion that asks only that tests or CI pass, are decided by CI. An `unmet` verdict stays unmet.",
    "  and a head with no covering record; a person's tick on an unmet criterion stays; an engine untick is rolled "
    "back when",
    "  `not shown by a diff`, stays unmet on `unmet`, and a behavioural criterion with empty evidence stays unmet.",
)
EARLIER_RUN_COUNT_LINES = (
    "  (pre-fix reproduction): `2 failed, 12 deselected in 1.42s`",
    "- `uv run task test`: `1 failed, 26040 passed, 10 skipped in 945.80s` (single failure:",
    "- Amended Step 6 full suite (`uv run task test`): `11 failed, 26353 passed, 10 skipped in 803.08s` (caught",
)
RULE_AND_REASON_LINES = ("An `unmet` verdict stays unmet.", "so a test would have failed in CI")


def _ctx(tmp_path: Path, *, execution_branch: str | None = None, criteria: list | None = None) -> FlowContext:
    intent_data = {} if criteria is None else {"acceptance_criteria": criteria}
    return FlowContext(
        repo_dir=str(tmp_path),
        intent_data=intent_data,
        execution_branch=execution_branch,
        agent="a",
        model="m",
        token_reduce=False,
    )


def _write_notes(tmp_path: Path, text: str) -> None:
    notes = tmp_path / NOTES_REL
    notes.parent.mkdir(parents=True, exist_ok=True)
    notes.write_text(text, encoding="utf-8")


def test_an_open_acceptance_box_withholds_consensus_despite_clean_reviewers(tmp_path):
    _write_notes(tmp_path, NOTES_WITH_AN_OPEN_BOX)
    ctx = _ctx(tmp_path, execution_branch=BRANCH, criteria=list(CRITERIA))
    reviewers = [clean_reviewer(1), clean_reviewer(2), clean_reviewer(3)]

    blockers = acceptance_gate_blockers(ctx, str(tmp_path))
    assert blockers == (OPEN_BOX_BLOCKER,)

    withheld = consensus_blockers(reviewers, None, Adjudication(), acceptance_blockers=blockers)
    assert withheld
    assert decide_returned_consensus(reviewers, 3, True, True, withheld) is ConsensusVerdict.CHANGES_REQUESTED

    gates = IterationGates(HEAD, 1, reviewers, len(reviewers), True, [], True, {}, "main", None)
    record_iteration_gates(ctx, gates, ConsensusVerdict.APPROVED)
    assert diff_gate_of(ctx).approved is False
    assert APPROVED_REVIEWERS not in ctx.review_state
    assert any(f"[Review Loop] Acceptance gate blocker: {OPEN_BOX_BLOCKER}" in line for line in ctx.logs)


def test_unchecked_acceptance_checklist_items_become_blockers():
    notes = "## Acceptance Criteria\n\n- [x] tests pass\n- [ ] lint clean\n- [ ]\n"
    result = evaluate_acceptance_notes(CRITERIA, notes, NOTES_REL)

    assert result.passed is False
    assert result.blockers == (
        f"{NOTES_REL}:4: unchecked acceptance checklist item: lint clean",
        f"{NOTES_REL}:5: unchecked acceptance checklist item: unnamed item",
    )
    assert result.checked_criteria == 1
    assert result.notes_path == NOTES_REL


def test_open_boxes_block_without_a_location_when_no_notes_path_is_given():
    notes = "## Acceptance Criteria\n\n- [x] tests pass\n- [ ] lint clean\n- [ ] docs updated\n"
    result = evaluate_acceptance_notes(CRITERIA, notes)

    assert result.passed is False
    assert result.blockers == (
        "unchecked acceptance checklist item: lint clean",
        "unchecked acceptance checklist item: docs updated",
    )
    assert result.checked_criteria == 1 and result.notes_path is None


def test_an_open_box_outside_the_acceptance_section_does_not_block():
    notes = "## Acceptance Criteria\n\n- [x] tests pass\n\n## Follow-ups\n\n- [ ] rename the helper\n"
    result = evaluate_acceptance_notes(CRITERIA, notes, NOTES_REL)

    assert result.passed is True and result.blockers == ()


def test_all_met_notes_pass_and_count_checked_boxes(tmp_path):
    notes = "## Verification\n\n- [x] threshold reached\n- [x] unit tests pass\n\nAll acceptance criteria are met.\n"
    result = evaluate_acceptance_notes(CRITERIA, notes, NOTES_REL)

    assert result.passed is True and result.blockers == ()
    assert result.checked_criteria == 2


def test_missing_notes_never_block(tmp_path):
    ctx = _ctx(tmp_path, execution_branch=BRANCH, criteria=list(CRITERIA))

    assert resolve_execution_notes_path(ctx, str(tmp_path)) is None
    assert acceptance_gate_blockers(ctx, str(tmp_path)) == ()


def test_a_branch_outside_the_notes_convention_has_no_notes_path(tmp_path):
    ctx = _ctx(tmp_path, execution_branch="main", criteria=list(CRITERIA))

    assert resolve_execution_notes_path(ctx, str(tmp_path)) is None
    assert acceptance_gate_blockers(ctx, str(tmp_path)) == ()


def test_empty_criteria_and_missing_intent_key_pass(tmp_path):
    assert evaluate_acceptance_notes([], NOTES_WITH_AN_OPEN_BOX, NOTES_REL) == AcceptanceGateResult(
        True, (), 0, NOTES_REL
    )
    assert evaluate_acceptance_notes(["  ", ""], NOTES_WITH_AN_OPEN_BOX, NOTES_REL).passed is True
    assert acceptance_gate_blockers(_ctx(tmp_path, execution_branch=BRANCH), str(tmp_path)) == ()


def test_unrelated_failed_prose_and_zero_failures_produce_no_blockers():
    notes = "## Notes\n\nThe build machine failed overnight.\n\ncoverage checks: 0 failed\n"
    result = evaluate_acceptance_notes(["Documentation is complete"], notes)

    assert result.passed is True and result.blockers == ()


def test_zero_failure_counts_still_never_block():
    result = evaluate_acceptance_notes(CRITERIA, "# Tests Run\n\n0 tests failed.\n\nTests failed: 0\n")

    assert result.passed is True and result.blockers == ()


@pytest.mark.parametrize("section", ["## Steps Executed", "## Acceptance Criteria"])
@pytest.mark.parametrize("line", [*VERDICT_DESCRIPTION_LINES, *EARLIER_RUN_COUNT_LINES, *RULE_AND_REASON_LINES])
def test_words_and_counts_in_the_notes_give_no_blocker_when_the_boxes_are_ticked(section, line):
    notes = f"{section}\n\n{line}\n\n## Verification\n\n- [x] threshold reached\n- [x] unit tests pass\n"
    result = evaluate_acceptance_notes(CRITERIA, notes, NOTES_REL)

    assert result.passed is True and result.blockers == ()
    assert result.checked_criteria == 2


def test_consensus_blockers_prepends_acceptance_blockers_and_keeps_the_old_signature():
    reviewers = [clean_reviewer(1), clean_reviewer(2), clean_reviewer(3)]

    assert consensus_blockers(reviewers, None, Adjudication(), acceptance_blockers=("x",)) == ["x"]
    assert consensus_blockers(reviewers, None, Adjudication()) == []
    assert consensus_blockers(reviewers, None, Adjudication(), ()) == []
