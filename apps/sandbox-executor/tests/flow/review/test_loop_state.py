from __future__ import annotations

from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any

from sandbox_executor.flow.github.ci_wait import CiWaitResult
from sandbox_executor.flow.review.loop import (
    _build_consensus_data,
    _build_iteration_action_record,
    _build_loop_result,
    _ConsensusMetadata,
    _LoopResultInputs,
)
from sandbox_executor.flow.review.loop_state import (
    _advance_convergence_streak,
    _apply_diff_verdict,
    _apply_mergeability,
    _apply_post_error,
    _apply_resolver_outcome,
    _build_halt_reasons,
    _build_post_facts,
    _collect_iteration_findings,
    _evaluate_iteration_exit,
    _format_missing_ref_note,
    _ReviewLoopState,
)
from sandbox_executor.resolver_evidence import OPEN
from sandbox_executor.review_ensemble import (
    ConsensusVerdict,
    ReviewCounts,
    ReviewerResult,
    ReviewerStatus,
    ReviewerVerdict,
    ReviewFinding,
)
from sandbox_executor.review_report import FindingDisposition, FindingRow, finding_signature
from sandbox_executor.review_target import DiffVerdict, ReviewTarget


@dataclass(frozen=True)
class _FakeBreach:
    budget_seconds: float
    elapsed_seconds: float

    def describe(self) -> str:
        return f"budget ({self.budget_seconds}s)"


def _breached_timer() -> SimpleNamespace:
    timer = SimpleNamespace(budget_seconds=60.0, elapsed_seconds=75.1234)
    timer.breach = lambda: _FakeBreach(timer.budget_seconds, timer.elapsed_seconds)
    return timer


@dataclass(frozen=True)
class _FakeResolverOutcome:
    dispositions: tuple[FindingDisposition, ...] = ()
    head_sha: str = ""
    pushed: bool = False


def _finding_row(
    finding_id: str = "FIND-001",
    severity: str = "important",
    path: str = "src/app.py",
    line: int | None = 10,
    summary: str = "Null dereference",
) -> FindingRow:
    return FindingRow(
        id=finding_id,
        severity=severity,
        path=path,
        line=line,
        reviewers=(1,),
        summary=summary,
        recommendation="Guard against None",
    )


def _disposition(
    row: FindingRow,
    disposition: str,
    *,
    commit_sha: str | None = None,
    rejection_reason: str | None = None,
) -> FindingDisposition:
    return FindingDisposition(
        id=row.id,
        severity=row.severity,
        path=row.path,
        line=row.line,
        summary=row.summary,
        disposition=disposition,
        commit_sha=commit_sha,
        rejection_reason=rejection_reason,
    )


def _reviewer_result(
    index: int = 1,
    verdict: ReviewerVerdict = ReviewerVerdict.APPROVED,
    status: ReviewerStatus = ReviewerStatus.COMPLETED,
    findings: tuple[ReviewFinding, ...] = (),
) -> ReviewerResult:
    return ReviewerResult(
        index=index,
        agent="codex",
        model="m",
        status=status,
        verdict=verdict,
        counts=ReviewCounts(),
        report_path="",
        findings=findings,
    )


def test_review_loop_state_create_and_properties():
    state = _ReviewLoopState.create(3, 5, tests_failed=True, review_target="feat/x", target_branch="develop")
    assert state.first_label == 3
    assert state.last_label == 7
    assert state.budget == 5
    assert state.iteration == 2
    assert state.passes == 0
    assert state.tests_failed is True
    assert state.halted_before_loop is False
    assert state.reviewed_head_sha is None
    assert state.effective_base_branch == "develop"

    state.iteration = 4
    assert state.passes == 2
    state.resolved_target = ReviewTarget(raw="feat/x", head_sha="abc123", base_branch="release", head_branch="feat/x")
    assert state.reviewed_head_sha == "abc123"
    assert state.effective_base_branch == "release"

    state.infra_error = "target missing"
    assert state.halted_before_loop is True


