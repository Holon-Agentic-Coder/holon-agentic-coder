from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.review.adjudication import Adjudication
from sandbox_executor.flow.review.ci_failure_routing import NOISE_TIMING, RERUN, FailedRun, note_rerun, record_routing
from sandbox_executor.flow.review.ensemble import _dispatch_review_ensemble, _ensemble_iteration
from sandbox_executor.flow.review.sync_points import _record_merged_sync
from sandbox_executor.flow.review.verdict import (
    _ci_at_verdict_line,
    consensus_blockers,
    render_all_reviewer_verdicts,
    review_summary_lines,
)
from sandbox_executor.flow.stages.review import _review_loop_with_step_down
from sandbox_executor.flow.stages.review_verdict_log import _format_review_loop_log_lines
from sandbox_executor.flow.target_sync_result import SyncResult
from sandbox_executor.review_accounting import (
    accounting_of,
    count_accounting,
    count_ci_noise_churn,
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

REVIEW_TARGET = ReviewTarget(raw="feature", head_branch="feature", head_sha=FAKE_HEAD_SHA)


class _ChurnContext:
    def __init__(self) -> None:
        self.review_state: dict[str, Any] = {}
        self.review_iterations_done = 0


def _record_target_merge(context: _ChurnContext, head_after: str) -> None:
    merged = SyncResult("merged", "aaa111", head_after, "sha-target", changed_paths=("src/app.py",))
    _record_merged_sync(context, "feature", merged, push=False)


def _noise_runs(*run_ids: str) -> list[FailedRun]:
    return [FailedRun("test", run_id, "failure") for run_id in run_ids]


@pytest.fixture
def routed_context(tmp_path: Path) -> FlowContext:
    (tmp_path / "holon-knowledge" / "ledger").mkdir(parents=True)
    return FlowContext(repo_dir=str(tmp_path), execution_branch="I-1-x/P-1-x/E-1-x/_")


def test_target_merge_churn_increments_the_counter():
    context = _ChurnContext()
    _record_target_merge(context, "sha-head")
    assert accounting_of(context)["non_defect_churn"]["target_merge"] == 1


def test_repeated_target_merge_for_the_same_head_never_double_counts():
    context = _ChurnContext()
    _record_target_merge(context, "sha-head")
    _record_target_merge(context, "sha-head")
    assert accounting_of(context)["non_defect_churn"]["target_merge"] == 1


def test_target_merge_deduplicates_on_target_sha_when_head_after_is_empty():
    context = _ChurnContext()
    _record_target_merge(context, "")
    _record_target_merge(context, "")
    assert accounting_of(context)["non_defect_churn"]["target_merge"] == 1


def test_distinct_target_merge_heads_each_count_once():
    context = _ChurnContext()
    _record_target_merge(context, "sha-head-1")
    _record_target_merge(context, "sha-head-2")
    assert accounting_of(context)["non_defect_churn"]["target_merge"] == 2


def test_target_merge_churn_appears_in_rendered_accounting_lines():
    context = _ChurnContext()
    _record_target_merge(context, "sha-head")
    rendered = "\n".join(render_accounting_lines(accounting_of(context)))
    assert "Non-defect churn: target merge 1, bookkeeping 0, CI noise 0" in rendered


def test_bookkeeping_churn_counts_once_per_event():
    context = _ChurnContext()
    for iteration in (2, 2, 3):
        count_accounting(context, "non_defect_churn", "bookkeeping", event=f"rejected_rereview:sha-head:{iteration}")
    churn = accounting_of(context)["non_defect_churn"]
    assert churn["bookkeeping"] == 2
    assert churn["target_merge"] == 0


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


def _assert_logged_verdicts(logs: list[str], expected_reviewers: list[Any]) -> None:
    for line in render_all_reviewer_verdicts(expected_reviewers):
        suffix = f"[Review Loop] {line}"
        assert any(entry.endswith(suffix) for entry in logs)


def test_ci_noise_churn_increments_and_deduplicates_across_run_id_order(routed_context: FlowContext):
    context = routed_context
    record_routing(context, "sha-head", NOISE_TIMING, RERUN, _noise_runs("12", "11"))
    assert accounting_of(context)["non_defect_churn"]["ci_noise"] == 1
    record_routing(context, "sha-head", NOISE_TIMING, RERUN, _noise_runs("11", "12"))
    assert accounting_of(context)["non_defect_churn"]["ci_noise"] == 1
    note_rerun(context, "sha-head", ["11", "12"])
    record_routing(context, "sha-head", NOISE_TIMING, RERUN, _noise_runs("11", "12"))
    assert accounting_of(context)["non_defect_churn"]["ci_noise"] == 2
    record_routing(context, "sha-head-2", NOISE_TIMING, RERUN, _noise_runs("11", "12"))
    assert accounting_of(context)["non_defect_churn"]["ci_noise"] == 3


def test_ci_noise_churn_renders_in_accounting_and_review_summary_lines(routed_context: FlowContext):
    context = routed_context
    record_routing(context, "sha-head", NOISE_TIMING, RERUN, _noise_runs("12", "11"))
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


def test_record_routing_ci_noise_updates_review_summary_lines(routed_context: FlowContext):
    ctx = routed_context
    record_routing(ctx, "a" * 40, NOISE_TIMING, RERUN, _noise_runs("11"))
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
    reviewers, verdict, outcome_err = _dispatch_review_ensemble(ctx, REVIEW_TARGET, 1, 3)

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
    reviewers, verdict, outcome_err = _dispatch_review_ensemble(ctx, REVIEW_TARGET, 1, 3)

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
        ctx, REVIEW_TARGET, "main", 1, ("T", "B"), FakeEnsemble(expected_reviewers), 3
    )

    assert error is None
    assert len(reviewers) == 3
    _assert_logged_verdicts(ctx.logs, expected_reviewers)


