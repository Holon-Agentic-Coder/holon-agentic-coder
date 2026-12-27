from __future__ import annotations

from dataclasses import replace
from functools import partial
from types import SimpleNamespace

import pytest
from sandbox_executor.flow.review.loop_state import _apply_resolver_outcome, _ReviewLoopState
from sandbox_executor.flow.review.resolver import DispositionRecorder
from sandbox_executor.flow.review.verdict import _finding_outcome_blockers
from sandbox_executor.review_finding_outcomes import (
    REQUIRED_VERDICTS,
    is_disposed,
    verdict_count_ok,
)
from sandbox_executor.review_report import FindingDisposition, FindingRow

from tests.review_fakes import clean_reviewer, failed_reviewers

NIT = FindingRow("R1-F1", "nit", "src/app.py", 4, (1,), "trailing whitespace in the handler", "strip it")
MUTANT = FindingRow(
    "R1-F2", "important", "src/budget.py", 31, (2,), "mutant survives: < to <= in budget check", "add a boundary test"
)
LATER = FindingRow("R2-F1", "important", "src/app.py", 40, (3,), "missing timeout on the call", "pass a timeout")
LOOP_FINDINGS = (NIT, MUTANT, LATER)
RETURNED = [clean_reviewer(1), clean_reviewer(2), clean_reviewer(3)]
nit_outcome, mutant_outcome, later_outcome = (
    partial(FindingDisposition, row.id, row.severity, row.path, row.line, row.summary, row.recommendation)
    for row in LOOP_FINDINGS
)


def undisposed_blocker(*ids: str) -> str:
    return (
        f"{len(ids)} finding(s) without a resolver outcome (applied with a commit or rejected with a reason): "
        f"{', '.join(ids)}"
    )


def test_a_loop_that_leaves_a_nit_and_a_surviving_mutant_without_an_outcome_fails() -> None:
    dispositions = [later_outcome("applied", commit_sha="abc123")]

    assert _finding_outcome_blockers(RETURNED, LOOP_FINDINGS, dispositions) == [undisposed_blocker("R1-F1", "R1-F2")]


def test_a_loop_where_every_finding_is_applied_or_rejected_with_a_reason_passes() -> None:
    dispositions = [
        nit_outcome("rejected", rejection_reason="style matches the module convention"),
        mutant_outcome("applied", commit_sha="abc123"),
        later_outcome("applied", commit_sha="def456"),
    ]

    assert _finding_outcome_blockers(RETURNED, LOOP_FINDINGS, dispositions) == []


@pytest.mark.parametrize(
    "disposition",
    [
        nit_outcome("open"),
        nit_outcome("rejected", rejection_reason=""),
        nit_outcome("rejected", rejection_reason="unspecified"),
        nit_outcome("rejected"),
        nit_outcome("applied"),
        nit_outcome("applied", commit_sha="  "),
    ],
)
def test_an_outcome_without_a_commit_or_a_reason_leaves_the_finding_undisposed(disposition: FindingDisposition) -> None:
    assert not is_disposed(disposition)
    assert _finding_outcome_blockers(RETURNED, [NIT], [disposition]) == [undisposed_blocker("R1-F1")]


def test_an_applied_fix_with_a_commit_disposes_the_finding() -> None:
    assert is_disposed(nit_outcome("applied", commit_sha="abc123"))


def test_a_disposition_matches_by_signature_not_by_id() -> None:
    same_id_other_finding = replace(nit_outcome("applied", commit_sha="abc123"), summary="a different finding")

    assert _finding_outcome_blockers(RETURNED, [NIT], [same_id_other_finding]) == [undisposed_blocker("R1-F1")]


def test_a_repeated_finding_id_is_reported_once() -> None:
    assert _finding_outcome_blockers(RETURNED, [NIT, NIT], []) == [undisposed_blocker("R1-F1")]


@pytest.mark.parametrize(("count", "ok"), [(0, False), (2, False), (REQUIRED_VERDICTS, True), (4, False)])
def test_approval_needs_exactly_three_verdicts(count: int, ok: bool) -> None:
    assert verdict_count_ok(count) is ok


def test_a_failed_reviewer_returns_no_verdict() -> None:
    reviewers = [clean_reviewer(1), clean_reviewer(2), *failed_reviewers(3)]

    assert _finding_outcome_blockers(reviewers, (), ()) == [
        f"2 reviewer verdict(s) returned; approval needs exactly {REQUIRED_VERDICTS}"
    ]


def test_a_pushed_resolution_stamps_every_applied_fix_with_the_pushed_head() -> None:
    outcome = SimpleNamespace(
        dispositions=[
            nit_outcome("applied"),
            mutant_outcome("applied", commit_sha="own"),
            later_outcome("rejected", rejection_reason="inaccurate"),
        ],
        pushed=True,
        head_sha="pushed",
    )

    transition = _apply_resolver_outcome(_ReviewLoopState(1, 1, 1, 1), outcome, [], "before")

    assert [d.commit_sha for d in transition.to_record] == ["pushed", "pushed"]
    assert [d.commit_sha for d in transition.rejected_now] == [None]


def test_an_unpushed_resolution_leaves_an_applied_fix_without_a_commit() -> None:
    outcome = SimpleNamespace(dispositions=[nit_outcome("applied")], pushed=False, head_sha="before")

    transition = _apply_resolver_outcome(_ReviewLoopState(1, 1, 1, 1), outcome, [], "before")

    assert not is_disposed(*transition.to_record)


@pytest.mark.parametrize(
    ("later", "kept"),
    [
        (nit_outcome("applied", commit_sha="second"), ("applied", "second")),
        (nit_outcome("rejected", rejection_reason="inaccurate"), ("rejected", None)),
        (nit_outcome("rejected", rejection_reason="no-convergence"), ("applied", "first")),
        (nit_outcome("open"), ("applied", "first")),
    ],
)
def test_a_later_answer_replaces_the_commit_of_an_applied_fix(
    later: FindingDisposition, kept: tuple[str, str | None]
) -> None:
    recorder = DispositionRecorder(SimpleNamespace(), "", "target", {}, set(), [], effective_dry_run=True)
    recorder.record(1, [nit_outcome("applied", commit_sha="first")])

    recorder.record(2, [later])

    assert [(d.disposition, d.commit_sha) for d in recorder.all_dispositions] == [kept]