def test_apply_diff_verdict_empty_unverified_and_verified():
    state_empty = _ReviewLoopState.create(1, 3, False)
    empty_out = _apply_diff_verdict(state_empty, DiffVerdict.EMPTY, "0 files changed", "feat/empty")
    assert empty_out.immediate_refusal is not None
    assert "feat/empty" in empty_out.immediate_refusal
    assert state_empty.consensus_reached is False

    state_unverified = _ReviewLoopState.create(1, 3, False)
    unv_out = _apply_diff_verdict(state_unverified, DiffVerdict.UNVERIFIED, "git error", "feat/unv")
    assert unv_out.immediate_refusal is None
    assert state_unverified.pr_allowed is False
    assert state_unverified.pr_refusal_error is not None
    assert state_unverified.pr_res == {"success": False, "skipped": True, "reason": "diff_unverified"}

    state_ok = _ReviewLoopState.create(1, 3, False)
    ok_out = _apply_diff_verdict(state_ok, DiffVerdict.VERIFIED, "2 files changed", "feat/ok")
    assert ok_out.immediate_refusal is None
    assert state_ok.pr_allowed is True
    assert state_ok.pr_refusal_error is None


def test_apply_mergeability_and_missing_ref_note():
    target = ReviewTarget(raw="feat/a", head_sha="aaa111", base_branch="main", head_branch="feat/a")
    state = _ReviewLoopState.create(1, 3, False, review_target="feat/a", target_branch="main")

    _apply_mergeability(state, target, {"merge_state_status": "CLEAN"}, is_dirty=False, sync_err=None)
    assert state.resolved_target == target
    assert state.is_dirty is False
    assert state.missing_ref is False
    assert state.mergeability_note is None
    assert state.infra_error is None

    _apply_mergeability(state, target, {"merge_state_status": "DIRTY"}, is_dirty=True, sync_err="sync failed")
    assert state.is_dirty is True
    assert state.infra_error == "sync failed"

    _apply_mergeability(state, target, {"merge_state_status": "CLEAN"}, is_dirty=False, sync_err=None)
    assert state.infra_error == "sync failed"

    missing = {"merge_state_status": "MISSING_REF", "diagnostics": {"missing_ref": "origin/ghost"}}
    _apply_mergeability(state, target, missing, is_dirty=False, sync_err=None)
    assert state.missing_ref is True
    assert state.mergeability_note == _format_missing_ref_note(missing, "feat/a", "main")
    assert "origin/ghost" in (state.mergeability_note or "")


def test_collect_iteration_findings_and_action_record():
    state = _ReviewLoopState.create(1, 3, False, review_target="feat/a")
    state.iteration = 2
    state.is_dirty = True
    state.missing_ref = True
    state.mergeability_note = "ref missing"
    state.reviewers = [
        _reviewer_result(
            index=1,
            verdict=ReviewerVerdict.CHANGES_REQUESTED,
            findings=(
                ReviewFinding(severity="nit", path="a.py", line=3, summary="style"),
                ReviewFinding(severity="important", path="b.py", line=7, summary="bug"),
            ),
        )
    ]

    collected = _collect_iteration_findings(state, ci_finding=True)
    assert collected.infra_ids == ["FIND-DIRTY-002", "FIND-REF-002", "FIND-CI-002"]
    assert collected.finding_ids[:3] == ["FIND-DIRTY-002", "FIND-REF-002", "FIND-CI-002"]
    assert len(collected.finding_ids) == 5
    assert collected.severity == "critical"
    assert "ref missing" in collected.findings_context

    state.ensemble_verdict = ConsensusVerdict.CHANGES_REQUESTED
    record = _build_iteration_action_record(state, "feat/a", collected.findings_context, "ACT-REV-1", "REV-ITR-2-1")
    assert record["action_id"] == "ACT-REV-1"
    assert record["execution_id"] == "REV-ITR-2-1"
    assert record["outcome"] == "failure"
    assert record["review_severity"] == "critical"
    assert record["review_iteration"] == 2
    assert record["review_finding_ids"] == collected.finding_ids
    assert record["error_context"] is not None

    clean_state = _ReviewLoopState.create(1, 3, False, review_target="feat/clean")
    clean_state.iteration = 1
    clean_state.ensemble_verdict = ConsensusVerdict.APPROVED
    clean_collected = _collect_iteration_findings(clean_state, ci_finding=False)
    assert clean_collected.severity == "clean"
    clean_record = _build_iteration_action_record(
        clean_state, "feat/clean", clean_collected.findings_context, "ACT-REV-2", "REV-ITR-1-2"
    )
    assert clean_record["outcome"] == "success"
    assert clean_record["review_severity"] is None
    assert clean_record["review_finding_ids"] is None
    assert clean_record["error_context"] is None