SETTLED_CI_CHECKS = {"total": 13, "passed": 12, "failed": 1, "pending": 0, "source": "github_cli"}
CI_AT_VERDICT_LINE = "  CI at verdict  : 13 total, 12 passed, 1 failed, 0 pending (github_cli)"
NAMED_CI_BLOCKER_LINE = "  Consensus blockers: external CI blocker: lint job red"
REVIEW_STAGE = "sandbox_executor.flow.stages.review"


def _ci_noise_count(context: Any) -> int:
    return accounting_of(context)["non_defect_churn"]["ci_noise"]


def _indented_verdicts(reviewers: list[Any]) -> list[str]:
    return [f"  {line}" for line in render_all_reviewer_verdicts(reviewers)]


def _clean_reviewers_blocked_by_ci() -> tuple[list[Any], list[str]]:
    reviewers = [clean_reviewer(1), clean_reviewer(2), clean_reviewer(3)]
    blockers = consensus_blockers(reviewers, ConsensusVerdict.CHANGES_REQUESTED, Adjudication(), ("lint job red",))
    return reviewers, blockers


def test_count_ci_noise_churn_counts_once_per_head_and_detail():
    context = _ChurnContext()
    count_ci_noise_churn(context, "sha-head", "11,12:0")
    count_ci_noise_churn(context, "sha-head", "11,12:0")
    assert _ci_noise_count(context) == 1
    count_ci_noise_churn(context, "sha-head", "11,12:1")
    assert _ci_noise_count(context) == 2
    count_ci_noise_churn(context, "sha-head")
    count_ci_noise_churn(context, "sha-head")
    assert _ci_noise_count(context) == 3
    count_ci_noise_churn(context, "sha-head-2")
    assert _ci_noise_count(context) == 4
    rendered = "\n".join(render_accounting_lines(accounting_of(context)))
    assert "CI noise 4" in rendered
    assert "CI noise 0" not in rendered


def test_count_ci_noise_churn_leaves_the_other_churn_reasons_at_zero():
    context = _ChurnContext()
    count_ci_noise_churn(context, "sha-head", "11:0")
    assert accounting_of(context)["non_defect_churn"] == {"target_merge": 0, "bookkeeping": 0, "ci_noise": 1}


def test_count_ci_noise_churn_shares_the_event_key_of_record_routing(routed_context: FlowContext):
    context = routed_context
    record_routing(context, "sha-head", NOISE_TIMING, RERUN, _noise_runs("12", "11"))
    assert "noise:sha-head:11,12:0" in context.review_state["accounting"]["seen_events"]
    count_ci_noise_churn(context, "sha-head", "11,12:0")
    assert _ci_noise_count(context) == 1


def test_record_routing_never_recounts_noise_stored_under_the_earlier_inline_key(routed_context: FlowContext):
    context = routed_context
    count_accounting(context, "non_defect_churn", "ci_noise", event="noise:sha-head:11,12:0")
    record_routing(context, "sha-head", NOISE_TIMING, RERUN, _noise_runs("12", "11"))
    assert _ci_noise_count(context) == 1


def test_review_loop_log_lines_list_every_reviewer_on_changes_requested():
    reviewers = [clean_reviewer(1), objecting_reviewer(2), objecting_reviewer(3)]
    lines = _format_review_loop_log_lines({"reviewers": reviewers}, CI_AT_VERDICT_LINE)
    assert lines == [*_indented_verdicts(reviewers), *render_accounting_lines(None), CI_AT_VERDICT_LINE]
    assert lines[1] == "  Reviewer 2: CHANGES_REQUESTED (critical 0, important 1, nit 0)"
    assert lines[2] == "  Reviewer 3: CHANGES_REQUESTED (critical 0, important 1, nit 0)"


