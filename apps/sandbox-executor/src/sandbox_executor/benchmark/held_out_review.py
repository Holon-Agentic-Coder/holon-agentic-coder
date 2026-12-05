from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType

from sandbox_executor.approval_stamp import approval_stamp, ci_result_at_commit
from sandbox_executor.benchmark.pass_at_1 import BenchmarkTask, TaskHandler
from sandbox_executor.flow.conflict_classes import ConflictSides, classify_sides
from sandbox_executor.resolver_evidence import settle_rejection
from sandbox_executor.review_accounting import accounting_of, render_accounting_lines
from sandbox_executor.review_ensemble import (
    ConsensusVerdict,
    ReviewCounts,
    ReviewerResult,
    ReviewerStatus,
    ReviewerVerdict,
    decide_consensus,
)
from sandbox_executor.review_report_dispositions import FindingRow, deserialize_finding_dispositions

PYTHON_LIST_BASE = "X = [\n    'a',\n]\n"


def _approved_reviewer(index: int) -> ReviewerResult:
    return ReviewerResult(
        index=index,
        agent="stub-agent",
        model="stub-model",
        status=ReviewerStatus.COMPLETED,
        verdict=ReviewerVerdict.APPROVED,
        counts=ReviewCounts(),
        findings=(),
        report_path=f"tmp/review/iter-1/reviewer-{index}/report.md",
    )


def _eval_review_consensus_approved(_task: BenchmarkTask) -> str:
    results = (_approved_reviewer(1), _approved_reviewer(2))
    verdict = decide_consensus(results, configured_size=2, mergeable=True, ci_green=True)
    return verdict.value


def _eval_review_consensus_blocked(_task: BenchmarkTask) -> str:
    objecting = ReviewerResult(
        index=2,
        agent="stub-agent",
        model="stub-model",
        status=ReviewerStatus.COMPLETED,
        verdict=ReviewerVerdict.CHANGES_REQUESTED,
        counts=ReviewCounts(nit=1),
        findings=(),
        report_path="tmp/review/iter-1/reviewer-2/report.md",
    )
    failed = ReviewerResult.failed(
        index=2,
        agent="stub-agent",
        model="stub-model",
        report_path="tmp/review/iter-1/reviewer-2/report.md",
        reason="timeout",
    )
    verdict_with_finding = decide_consensus(
        (_approved_reviewer(1), objecting),
        configured_size=2,
        mergeable=True,
        ci_green=True,
    )
    verdict_unknown_ci = decide_consensus(
        (_approved_reviewer(1), _approved_reviewer(2)),
        configured_size=2,
        mergeable=True,
        ci_green=None,
    )
    verdict_failed = decide_consensus(
        (_approved_reviewer(1), failed),
        configured_size=2,
        mergeable=True,
        ci_green=True,
    )
    return f"{verdict_with_finding.value},{verdict_unknown_ci.value},{verdict_failed.value}"


def _eval_review_consensus_pending_ci_not_settled(_task: BenchmarkTask) -> str:
    results = (_approved_reviewer(1), _approved_reviewer(2), _approved_reviewer(3))
    verdict = decide_consensus(results, configured_size=3, mergeable=True, ci_green=None)
    # why: the correct pending verdict has no enum member yet, so the check is only that neither settled verdict is given
    return str(verdict in (ConsensusVerdict.CHANGES_REQUESTED, ConsensusVerdict.APPROVED))


def _eval_review_settle_rejection_evidence(_task: BenchmarkTask) -> str:
    outcomes = (
        settle_rejection("important", "inaccurate", "looked fine"),
        settle_rejection("important", "inaccurate", "see src/a.py:12"),
        settle_rejection("critical", "out of scope", "tests/test_a.py::test_x"),
        settle_rejection("nit", "", "x"),
    )
    return "|".join(",".join(str(part) for part in outcome) for outcome in outcomes)