def test_evaluate_iteration_exit_fail_closed_and_approval():
    timer = _breached_timer()

    s_ref = _ReviewLoopState.create(1, 3, False)
    s_ref.iteration = 1
    s_ref.missing_ref = True
    s_ref.tests_not_measured = True
    s_ref.ensemble_verdict = ConsensusVerdict.APPROVED
    out_ref = _evaluate_iteration_exit(s_ref, True, timer, True)
    assert out_ref.should_break is True
    assert "mergeability" in out_ref.log_message

    s_unmeasured = _ReviewLoopState.create(1, 3, False)
    s_unmeasured.iteration = 1
    s_unmeasured.tests_not_measured = True
    s_unmeasured.ensemble_verdict = ConsensusVerdict.APPROVED
    out_unmeasured = _evaluate_iteration_exit(s_unmeasured, False, timer, False)
    assert out_unmeasured.should_break is True
    assert "test results not measured" in out_unmeasured.log_message

    s_carried = _ReviewLoopState.create(1, 3, False)
    s_carried.iteration = 1
    s_carried.ensemble_verdict = ConsensusVerdict.APPROVED
    s_carried.carried_rows = [_finding_row("FIND-009")]
    out_carried = _evaluate_iteration_exit(s_carried, False, timer, False)
    assert out_carried.should_break is True
    assert s_carried.ensemble_verdict is ConsensusVerdict.CHANGES_REQUESTED
    assert s_carried.carried_block in s_carried.blockers
    assert s_carried.consensus_reached is False

    s_approved = _ReviewLoopState.create(1, 3, False)
    s_approved.iteration = 1
    s_approved.ensemble_verdict = ConsensusVerdict.APPROVED
    out_approved = _evaluate_iteration_exit(s_approved, False, timer, False)
    assert out_approved.should_break is True
    assert out_approved.clear_scope_paths is True
    assert s_approved.consensus_reached is True


def test_evaluate_iteration_exit_budget_dry_run_and_verdict():
    timer = _breached_timer()

    s_breach = _ReviewLoopState.create(1, 3, False)
    s_breach.iteration = 2
    s_breach.ensemble_verdict = ConsensusVerdict.CHANGES_REQUESTED
    out_breach = _evaluate_iteration_exit(s_breach, True, timer, False)
    assert out_breach.should_break is True
    assert s_breach.budget_breach == {
        "stage": "review",
        "budget_name": "review_iteration",
        "budget_seconds": 60.0,
        "elapsed_seconds": 75.123,
        "iteration": 2,
    }

    s_dry = _ReviewLoopState.create(1, 3, False)
    s_dry.iteration = 1
    s_dry.ensemble_verdict = ConsensusVerdict.CHANGES_REQUESTED
    out_dry = _evaluate_iteration_exit(s_dry, False, timer, True)
    assert out_dry.should_break is True
    assert "Dry run" in out_dry.log_message

    s_failed = _ReviewLoopState.create(1, 3, False)
    s_failed.iteration = 1
    s_failed.ensemble_verdict = ConsensusVerdict.FAILED
    out_failed = _evaluate_iteration_exit(s_failed, False, timer, False)
    assert out_failed.should_break is True
    assert "FAILED" in out_failed.log_message

    s_continue = _ReviewLoopState.create(1, 3, False)
    s_continue.iteration = 1
    s_continue.ensemble_verdict = ConsensusVerdict.CHANGES_REQUESTED
    out_continue = _evaluate_iteration_exit(s_continue, False, timer, False)
    assert out_continue.should_break is False


def test_advance_convergence_streak_triggers_and_resets():
    row_a = _finding_row("FIND-001", summary="Issue A")
    row_b = _finding_row("FIND-002", summary="Issue B")
    state = _ReviewLoopState.create(1, 5, False)
    state.resolved_target = ReviewTarget(raw="feat/a", head_sha="sha1", base_branch="main", head_branch="feat/a")
    state.pending_dispositions = (_disposition(row_a, "applied"),)

    assert _advance_convergence_streak(state, [row_a]) is False
    assert state.unchanged_streak == 1
    assert _advance_convergence_streak(state, [row_a]) is False
    assert state.unchanged_streak == 2

    state.resolved_target = ReviewTarget(raw="feat/a", head_sha="sha2", base_branch="main", head_branch="feat/a")
    assert _advance_convergence_streak(state, [row_a]) is False
    assert state.unchanged_streak == 1

    assert _advance_convergence_streak(state, [row_b]) is False
    assert state.unchanged_streak == 1
    assert _advance_convergence_streak(state, [row_b]) is False
    assert state.unchanged_streak == 2
    assert _advance_convergence_streak(state, [row_b]) is True
    assert state.no_convergence is True
    assert state.pending_dispositions == ()


