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

    gates = IterationGates(HEAD, 1, reviewers, len(reviewers), True, [], True, {}, "main", None)
    record_iteration_gates(ctx, gates, ConsensusVerdict.APPROVED)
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


NOTES_FIXED_AND_RERUN = """# Execution Record

## Tests Run

- Step 5, after the fixes,
  `uv run pytest apps/sandbox-executor/tests/test_example.py`:
  run 1 `1 failed, 154 passed in 12.30s` (fixed in the test), run 2 `155 passed in 10.00s`.
- Step 5, complete suite (`uv run task test`), run 1:
  `2 failed, 20900 passed, 8 skipped in 395.48s`.
- Step 5, complete suite (`uv run task test`), run 2 on the fixed commit:
  `20902 passed, 8 skipped in 373.64s`.
"""
COMPLETE_PASS = "- complete suite (`uv run task test`):\n  `30 passed in 9.00s`.\n"
COMPLETE_FAIL = "- complete suite (`uv run task test`):\n  `3 failed, 10 passed in 9.00s`.\n"
TARGETED_PASS = "- `uv run pytest apps/sandbox-executor/tests/test_example.py`:\n  `12 passed in 1.00s`.\n"
TARGETED_FAIL = "- `uv run pytest apps/sandbox-executor/tests/test_example.py`:\n  `4 failed, 8 passed in 1.00s`.\n"


def test_fixed_and_rerun_failures_give_no_reported_test_failure_blocker():
    result = evaluate_acceptance_notes(CRITERIA, NOTES_FIXED_AND_RERUN)

    assert not [blocker for blocker in result.blockers if blocker.startswith("reported test failures")]
    assert result.passed is True


def test_fixed_and_rerun_notes_with_clean_reviewers_and_green_ci_approve_the_diff_gate(tmp_path):
    _write_notes(tmp_path, NOTES_FIXED_AND_RERUN)
    ctx = _ctx(tmp_path, execution_branch=BRANCH, criteria=list(CRITERIA))
    reviewers = [clean_reviewer(1), clean_reviewer(2), clean_reviewer(3)]

    assert acceptance_gate_blockers(ctx, str(tmp_path)) == ()

    gates = IterationGates(HEAD, 1, reviewers, len(reviewers), True, [], True, {}, "main", None)
    record_iteration_gates(ctx, gates, ConsensusVerdict.APPROVED)
    assert diff_gate_of(ctx).approved is True
    assert APPROVED_REVIEWERS in ctx.review_state
    assert not any("Acceptance gate blocker" in line for line in ctx.logs)


@pytest.mark.parametrize(
    "notes, expected",
    [
        (COMPLETE_PASS + COMPLETE_FAIL, {"reported test failures: 3 failed"}),
        (COMPLETE_FAIL + TARGETED_PASS, {"reported test failures: 3 failed"}),
        (TARGETED_FAIL + COMPLETE_PASS, set()),
        (TARGETED_PASS + TARGETED_FAIL, {"reported test failures: 4 failed"}),
        ("Example tests: `1 failed, 154 passed in 12.30s`.\n", {"reported test failures: 1 failed"}),
        (TARGETED_FAIL + "\nExample tests: `2 failed, 10 passed`.\n", {"reported test failures: 2 failed"}),
        (TARGETED_FAIL + "\nExample tests: `12 passed, 1 error in 1.00s`.\n", {"reported test failures: 4 failed"}),
        (TARGETED_FAIL + COMPLETE_FAIL, {"reported test failures: 4 failed", "reported test failures: 3 failed"}),
    ],
)
def test_the_latest_run_of_each_scope_decides_the_reported_test_failures(notes, expected):
    blockers = evaluate_acceptance_notes(CRITERIA, notes).blockers

    assert {blocker for blocker in blockers if blocker.startswith("reported test failures")} == expected


@pytest.mark.parametrize(
    "marker",
    ["UV RUN TASK TEST", "`uv run pytest`", "Complete suite", "FULL SUITE", "complete test suite", "Full Test Suite"],
)
def test_each_complete_suite_marker_lets_a_passing_run_clear_a_complete_suite_failure(marker):
    notes = f"- {marker}:\n  `2 failed, 40 passed`.\n\nRe-run of the {marker}: `42 passed in 5.00s`.\n"

    assert evaluate_acceptance_notes(CRITERIA, notes).passed is True


def test_a_table_row_is_its_own_block():
    notes = (
        "| scope | result |\n| --- | --- |\n"
        "| full suite | 2 failed, 48 passed |\n| full suite | 0 failed, 50 passed |\n"
        "| example tests | 7 passed |\n"
    )

    assert evaluate_acceptance_notes(CRITERIA, notes).passed is True


def test_a_heading_reporting_an_uncleared_failure_blocks():
    notes = "# Execution notes\n\n## Tests: 3 failed\n\nWork summary.\n"

    assert evaluate_acceptance_notes(CRITERIA, notes).blockers == ("reported test failures: 3 failed",)


@pytest.mark.parametrize(
    "targeted_marker",
    ["`uv run task test-unit`", "`uv run pytest tests/x.py`"],
)
def test_a_passing_targeted_run_never_clears_a_complete_suite_failure(targeted_marker):
    notes = f"{COMPLETE_FAIL}- {targeted_marker}:\n  `50 passed in 3.00s`.\n"

    assert evaluate_acceptance_notes(CRITERIA, notes).blockers == ("reported test failures: 3 failed",)
