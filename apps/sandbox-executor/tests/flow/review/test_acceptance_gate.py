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


REPO_ROOT = Path(__file__).resolve().parents[5]
COMMITTED_FIXED_RECORD = REPO_ROOT / "executions" / "E-1798065982-CLA-CF5.2.md"
FAILED_3 = {"reported test failures: 3 failed"}
FAILED_2 = {"reported test failures: 2 failed"}
FAILED_4 = {"reported test failures: 4 failed"}


def _reported_failures(notes: str) -> set[str]:
    blockers = evaluate_acceptance_notes(CRITERIA, notes).blockers
    return {blocker for blocker in blockers if blocker.startswith("reported test failures")}


@pytest.mark.parametrize(
    "notes, expected",
    [
        (COMPLETE_PASS + COMPLETE_FAIL, FAILED_3),
        (COMPLETE_FAIL + TARGETED_PASS, FAILED_3),
        (TARGETED_FAIL + COMPLETE_PASS, set()),
        (TARGETED_PASS + TARGETED_FAIL, FAILED_4),
        ("Example tests: `1 failed, 154 passed in 12.30s`.\n", {"reported test failures: 1 failed"}),
        (TARGETED_FAIL + "\nExample tests: `2 failed, 10 passed`.\n", FAILED_4 | FAILED_2),
        (TARGETED_FAIL + "\nExample tests: `12 passed, 1 error in 1.00s`.\n", FAILED_4),
        (TARGETED_FAIL + COMPLETE_FAIL, FAILED_4 | FAILED_3),
    ],
)
def test_every_failure_without_a_later_covering_pass_is_reported(notes, expected):
    assert _reported_failures(notes) == expected


@pytest.mark.parametrize(
    "heading", ["## Complete suite", "## FULL SUITE", "## complete test suite", "## Full Test Suite"]
)
def test_a_complete_suite_heading_records_a_failure_but_never_clears_one(heading):
    failing_under_heading = f"{heading}\n\nResult: `2 failed, 40 passed`.\n\n"
    passing_under_heading = f"{heading}\n\nResult: `42 passed in 5.00s`.\n"

    assert _reported_failures(failing_under_heading + TARGETED_PASS) == FAILED_2
    assert _reported_failures(COMPLETE_FAIL + passing_under_heading) == FAILED_3


@pytest.mark.parametrize("words", ["complete suite", "full suite", "`uv run pytest`", "UV RUN TASK TEST"])
def test_in_block_words_never_make_a_pass_clear_a_complete_suite_failure(words):
    assert _reported_failures(f"{COMPLETE_FAIL}- {words}:\n  `42 passed in 5.00s`.\n") == FAILED_3


def test_a_table_row_is_its_own_block():
    passing_row = "| `uv run task test` | `50 passed, 8 skipped` |\n"
    complete_rows = "| scope | result |\n| --- | --- |\n| `uv run task test` | `2 failed, 48 passed` |\n"
    unnamed_rows = "| full suite | 2 failed, 48 passed |\n| full suite | 0 failed, 50 passed |\n"

    assert _reported_failures(complete_rows + passing_row) == set()
    assert _reported_failures(unnamed_rows + "| example tests | 7 passed |\n") == FAILED_2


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


TARGETED_ONE_FAIL = "- `uv run pytest tests/a/test_one.py`: `4 failed, 8 passed`.\n"


