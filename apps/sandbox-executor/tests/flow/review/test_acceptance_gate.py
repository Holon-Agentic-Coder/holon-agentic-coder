from __future__ import annotations

from pathlib import Path

from sandbox_executor.flow import FlowContext
from sandbox_executor.flow.review.acceptance_gate import (
    AcceptanceGateResult,
    acceptance_gate_blockers,
    evaluate_acceptance_notes,
    resolve_execution_notes_path,
)
from sandbox_executor.flow.review.adjudication import Adjudication
from sandbox_executor.flow.review.approval_gates import (
    DiffGate,
    IterationGates,
    diff_gate_of,
    record_iteration_gates,
)
from sandbox_executor.flow.review.verdict import consensus_blockers, decide_returned_consensus
from sandbox_executor.review_ensemble import ConsensusVerdict

from tests.review_fakes import clean_reviewer

EXECUTION_BRANCH = "I-865-failing-gate/P-1797270445-PIA-Q3AOM/E-1797270689-PIA-Q3AOM/_"
NOTES_REL = "executions/E-1797270689-PIA-Q3AOM.md"
CRITERIA_REQUIRING_TESTS = (
    "The unit selection passes under uv run pytest.",
    "Coverage stays above the required 35 percent threshold.",
)
HASH_865_NOTES = """# Execution Record: E-1797270689-PIA-Q3AOM

## Summary

The gate was exercised but the suite is still short of the bar.

## Tests Run

- `uv run pytest apps/sandbox-executor/tests/flow/review` reported 27.8 percent coverage, not the required 35 percent.
- The unit selection reported 9 failed and 41 passed.

## Steps Executed

- [x] Add the acceptance gate module
- [x] Wire the gates into the review loop
"""
ALL_MET_NOTES = """# Execution Record: E-1797270689-PIA-Q3AOM

## Summary

Everything the intent asked for is satisfied.

## Verification

- [x] The unit selection passes under uv run pytest with 0 failed.
- [x] Coverage of 92 percent exceeds the required 35 percent.
"""
UNCHECKED_NOTES = """# Execution Record: E-1797270689-PIA-Q3AOM

## Acceptance

- [x] The acceptance gate module exists
- [ ] The review loop wiring is verified
- [ ] The regression test for issue 865 passes

## Tests Run

- 0 failed, 223 passed.
"""


def _context(tmp_path: Path, notes_text: str | None, **kwargs) -> FlowContext:
    if notes_text is not None:
        notes = tmp_path / NOTES_REL
        notes.parent.mkdir(parents=True, exist_ok=True)
        notes.write_text(notes_text, encoding="utf-8")
    intent_data = kwargs.pop("intent_data", {"acceptance_criteria": list(CRITERIA_REQUIRING_TESTS)})
    return FlowContext(
        repo_dir=str(tmp_path),
        agent="a",
        model="m",
        token_reduce=False,
        execution_branch=EXECUTION_BRANCH,
        intent_data=intent_data,
        **kwargs,
    )


def _three_clean():
    return [clean_reviewer(1), clean_reviewer(2), clean_reviewer(3)]


def _facts(tmp_path: Path, blockers=()) -> IterationGates:
    reviewers = _three_clean()
    return IterationGates("a" * 40, 1, reviewers, 3, True, list(blockers), True, {}, "main", lambda h: "pf2:f")


def test_the_865_regression_notes_block_the_gate(tmp_path):
    result = evaluate_acceptance_notes(CRITERIA_REQUIRING_TESTS, HASH_865_NOTES, "notes.md")

    assert result.passed is False
    assert any("not the" in blocker and "required 35 percent" in blocker for blocker in result.blockers)
    assert any("9 failed" in blocker for blocker in result.blockers)
    assert result.notes_path == "notes.md"


def test_acceptance_gate_blockers_reproduces_the_865_regression_end_to_end(tmp_path):
    ctx = _context(tmp_path, HASH_865_NOTES)

    blockers = acceptance_gate_blockers(ctx, str(tmp_path))

    assert any("not the required 35 percent" in blocker for blocker in blockers)
    assert any("9 failed" in blocker for blocker in blockers)

    consensus = decide_returned_consensus(_three_clean(), 3, True, True, blockers)
    assert consensus is ConsensusVerdict.CHANGES_REQUESTED

    record_iteration_gates(ctx, _facts(tmp_path), ConsensusVerdict.APPROVED)
    gate = diff_gate_of(ctx)
    assert gate is not None and gate.approved is False
    assert any("Acceptance gate blocker" in line for line in ctx.logs)


def test_unchecked_acceptance_items_block(tmp_path):
    result = evaluate_acceptance_notes(("Any criterion.",), UNCHECKED_NOTES)

    assert result.passed is False
    assert any("review loop wiring is verified" in blocker for blocker in result.blockers)
    assert any("regression test for issue 865 passes" in blocker for blocker in result.blockers)
    assert result.checked_criteria == 1


def test_unchecked_items_outside_an_acceptance_section_never_block():
    notes = "## Tests Run\n\n- [ ] rerun the suite next sprint\n"

    result = evaluate_acceptance_notes(("Any criterion.",), notes)

    assert result.passed is True
    assert result.blockers == ()


