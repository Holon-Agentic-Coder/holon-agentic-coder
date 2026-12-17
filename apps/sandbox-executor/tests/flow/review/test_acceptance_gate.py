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
NOTES_865 = """# Execution Record: E-1797341935

## Summary

The measured selection coverage is 27.8 percent, not the required 35 percent threshold.

## Tests Run

Unit selection tests: 9 failed, 12 passed.
"""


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
    notes_dir = tmp_path / "executions"
    notes_dir.mkdir(parents=True, exist_ok=True)
    (notes_dir / "E-1797341935-PIA-Q3AOM.md").write_text(text, encoding="utf-8")


def _facts(reviewers):
    return IterationGates(HEAD, 1, reviewers, len(reviewers), True, [], True, {}, "main", None)


def test_issue_865_regression_unmet_acceptance_withholds_consensus_despite_clean_reviewers(tmp_path):
    _write_notes(tmp_path, NOTES_865)
    ctx = _ctx(tmp_path, execution_branch=BRANCH, criteria=list(CRITERIA))
    reviewers = [clean_reviewer(1), clean_reviewer(2), clean_reviewer(3)]

    blockers = acceptance_gate_blockers(ctx, str(tmp_path))
    assert any("not the required 35 percent" in blocker for blocker in blockers)
    assert any(blocker == "reported test failures: 9 failed" for blocker in blockers)

    withheld = consensus_blockers(reviewers, None, Adjudication(), acceptance_blockers=blockers)
    assert withheld
    assert decide_returned_consensus(reviewers, 3, True, True, withheld) is ConsensusVerdict.CHANGES_REQUESTED

    record_iteration_gates(ctx, _facts(reviewers), ConsensusVerdict.APPROVED)
    assert diff_gate_of(ctx).approved is False
    assert APPROVED_REVIEWERS not in ctx.review_state
    assert any("[Review Loop] Acceptance gate blocker:" in line for line in ctx.logs)


def test_unchecked_acceptance_checklist_items_become_blockers(tmp_path):
    notes = "## Acceptance Criteria\n\n- [x] tests pass\n- [ ] lint clean\n- [ ] docs updated\n"
    result = evaluate_acceptance_notes(CRITERIA, notes)

    assert result.passed is False
    assert result.blockers == (
        "unchecked acceptance checklist item: lint clean",
        "unchecked acceptance checklist item: docs updated",
    )
    assert result.checked_criteria == 1


def test_all_met_notes_pass_and_count_checked_boxes(tmp_path):
    notes = "## Verification\n\n- [x] threshold reached\n- [x] unit tests pass\n\nAll acceptance criteria are met.\n"
    result = evaluate_acceptance_notes(CRITERIA, notes)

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
    assert evaluate_acceptance_notes([], NOTES_865) == AcceptanceGateResult(True, (), 0, None)
    assert evaluate_acceptance_notes(["  ", ""], NOTES_865).passed is True
    assert acceptance_gate_blockers(_ctx(tmp_path, execution_branch=BRANCH), str(tmp_path)) == ()


@pytest.mark.parametrize(
    "line",
    [
        "The coverage threshold is unmet.",
        "The selection requirement was missed.",
        "The acceptance coverage did not meet the threshold.",
        "Verification coverage fell short of the threshold.",
    ],
)
def test_explicit_not_met_phrasing_each_produces_a_blocker(line):
    result = evaluate_acceptance_notes(CRITERIA, f"## Tests Run\n\n{line}\n")

    assert result.passed is False
    assert len(result.blockers) == 1 and line in result.blockers[0]


def test_unrelated_failed_prose_and_zero_failures_produce_no_blockers():
    notes = "## Notes\n\nThe build machine failed overnight.\n\ncoverage checks: 0 failed\n"
    result = evaluate_acceptance_notes(["Documentation is complete"], notes)

    assert result.passed is True and result.blockers == ()


def test_failure_counts_only_fire_when_criteria_ask_for_tests():
    notes = "Selection tests: 9 failed\n"

    fired = evaluate_acceptance_notes(CRITERIA, notes).blockers
    assert any("reported test failures: 9 failed" in blocker for blocker in fired)
    assert evaluate_acceptance_notes(["Documentation is complete"], notes).passed is True


@pytest.mark.parametrize(
    "notes, expected",
    [
        ("Selection tests: 9 failed\n", "reported test failures: 9 failed"),
        ("# Tests Run\n\n12 tests failed on the flow branch.\n", "reported test failures: 12 failed"),
        ("# Verification\n\nVerification run: Tests failed: 5\n", "reported test failures: 5 failed"),
        ("# Verification\n\ntests failed: 3 and the run stopped.\n", "reported test failures: 3 failed"),
    ],
)
def test_failure_count_phrasings_each_report_a_blocker(notes, expected):
    result = evaluate_acceptance_notes(CRITERIA, notes)

    assert result.passed is False
    assert expected in result.blockers


def test_zero_failure_counts_still_never_block():
    result = evaluate_acceptance_notes(CRITERIA, "# Tests Run\n\n0 tests failed.\n\nTests failed: 0\n")

    assert result.passed is True and result.blockers == ()


def test_consensus_blockers_prepends_acceptance_blockers_and_keeps_the_old_signature():
    reviewers = [clean_reviewer(1), clean_reviewer(2), clean_reviewer(3)]

    assert consensus_blockers(reviewers, None, Adjudication(), acceptance_blockers=("x",)) == ["x"]
    assert consensus_blockers(reviewers, None, Adjudication()) == []
    assert consensus_blockers(reviewers, None, Adjudication(), ()) == []