def test_review_loop_log_lines_keep_reviewers_two_and_three_on_a_container_verdict_run():
    reviewers = [clean_reviewer(1), *failed_reviewers(2), clean_reviewer(3)]
    loop_res = {"reviewers": reviewers, "ensemble_verdict": str(ConsensusVerdict.FAILED)}
    lines = _format_review_loop_log_lines(loop_res, CI_AT_VERDICT_LINE)
    assert lines[:3] == _indented_verdicts(reviewers)
    assert lines[1] == "  Reviewer 2: FAILED (critical 0, important 0, nit 0)"
    assert lines[2] == "  Reviewer 3: APPROVED (critical 0, important 0, nit 0)"
    assert lines[-1] == CI_AT_VERDICT_LINE


def test_review_loop_log_lines_name_the_ci_blocker_next_to_clean_approvals():
    reviewers, blockers = _clean_reviewers_blocked_by_ci()
    loop_res = {"reviewers": reviewers, "consensus_blockers": blockers}
    lines = _format_review_loop_log_lines(loop_res, CI_AT_VERDICT_LINE)
    assert lines[:4] == [*_indented_verdicts(reviewers), NAMED_CI_BLOCKER_LINE]
    assert all("APPROVED" in line for line in lines[:3])
    assert lines[4:] == [*render_accounting_lines(None), CI_AT_VERDICT_LINE]


def test_review_loop_log_lines_join_several_blockers_on_one_line():
    loop_res = {"consensus_blockers": ["external CI blocker: lint job red", "external CI blocker: build job red"]}
    lines = _format_review_loop_log_lines(loop_res, CI_AT_VERDICT_LINE)
    assert lines[0] == "  Consensus blockers: external CI blocker: lint job red; external CI blocker: build job red"
    assert sum("Consensus blockers" in line for line in lines) == 1


@pytest.mark.parametrize(
    "loop_res",
    [
        pytest.param({}, id="missing"),
        pytest.param({"reviewers": [], "consensus_blockers": []}, id="empty"),
        pytest.param({"reviewers": None, "consensus_blockers": None}, id="none"),
    ],
)
def test_review_loop_log_lines_without_reviewers_or_blockers_are_the_earlier_summary(loop_res: dict[str, Any]):
    context = _ChurnContext()
    count_ci_noise_churn(context, "sha-head")
    recorded = {**loop_res, "review_accounting": accounting_of(context)}
    assert _format_review_loop_log_lines(loop_res, CI_AT_VERDICT_LINE) == [
        "  Review churn   : not recorded",
        CI_AT_VERDICT_LINE,
    ]
    assert _format_review_loop_log_lines(recorded, CI_AT_VERDICT_LINE) == [
        *render_accounting_lines(accounting_of(context)),
        CI_AT_VERDICT_LINE,
    ]


def test_stage_four_logs_every_verdict_the_ci_blocker_and_the_ci_noise_count(
    routed_context: FlowContext, monkeypatch: pytest.MonkeyPatch
):
    context = routed_context
    record_routing(context, "sha-head", NOISE_TIMING, RERUN, _noise_runs("12", "11"))
    reviewers, blockers = _clean_reviewers_blocked_by_ci()
    loop_res = {
        "consensus": {"approved": False},
        "reviewers": reviewers,
        "consensus_blockers": blockers,
        "review_accounting": accounting_of(context),
        "ci_checks": SETTLED_CI_CHECKS,
    }
    monkeypatch.setattr(f"{REVIEW_STAGE}.GitHubAdapter", lambda *_a, **_kw: object())
    monkeypatch.setattr(f"{REVIEW_STAGE}._run_engine_review_loop", lambda *_a, **_kw: loop_res)
    monkeypatch.setattr(f"{REVIEW_STAGE}.next_review_step_down", lambda _ctx, _loop_res: None)
    monkeypatch.setattr(f"{REVIEW_STAGE}.hold_superseded_prs", lambda _ctx, _pr, *, github=None: None)
    logged_before = len(context.logs)

    returned, step_downs = _review_loop_with_step_down(context)

    assert returned is loop_res
    assert step_downs == []
    stage_logs = context.logs[logged_before:]
    for line in [*_indented_verdicts(reviewers), NAMED_CI_BLOCKER_LINE, _ci_at_verdict_line(loop_res)]:
        assert any(entry.endswith(f"[Review Loop]{line}") for entry in stage_logs)
    assert _ci_at_verdict_line(loop_res) == CI_AT_VERDICT_LINE
    assert sum("APPROVED" in entry for entry in stage_logs) == 3
    assert any("CI noise 1" in entry for entry in stage_logs)
    assert not any("CI noise 0" in entry for entry in stage_logs)