def _eval_review_approval_stamp_carried(_task: BenchmarkTask) -> str:
    return approval_stamp(
        "abcdef1234567",
        {"total": 5, "passed": 5},
        "v2:0123456789abcdefXYZ",
        carried_from="1234567890ab",
    )


def _eval_review_ci_result_at_commit(_task: BenchmarkTask) -> str:
    statuses = (
        {"measured": False, "total": 4, "passed": 4},
        {"total": 4, "failed": 1, "pending": 1, "passed": 2},
        {"total": 4, "pending": 2, "passed": 2},
        {"total": 4, "passed": 0},
    )
    return " | ".join(ci_result_at_commit(status) for status in statuses)


def _finding_row(ident: str, severity: str) -> FindingRow:
    return FindingRow(
        id=ident,
        severity=severity,
        path="src/a.py",
        line=12,
        reviewers=(1,),
        summary=f"finding {ident}",
        recommendation="fix it",
    )


def _eval_review_deserialize_dispositions(_task: BenchmarkTask) -> str:
    raw = [
        {
            "id": "F1",
            "disposition": "rejected",
            "rejection_reason": "Inaccurate: the guard exists",
            "evidence": "see src/a.py:12",
        },
        {"id": "F2", "disposition": "rejected", "rejection_reason": "I simply disagree"},
        {"id": "F3", "severity": "nit", "disposition": "rejected", "rejection_reason": "inaccurate"},
    ]
    expected = (_finding_row("F1", "important"), _finding_row("F2", "nit"), _finding_row("F3", "critical"))
    dispositions = deserialize_finding_dispositions(raw, expected)
    return ";".join(f"{item.id}:{item.severity}:{item.disposition}:{item.rejection_reason}" for item in dispositions)


def _eval_review_accounting_malformed_not_zero(_task: BenchmarkTask) -> str:
    malformed = {"review_accounting": {"full_reviews": "three", "non_defect_churn": {}}}
    partial = {
        "review_accounting": {
            "full_reviews": 1,
            "scoped_reviews": 0,
            "pipeline_runs": 1,
            "pipeline_reruns": 0,
            "approval_carry_overs": 0,
            "non_defect_churn": {"target_merge": 0, "bookkeeping": 0, "ci_noise": 0},
            "partial": True,
        }
    }
    return "#".join(render_accounting_lines(accounting_of(source))[0] for source in (malformed, partial))


def _eval_review_conflict_classify(_task: BenchmarkTask) -> str:
    sides = (
        ConflictSides("holon-knowledge/ledger/plans.jsonl", "{}\n", '{"a": 1}\n', '{"b": 2}\n'),
        ConflictSides(
            "holon-knowledge/kb/failure_modes/f.json",
            '{"id": "f"}',
            '{"id": "f", "updated_at": "2026-01-01"}',
            '{"id": "f", "updated_at": "2026-02-02"}',
        ),
        ConflictSides("src/a.py", "x = 1\n", "x = 1\n", None),
        ConflictSides("src/b.py", PYTHON_LIST_BASE, "X = [\n    'a',\n    'b',\n]\n", "X = [\n    'a',\n    'c',\n]\n"),
        ConflictSides("src/c.py", "X = 1\n", "X = 2\n", "X = 3\n"),
    )
    return ",".join(classify_sides(side).value for side in sides)


REVIEW_HANDLERS: Mapping[str, TaskHandler] = MappingProxyType(
    {
        "review-accounting-malformed-not-zero": _eval_review_accounting_malformed_not_zero,
        "review-approval-stamp-carried": _eval_review_approval_stamp_carried,
        "review-ci-result-at-commit": _eval_review_ci_result_at_commit,
        "review-conflict-classify": _eval_review_conflict_classify,
        "review-consensus-approved": _eval_review_consensus_approved,
        "review-consensus-blocked": _eval_review_consensus_blocked,
        "review-consensus-pending-ci-not-settled": _eval_review_consensus_pending_ci_not_settled,
        "review-deserialize-dispositions": _eval_review_deserialize_dispositions,
        "review-settle-rejection-evidence": _eval_review_settle_rejection_evidence,
    }
)