@pytest.mark.parametrize(
    "notes",
    [
        pytest.param("- `uv run task test`: `2 failed / 15556 passed, 8 skipped`\n", id="slash"),
        pytest.param("- `uv run task test`:\n  `2 failed; 15556 passed`.\n", id="semicolon"),
        pytest.param("| `uv run task test` | 2 failed | 15556 passed |\n", id="table-cells"),
        pytest.param("- `uv run task test`: `2 failed` and later `15556 passed`.\n", id="separate-spans"),
        pytest.param("- `uv run task test`: `2 failed, 20,900 passed`.\n", id="thousands-separator"),
        pytest.param("- `uv run task test`: 2 failed. The rerun gave 15556 passed.\n", id="several-sentences"),
        pytest.param("## Complete suite\n\n`2 failed, 40 passed`.\n\n" + TARGETED_PASS, id="heading-then-targeted"),
        pytest.param(
            "- `uv run pytest tests/a/test_one.py`: `2 failed, 8 passed`.\n"
            "- `uv run pytest tests/a/test_two.py`: `10 passed`.\n",
            id="targeted-pass-of-another-module",
        ),
        pytest.param("- `uv run task test`, run 2: `2 failed, 15556 passed`.\n", id="single-run-label"),
    ],
)
def test_a_failing_block_is_one_run_whatever_separates_its_counts(notes):
    assert _reported_failures(notes) == FAILED_2


@pytest.mark.parametrize(
    "later",
    [
        pytest.param("- `uv run pytest --lf`, the complete suite failed-only rerun: `3 passed`.\n", id="failed-only"),
        pytest.param("- `uv run task test`: 19 checks passed.\n", id="checks-passed"),
        pytest.param("- `uv run pytest tests/test_x.py`, full suite not rerun: `5 passed`.\n", id="suite-not-rerun"),
        pytest.param("`uv run pytest` on the files listed below, after the fix: 458 passed.\n", id="files-below"),
        pytest.param(
            "`uv run task test` was not run again; `uv run pytest tests/test_x.py` gave 5 passed.\n",
            id="one-module-not-run-again",
        ),
        pytest.param("- `uv run task test`: full suite not rerun; 5 passed.\n", id="bullet-not-rerun"),
        pytest.param("| `uv run task test` | skipped | 50 passed |\n", id="row-skipped"),
        pytest.param("- `uv run task test` run without xdist: 50 passed.\n", id="run-without"),
        pytest.param("`uv run task test` did not run; 50 passed.\n", id="did-not-run"),
        pytest.param("- `uv run task test` on the branch after rebasing: 50 passed.\n", id="other-gap-words"),
        pytest.param("- `uv run task test` (`test_example.py` rerun): 50 passed.\n", id="names-a-test-module"),
        pytest.param("- `uv run task test` and `uv run pytest tests/x/`: 50 passed.\n", id="with-a-pytest-command"),
    ],
)
def test_a_pass_that_is_not_a_strict_complete_suite_pass_keeps_the_complete_suite_failure(later):
    assert _reported_failures(f"{COMPLETE_FAIL}\n{later}") == FAILED_3


@pytest.mark.parametrize(
    "later",
    [
        pytest.param("- `uv run pytest tests/a/test_one.py -k name`: `12 passed`.\n", id="keyword-filter"),
        pytest.param("- `uv run pytest tests/a/test_one.py -m slow`: `12 passed`.\n", id="marker-filter"),
        pytest.param("- `uv run pytest tests/a/test_one.py --deselect x`: `12 passed`.\n", id="deselect-option"),
        pytest.param("- `uv run pytest tests/a/test_one.py`: `1 passed, 64 deselected`.\n", id="deselected-count"),
        pytest.param(
            "- `uv run pytest tests/a/test_one.py` and `uv run pytest tests/b/test_two.py`: `20 passed`.\n",
            id="two-pytest-commands",
        ),
        pytest.param(
            "- uv run pytest tests/b/test_two.py after fixing tests/a/test_one.py again: 12 passed.\n",
            id="unquoted-command-then-prose-path",
        ),
        pytest.param(
            "- uv run pytest tests/b/test_two.py: 12 passed, tests/a/test_one.py untouched.\n",
            id="unquoted-command-colon-then-prose-path",
        ),
        pytest.param(
            "- `uv run pytest tests/b/test_two.py --ignore tests/a/test_one.py`: `12 passed`.\n",
            id="ignored-failing-module",
        ),
        pytest.param("- `uv run pytest tests/a/ --ignore-glob=*one.py`: `12 passed`.\n", id="ignore-glob-option"),
        pytest.param("- `uv run pytest tests/a/test_one.py --lf`: `4 passed`.\n", id="last-failed-short"),
        pytest.param("- `uv run pytest tests/a/test_one.py --last-failed`: `4 passed`.\n", id="last-failed"),
        pytest.param("- `uv run pytest tests/a/test_one.py --sw`: `4 passed`.\n", id="stepwise-short"),
        pytest.param("- `uv run pytest tests/a/test_one.py --stepwise`: `4 passed`.\n", id="stepwise"),
    ],
)
def test_a_filtered_or_mixed_targeted_pass_clears_nothing(later):
    assert _reported_failures(TARGETED_ONE_FAIL + later) == FAILED_4