def test_all_met_notes_pass_with_checked_criteria_counted():
    result = evaluate_acceptance_notes(CRITERIA_REQUIRING_TESTS, ALL_MET_NOTES, "notes.md")

    assert result == AcceptanceGateResult(passed=True, blockers=(), checked_criteria=2, notes_path="notes.md")


def test_incidental_missed_wording_without_criterion_evidence_never_blocks():
    notes = (
        "## Acceptance\n\n"
        "- [x] The unit selection passes under uv run pytest.\n"
        "\n"
        "## Steps Executed\n\n"
        "- The milestone was missed by a day.\n"
        "- None of the criteria were missed.\n"
    )

    result = evaluate_acceptance_notes(CRITERIA_REQUIRING_TESTS, notes)

    assert result.passed is True
    assert result.blockers == ()


def test_a_missed_claim_with_criterion_evidence_blocks():
    result = evaluate_acceptance_notes(("Any criterion.",), "2 of 3 acceptance criteria missed.\n")

    assert result.passed is False
    assert any("2 of 3" in blocker for blocker in result.blockers)


def test_a_negated_missed_claim_with_evidence_never_blocks():
    result = evaluate_acceptance_notes(("Any criterion.",), "none of the 2 acceptance criteria missed.\n")

    assert result.passed is True


def test_a_zero_failed_count_is_not_failing_test_evidence():
    result = evaluate_acceptance_notes(CRITERIA_REQUIRING_TESTS, "0 failed, 223 passed.")

    assert result.passed is True


def test_widened_failure_phrasings_block():
    for notes in ("The suite ended with 9 tests failed.", "pytest summary: failed: 9"):
        result = evaluate_acceptance_notes(CRITERIA_REQUIRING_TESTS, notes)

        assert result.passed is False
        assert any("execution notes report failing tests" in blocker for blocker in result.blockers)


def test_widened_failure_phrasings_ignore_zero_counts():
    assert evaluate_acceptance_notes(CRITERIA_REQUIRING_TESTS, "0 tests failed, 41 passed.").passed is True
    assert evaluate_acceptance_notes(CRITERIA_REQUIRING_TESTS, "pytest summary: failed: 0").passed is True


def test_failure_counts_are_ignored_when_criteria_do_not_require_tests():
    result = evaluate_acceptance_notes(("The docs mention the gate.",), "The unit selection reported 9 failed.")

    assert result.passed is True


def test_empty_acceptance_criteria_never_block(tmp_path):
    ctx = _context(tmp_path, HASH_865_NOTES, intent_data={"acceptance_criteria": []})

    assert acceptance_gate_blockers(ctx, str(tmp_path)) == ()
    assert evaluate_acceptance_notes((), HASH_865_NOTES).passed is True


def test_missing_execution_notes_never_block(tmp_path):
    ctx = _context(tmp_path, None)

    assert resolve_execution_notes_path(ctx, str(tmp_path)) is None
    assert acceptance_gate_blockers(ctx, str(tmp_path)) == ()


def test_a_branch_without_an_execution_segment_resolves_no_notes(tmp_path):
    ctx = _context(tmp_path, None)
    ctx.execution_branch = "I-865-slug/P-1797270445-PIA-Q3AOM/_"

    assert resolve_execution_notes_path(ctx, str(tmp_path)) is None
    assert acceptance_gate_blockers(ctx, str(tmp_path)) == ()


def test_resolve_execution_notes_path_finds_a_written_notes_file(tmp_path):
    ctx = _context(tmp_path, ALL_MET_NOTES)

    assert resolve_execution_notes_path(ctx, str(tmp_path)) == str(tmp_path / NOTES_REL)


def test_an_unreadable_notes_file_is_treated_as_no_evidence(tmp_path):
    ctx = _context(tmp_path, None)
    notes_dir = tmp_path / NOTES_REL
    notes_dir.parent.mkdir(parents=True, exist_ok=True)
    notes_dir.mkdir()

    assert resolve_execution_notes_path(ctx, str(tmp_path)) is None
    assert acceptance_gate_blockers(ctx, str(tmp_path)) == ()


def test_consensus_blockers_appends_acceptance_blockers_only_when_given():
    reviewers, adjudication = _three_clean(), Adjudication()

    assert consensus_blockers(reviewers, None, adjudication) == []
    blockers = consensus_blockers(
        reviewers, None, adjudication, acceptance_blockers=["unmet acceptance criterion: 9 failed"]
    )
    assert blockers == ["unmet acceptance criterion: 9 failed"]


def test_acceptance_blockers_withhold_consensus_over_approving_reviewers():
    verdict = decide_returned_consensus(_three_clean(), 3, True, True, ["unmet acceptance criterion: 9 failed"])

    assert verdict is ConsensusVerdict.CHANGES_REQUESTED


def test_flow_without_acceptance_evidence_still_approves_the_diff(tmp_path):
    ctx = _context(tmp_path, ALL_MET_NOTES)

    record_iteration_gates(ctx, _facts(tmp_path), ConsensusVerdict.APPROVED)
    gate = diff_gate_of(ctx)
    assert isinstance(gate, DiffGate)
    assert gate.approved is True and gate.fingerprint == "pf2:f"
