from __future__ import annotations

from typing import Any

from sandbox_executor.flow.review.sync_points import _record_merged_sync
from sandbox_executor.flow.review.verdict import (
    consensus_blockers,
    render_all_reviewer_verdicts,
)
from sandbox_executor.flow.review.adjudication import Adjudication
from sandbox_executor.flow.target_sync_result import SyncResult
from sandbox_executor.review_accounting import (
    accounting_of,
    count_rejected_rereview_churn,
    count_target_merge_churn,
    render_accounting_lines,
)
from sandbox_executor.review_ensemble import ConsensusVerdict

from tests.review_fakes import clean_reviewer, failed_reviewer, objecting_reviewer


class _ChurnContext:
    def __init__(self) -> None:
        self.review_state: dict[str, Any] = {}
        self.review_iterations_done = 0


def _merged_sync_result(head_after: str, target_sha: str) -> SyncResult:
    return SyncResult("merged", "aaa111", head_after, target_sha, changed_paths=("src/app.py",))


def test_target_merge_churn_increments_the_counter():
    context = _ChurnContext()
    count_target_merge_churn(context, "sha-target", "sha-head")
    assert accounting_of(context)["non_defect_churn"]["target_merge"] == 1


def test_repeated_target_merge_for_the_same_head_never_double_counts():
    context = _ChurnContext()
    count_target_merge_churn(context, "sha-target", "sha-head")
    count_target_merge_churn(context, "sha-target", "sha-head")
    assert accounting_of(context)["non_defect_churn"]["target_merge"] == 1


def test_target_merge_deduplicates_on_target_sha_when_head_after_is_empty():
    context = _ChurnContext()
    count_target_merge_churn(context, "sha-target")
    count_target_merge_churn(context, "sha-target")
    assert accounting_of(context)["non_defect_churn"]["target_merge"] == 1


def test_distinct_target_merge_heads_each_count_once():
    context = _ChurnContext()
    count_target_merge_churn(context, "sha-target", "sha-head-1")
    count_target_merge_churn(context, "sha-target", "sha-head-2")
    assert accounting_of(context)["non_defect_churn"]["target_merge"] == 2


def test_target_merge_churn_appears_in_rendered_accounting_lines():
    context = _ChurnContext()
    count_target_merge_churn(context, "sha-target", "sha-head")
    rendered = "\n".join(render_accounting_lines(accounting_of(context)))
    assert "Non-defect churn: target merge 1, bookkeeping 0, CI noise 0" in rendered


def test_rejected_rereview_churn_increments_bookkeeping_once_per_head_and_iteration():
    context = _ChurnContext()
    count_rejected_rereview_churn(context, "sha-head", 2)
    count_rejected_rereview_churn(context, "sha-head", 2)
    count_rejected_rereview_churn(context, "sha-head", 3)
    churn = accounting_of(context)["non_defect_churn"]
    assert churn["bookkeeping"] == 2
    assert churn["target_merge"] == 0


def test_record_merged_sync_counts_target_merge_churn():
    context = _ChurnContext()
    _record_merged_sync(context, "feature", _merged_sync_result("sha-head", "sha-target"), push=False)
    assert accounting_of(context)["non_defect_churn"]["target_merge"] == 1


def test_record_merged_sync_counts_each_stage4_target_sync_merge():
    context = _ChurnContext()
    _record_merged_sync(context, "feature", _merged_sync_result("sha-head-1", "sha-target"), push=False)
    _record_merged_sync(context, "feature", _merged_sync_result("sha-head-2", "sha-target"), push=False)
    assert accounting_of(context)["non_defect_churn"]["target_merge"] == 2


def test_render_all_reviewer_verdicts_lists_every_reviewer_on_changes_requested():
    reviewers = [clean_reviewer(1), objecting_reviewer(2), objecting_reviewer(3)]
    lines = render_all_reviewer_verdicts(reviewers)
    assert len(lines) == 3
    assert lines[0] == "Reviewer 1: APPROVED (critical 0, important 0, nit 0)"
    assert lines[1] == "Reviewer 2: CHANGES_REQUESTED (critical 0, important 1, nit 0)"
    assert lines[2] == "Reviewer 3: CHANGES_REQUESTED (critical 0, important 1, nit 0)"


def test_render_all_reviewer_verdicts_survives_a_container_verdict_failure():
    reviewers = [clean_reviewer(1), failed_reviewer(2), clean_reviewer(3)]
    lines = render_all_reviewer_verdicts(reviewers)
    assert lines[0] == "Reviewer 1: APPROVED (critical 0, important 0, nit 0)"
    assert lines[1] == "Reviewer 2: FAILED (critical 0, important 0, nit 0)"
    assert lines[2] == "Reviewer 3: APPROVED (critical 0, important 0, nit 0)"


def test_render_all_reviewer_verdicts_accepts_mapping_summaries():
    reviewers = [
        {"index": 1, "status": "COMPLETED", "verdict": "CHANGES_REQUESTED", "counts": {"nit": 2}},
        {"index": 2, "status": "FAILED", "verdict": None, "counts": {}},
    ]
    assert render_all_reviewer_verdicts(reviewers) == [
        "Reviewer 1: CHANGES_REQUESTED (critical 0, important 0, nit 2)",
        "Reviewer 2: FAILED (critical 0, important 0, nit 0)",
    ]


def test_clean_ensemble_with_no_ci_blockers_still_has_no_container_blocker():
    reviewers = [clean_reviewer(1), clean_reviewer(2), clean_reviewer(3)]
    assert consensus_blockers(reviewers, ConsensusVerdict.CHANGES_REQUESTED, Adjudication()) == []


def test_ci_blockers_are_named_explicitly_when_reviewers_approved_cleanly():
    reviewers = [clean_reviewer(1), clean_reviewer(2), clean_reviewer(3)]
    blockers = consensus_blockers(
        reviewers,
        ConsensusVerdict.CHANGES_REQUESTED,
        Adjudication(),
        ("lint job red", "build job red"),
    )
    assert blockers == ["external CI blocker: lint job red", "external CI blocker: build job red"]


def test_pending_ci_container_verdict_also_surfaces_named_ci_blockers():
    reviewers = [clean_reviewer(1), clean_reviewer(2), clean_reviewer(3)]
    blockers = consensus_blockers(reviewers, ConsensusVerdict.PENDING_CI, Adjudication(), ("pipeline queued",))
    assert blockers == ["external CI blocker: pipeline queued"]


def test_ci_blockers_never_replace_an_ensemble_objection_blocker():
    reviewers = [objecting_reviewer(1), clean_reviewer(2), clean_reviewer(3)]
    blockers = consensus_blockers(
        reviewers, ConsensusVerdict.CHANGES_REQUESTED, Adjudication(), ("lint job red",)
    )
    assert blockers == ["reviewer container reported ensemble verdict CHANGES_REQUESTED"]


def test_failed_container_verdict_is_unaffected_by_ci_blockers():
    reviewers = [clean_reviewer(1), clean_reviewer(2), clean_reviewer(3)]
    blockers = consensus_blockers(reviewers, ConsensusVerdict.FAILED, Adjudication(), ("lint job red",))
    assert blockers == ["reviewer container reported ensemble verdict FAILED"]