@pytest.mark.parametrize(
    "failure",
    [
        pytest.param(
            "```\nuv run pytest tests/a/test_one.py \\\n  tests/b/test_two.py\n4 failed, 8 passed\n```\n",
            id="backslash-continuation",
        ),
        pytest.param(
            "- `uv run pytest tests/a/test_one.py` and `tests/b/test_two.py`: `4 failed, 8 passed`.\n",
            id="second-backticked-path",
        ),
        pytest.param(
            "- uv run pytest tests/a/test_one.py, tests/b/test_two.py: 4 failed, 8 passed.\n", id="comma-separated"
        ),
        pytest.param(
            "- uv run pytest tests/a/test_one.py and tests/b/test_two.py: 4 failed, 8 passed.\n", id="and-separated"
        ),
    ],
)
def test_a_failure_naming_an_unparsed_path_is_not_cleared_by_a_pass_of_one_file(failure):
    later = "- `uv run pytest tests/a/test_one.py`: `12 passed`.\n"
    assert _reported_failures(failure + later) == FAILED_4


def test_a_pass_ignoring_part_of_a_failing_directory_clears_nothing():
    notes = (
        "- `uv run pytest tests/a/`: `4 failed, 8 passed`.\n"
        "- `uv run pytest tests/a/ --ignore tests/a/test_one.py`: `8 passed`.\n"
    )
    assert _reported_failures(notes) == FAILED_4


def test_an_unquoted_flag_before_a_path_keeps_every_path_a_failure_target():
    notes = (
        "- uv run pytest tests/a/test_one.py -x tests/b/test_two.py: 4 failed, 8 passed.\n"
        "- `uv run pytest tests/a/test_one.py`: `12 passed`.\n"
    )
    assert _reported_failures(notes) == FAILED_4


@pytest.mark.parametrize(
    "notes",
    [
        pytest.param(COMPLETE_FAIL + "- `uv run task test`: `50 passed, 8 skipped`\n", id="bullet"),
        pytest.param(COMPLETE_FAIL + "\n| `uv run task test` | `50 passed, 8 skipped` |\n", id="table-row"),
        pytest.param(
            COMPLETE_FAIL + "\n```\nuv run task test -n auto --dist worksteal\n50 passed, 8 skipped\n```\n",
            id="fenced-block",
        ),
        pytest.param(TARGETED_ONE_FAIL + "- `uv run pytest tests/a/test_one.py`: `12 passed`.\n", id="same-module"),
        pytest.param(
            "- `uv run pytest tests/a/test_one.py::test_x`: `1 failed`.\n"
            "- `uv run pytest tests/a/test_one.py`: `12 passed`.\n",
            id="file-covers-its-ids",
        ),
        pytest.param("- `uv run pytest tests/a/test_one.py`: run 1 `1 failed`, run 2 `1 passed`.\n", id="run-labels"),
    ],
)
def test_a_covering_later_pass_clears_the_failure(notes):
    assert _reported_failures(notes) == set()


def test_the_committed_fixed_record_gives_no_reported_test_failure_blocker():
    record = COMMITTED_FIXED_RECORD.read_text(encoding="utf-8")
    before_final_complete_pass = record[: record.index("- Step 5, complete suite (`uv run task test`), run 2")]

    assert _reported_failures(record) == set()
    assert _reported_failures(before_final_complete_pass) == FAILED_2