def test_apply_resolver_outcome_buffers_flushes_and_advances_head():
    row_a = _finding_row("FIND-001", summary="Fix A")
    row_b = _finding_row("FIND-002", summary="Open B")
    state = _ReviewLoopState.create(1, 3, False)
    state.iteration = 1
    state.resolved_target = ReviewTarget(raw="feat/a", head_sha="sha1", base_branch="main", head_branch="feat/a")
    state.ci_wait = CiWaitResult(exhausted=True, waited_seconds=10.0, budget_seconds=60.0, pending_checks=("ci",))

    outcome_unpushed = _FakeResolverOutcome(
        dispositions=(_disposition(row_a, "applied"), _disposition(row_b, OPEN)),
        head_sha="sha1",
        pushed=False,
    )
    t1 = _apply_resolver_outcome(state, outcome_unpushed, [row_a, row_b], "sha1")
    assert t1.to_record == ()
    assert t1.pushed_head is None
    assert len(state.pending_dispositions) == 1
    assert finding_signature(row_b.severity, row_b.path, row_b.line, row_b.summary) in state.open_dispositions
    assert len(state.carried_rows) == 2

    state.iteration = 2
    outcome_pushed = _FakeResolverOutcome(dispositions=(_disposition(row_b, "applied"),), head_sha="sha2", pushed=True)
    t2 = _apply_resolver_outcome(state, outcome_pushed, [row_a, row_b], "sha1")
    assert len(t2.to_record) == 1
    assert t2.to_record[0].commit_sha == "sha2"
    assert state.pending_dispositions == ()
    assert t2.pushed_head == "sha2"
    assert state.reviewed_head_sha == "sha2"
    assert state.ci_wait is None
    assert [r.id for r in state.carried_rows] == ["FIND-001"]

    state_last = _ReviewLoopState.create(1, 2, False)
    state_last.iteration = 2
    outcome_last = _FakeResolverOutcome(dispositions=(_disposition(row_a, "applied"),), head_sha="", pushed=False)
    t3 = _apply_resolver_outcome(state_last, outcome_last, [row_a], "sha1")
    assert len(t3.to_record) == 1
    assert t3.to_record[0].commit_sha is None
    assert state_last.pending_dispositions == ()


