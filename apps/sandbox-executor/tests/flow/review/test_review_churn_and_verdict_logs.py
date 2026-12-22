from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.review.adjudication import Adjudication
from sandbox_executor.flow.review.ci_failure_routing import NOISE_TIMING, RERUN, FailedRun, record_routing
from sandbox_executor.flow.review.ensemble import _dispatch_review_ensemble, _ensemble_iteration
from sandbox_executor.flow.review.sync_points import _record_merged_sync
from sandbox_executor.flow.review.verdict import (
    consensus_blockers,
    render_all_reviewer_verdicts,
    review_summary_lines,
)
from sandbox_executor.flow.target_sync_result import SyncResult
from sandbox_executor.review_accounting import (
    accounting_of,
    count_ci_noise_churn,
    count_rejected_rereview_churn,
    count_target_merge_churn,
    render_accounting_lines,
)
from sandbox_executor.review_ensemble import ConsensusVerdict, serialize_review_outcome
from sandbox_executor.review_target import ReviewTarget

from tests.review_fakes import (
    FAKE_HEAD_SHA,
    FakeEnsemble,
    clean_reviewer,
    failed_reviewers,
    fake_review_request,
    objecting_reviewer,
)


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
    reviewers = [clean_reviewer(1), *failed_reviewers(2), clean_reviewer(3)]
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
    blockers = consensus_blockers(reviewers, ConsensusVerdict.CHANGES_REQUESTED, Adjudication(), ("lint job red",))
    assert blockers == ["reviewer container reported ensemble verdict CHANGES_REQUESTED"]


def test_failed_container_verdict_is_unaffected_by_ci_blockers():
    reviewers = [clean_reviewer(1), clean_reviewer(2), clean_reviewer(3)]
    blockers = consensus_blockers(reviewers, ConsensusVerdict.FAILED, Adjudication(), ("lint job red",))
    assert blockers == ["reviewer container reported ensemble verdict FAILED"]


def _review_target() -> ReviewTarget:
    return ReviewTarget(raw="feature", head_branch="feature", head_sha=FAKE_HEAD_SHA)


def _assert_logged_verdicts(logs: list[str], expected_reviewers: list[Any]) -> None:
    for line in render_all_reviewer_verdicts(expected_reviewers):
        suffix = f"[Review Loop] {line}"
        assert any(entry.endswith(suffix) for entry in logs)


def test_ci_noise_churn_increments_and_deduplicates_across_run_id_order():
    context = _ChurnContext()
    count_ci_noise_churn(context, "sha-head", ["12", "11"], 1)
    assert accounting_of(context)["non_defect_churn"]["ci_noise"] == 1
    count_ci_noise_churn(context, "sha-head", ["11", "12"], 1)
    assert accounting_of(context)["non_defect_churn"]["ci_noise"] == 1
    count_ci_noise_churn(context, "sha-head", ["11", "12"], 2)
    assert accounting_of(context)["non_defect_churn"]["ci_noise"] == 2
    count_ci_noise_churn(context, "sha-head-2", ["11", "12"], 2)
    assert accounting_of(context)["non_defect_churn"]["ci_noise"] == 3


def test_ci_noise_churn_renders_in_accounting_and_review_summary_lines():
    context = _ChurnContext()
    count_ci_noise_churn(context, "sha-head", ["12", "11"], 1)
    expected = "Non-defect churn: target merge 0, bookkeeping 0, CI noise 1"
    assert expected in "\n".join(render_accounting_lines(accounting_of(context)))
    summary = "\n".join(
        review_summary_lines(
            {
                "ensemble_verdict": "APPROVED",
                "reviewers": [],
                "review_accounting": accounting_of(context),
            }
        )
    )
    assert expected in summary


def test_record_routing_ci_noise_updates_review_summary_lines(tmp_path: Path):
    (tmp_path / "holon-knowledge" / "ledger").mkdir(parents=True)
    ctx = FlowContext(repo_dir=str(tmp_path), execution_branch="I-1-x/P-1-x/E-1-x/_")
    record_routing(ctx, "a" * 40, NOISE_TIMING, RERUN, [FailedRun("test", "11", "failure")])
    summary = "\n".join(
        review_summary_lines(
            {
                "ensemble_verdict": "APPROVED",
                "reviewers": [],
                "review_accounting": accounting_of(ctx),
            }
        )
    )
    assert "CI noise 1" in summary
    assert "CI noise 0" not in summary


def test_dispatch_review_ensemble_logs_all_reviewer_verdicts_on_changes_requested(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    ctx = FlowContext(repo_dir=str(tmp_path), execution_branch="feature")
    expected_reviewers = [clean_reviewer(1), objecting_reviewer(2), objecting_reviewer(3)]

    def dispatch(_context: Any, _role: str, _args: list[str], result_file: str) -> int:
        payload = serialize_review_outcome(expected_reviewers, ConsensusVerdict.CHANGES_REQUESTED)
        Path(result_file).write_text(json.dumps(payload), encoding="utf-8")
        return 1

    monkeypatch.setattr("sandbox_executor.flow.review.ensemble._dispatch_role", dispatch)
    reviewers, verdict, outcome_err = _dispatch_review_ensemble(ctx, _review_target(), 1, 3)

    assert verdict is ConsensusVerdict.CHANGES_REQUESTED
    assert outcome_err is None
    assert len(reviewers) == 3
    _assert_logged_verdicts(ctx.logs, expected_reviewers)


def test_dispatch_review_ensemble_logs_all_reviewer_verdicts_with_outcome_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    ctx = FlowContext(repo_dir=str(tmp_path), execution_branch="feature")
    expected_reviewers = [clean_reviewer(1), *failed_reviewers(2), clean_reviewer(3)]

    def dispatch(_context: Any, _role: str, _args: list[str], result_file: str) -> int:
        payload = serialize_review_outcome(
            expected_reviewers, ConsensusVerdict.FAILED, error="container verdict failed"
        )
        Path(result_file).write_text(json.dumps(payload), encoding="utf-8")
        return 1

    monkeypatch.setattr("sandbox_executor.flow.review.ensemble._dispatch_role", dispatch)
    reviewers, verdict, outcome_err = _dispatch_review_ensemble(ctx, _review_target(), 1, 3)

    assert verdict is ConsensusVerdict.FAILED
    assert outcome_err == "container verdict failed"
    assert len(reviewers) == 3
    _assert_logged_verdicts(ctx.logs, expected_reviewers)


def test_ensemble_iteration_logs_all_reviewer_verdicts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    ctx = FlowContext(repo_dir=str(tmp_path), execution_branch="feature")
    expected_reviewers = [clean_reviewer(1), objecting_reviewer(2), *failed_reviewers(3)]
    monkeypatch.setattr(
        "sandbox_executor.flow.review.ensemble._review_base_ref",
        lambda _repo_dir, _target, target_branch: f"origin/{target_branch}",
    )
    monkeypatch.setattr("sandbox_executor.flow.review.ensemble.build_review_request", fake_review_request)

    reviewers, error = _ensemble_iteration(
        ctx, _review_target(), "main", 1, ("T", "B"), FakeEnsemble(expected_reviewers), 3
    )

    assert error is None
    assert len(reviewers) == 3
    _assert_logged_verdicts(ctx.logs, expected_reviewers)