def test_post_facts_post_error_halt_reasons_consensus_and_loop_result():
    state = _ReviewLoopState.create(1, 3, False, review_target="feat/x")
    state.iteration = 2
    state.consensus_reached = True
    state.ensemble_verdict = ConsensusVerdict.APPROVED
    state.reviewers = [_reviewer_result(1, ReviewerVerdict.APPROVED)]
    state.pr_res = {"pr_url": "https://example/pr/1", "pr_number": 1}

    facts = _build_post_facts(state, effective_dry_run=False, skip_post=False)
    assert facts.consensus_reached is True
    assert facts.reviewer_completed is True
    assert facts.halted_early is False
    assert facts.verdict_terminal is True

    approved, status, score = _apply_post_error(state, None, {}, "approved")
    assert (approved, status, score) == (True, "approved", 1.0)

    approved_cg, status_cg, score_cg = _apply_post_error(
        state, "conflict gate: dirty", {"conflict_gate": True}, "approved"
    )
    assert (approved_cg, status_cg, score_cg) == (False, "conflict_gate", 0.0)
    assert state.consensus_reached is False

    state.consensus_reached = True
    approved_pf, status_pf, score_pf = _apply_post_error(state, "network timeout", {}, "approved")
    assert (approved_pf, status_pf, score_pf) == (False, "post_failed", 0.0)

    state.pr_refusal_error = "empty diff"
    state.resolver_error = "crash"
    state.blocked_on = {"reason": "baseline red"}
    state.carried_block = "1 finding open"
    state.tests_not_measured = True
    state.reviewers = [_reviewer_result(1, ReviewerVerdict.CHANGES_REQUESTED)]
    reasons_cg = _build_halt_reasons(state, "conflict gate: dirty", "conflict_gate")
    assert any("empty diff" in r for r in reasons_cg)
    assert "resolver failed: crash" in reasons_cg
    assert "blocked on: baseline red" in reasons_cg
    assert "1 finding open" in reasons_cg
    assert "conflict gate: dirty" in reasons_cg
    assert "test results not measured" in reasons_cg
    assert any(r.startswith("not approved:") for r in reasons_cg)

    reasons_pf = _build_halt_reasons(state, "network timeout", "post_failed")
    assert "consensus post failed" in reasons_pf

    consensus_data = _build_consensus_data(
        state,
        _ConsensusMetadata(
            agent="codex",
            model="m",
            ensemble_size=1,
            base_branch="main",
            intent_data={"slug": "x"},
            target_commit="sha999",
            approval_fingerprint=None,
            consensus_status="post_failed",
        ),
    )
    assert consensus_data["target_commit"] == "sha999"
    assert consensus_data["pr_number"] == 1

    remaining = [_finding_row("FIND-010")]
    dry_res = _build_loop_result(
        state,
        _LoopResultInputs(
            review_target="feat/x",
            consensus_status="post_failed",
            approval_score=0.0,
            consensus_data=consensus_data,
            gates={},
            posting_res={},
            post_error="network timeout",
            calibration_freshness=None,
            effective_dry_run=True,
            remaining_findings=remaining,
        ),
    )
    assert "open_findings" not in dry_res
    assert dry_res["error"] == "empty diff"

    state.pr_refusal_error = None
    live_res: dict[str, Any] = _build_loop_result(
        state,
        _LoopResultInputs(
            review_target="feat/x",
            consensus_status="post_failed",
            approval_score=0.0,
            consensus_data=consensus_data,
            gates={"diff": "ok"},
            posting_res={"error": "network timeout"},
            post_error="network timeout",
            calibration_freshness={"fresh": True},
            effective_dry_run=False,
            remaining_findings=remaining,
        ),
    )
    assert len(live_res["open_findings"]) == 1
    assert live_res["error"] == "network timeout"
    assert live_res["consensus"]["gates"] == {"diff": "ok"}


def test_pending_ci_continues_loop_and_keeps_post_local() -> None:
    from sandbox_executor.flow.review.posting import decide_post

    state = _ReviewLoopState.create(1, 2, False, review_target="feat/pending")
    state.iteration = 2
    state.ensemble_verdict = ConsensusVerdict.PENDING_CI
    state.reviewers = [_reviewer_result(1), _reviewer_result(2), _reviewer_result(3)]

    exit_decision = _evaluate_iteration_exit(state, False, _breached_timer(), False)
    assert exit_decision.should_break is False

    facts = _build_post_facts(state, effective_dry_run=False, skip_post=False)
    assert facts.pending_ci is True
    assert facts.verdict_terminal is False
    assert facts.iteration == facts.last_label

    post_decision = decide_post(facts)
    assert post_decision.post is False
    assert "pending" in post_decision.reason.lower()


def test_pending_ci_verdict_helpers_and_summary() -> None:
    from sandbox_executor.flow.review.adjudication import Adjudication
    from sandbox_executor.flow.review.verdict import (
        _loop_status,
        consensus_blockers,
        decide_returned_consensus,
        review_summary_lines,
    )

    reviewers = [_reviewer_result(1), _reviewer_result(2), _reviewer_result(3)]
    empty_adj = Adjudication()

    assert consensus_blockers(reviewers, ConsensusVerdict.PENDING_CI, empty_adj) == []
    assert (
        decide_returned_consensus(reviewers, 3, mergeable=True, ci_green=None, blockers=[])
        is ConsensusVerdict.PENDING_CI
    )
    assert (
        decide_returned_consensus(reviewers, 3, mergeable=True, ci_green=None, blockers=["role objection"])
        is ConsensusVerdict.CHANGES_REQUESTED
    )
    assert _loop_status(False, ConsensusVerdict.PENDING_CI, False, False, False) == "pending_ci"

    lines = review_summary_lines(
        {
            "ensemble_verdict": str(ConsensusVerdict.PENDING_CI),
            "reviewers": [],
            "review_data": {"roles": [], "findings": []},
        }
    )
    assert any("PENDING_CI" in line for line in lines)
    assert not any("CHANGES_REQUESTED" in line for line in lines)
