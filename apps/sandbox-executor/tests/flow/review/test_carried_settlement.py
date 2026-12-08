from __future__ import annotations

import dataclasses
import json
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.flow import FlowContext, load_checkpoint, local_tests_ci_status, save_checkpoint, serialize_open
from sandbox_executor.flow.review import carried_findings, carried_settlement, verdict
from sandbox_executor.flow.review.loop_state import _ReviewLoopState
from sandbox_executor.review_ensemble import (
    ConsensusVerdict,
    ParsedTrailer,
    ReviewCounts,
    ReviewerResult,
    ReviewerVerdict,
    ReviewFinding,
    serialize_review_outcome,
)
from sandbox_executor.review_report import FindingDisposition, FindingRow, finding_signature
from sandbox_executor.review_target import ReviewTarget

from tests.flow.review.test_carried_finding_clean_tree import (
    CI_FINDING,
    CODE_FINDING,
    GREEN_CI,
    HEAD_A,
    HEAD_B,
    RED_CI,
    _applied_clean_tree_dispatcher,
    _approving_reviewers,
    _dispatcher,
    _run_with_seams,
)
from tests.review_loop_stubs import EXEC_TARGET
from tests.test_review_dispatch import _make_context

AWAITING_KEY = carried_settlement._AWAITING_GREEN_CI_KEY
UNMEASURED_GREEN_CI = {**GREEN_CI, "measured": False}
MISSING_OUTCOME = "without a resolver outcome (applied with a commit or rejected with a reason): "
SETTLED = "carried finding(s) answered applied without a new diff"
OTHER_FINDING = FindingRow("R1-F2", "important", "src/other.py", 3, (2,), "unchecked input", "Check it.")
REUSED_ID_FINDING = dataclasses.replace(OTHER_FINDING, id=CODE_FINDING.id)


def _awaited(*rows: FindingRow) -> list[str]:
    return [str(finding_signature(row.severity, row.path, row.line, row.summary)) for row in rows]


def _reviewer(index: int, reviewer_verdict: ReviewerVerdict, severity: str = "") -> ReviewerResult:
    counts = ReviewCounts(**{severity: 1}) if severity else ReviewCounts()
    findings = (ReviewFinding(severity, "src/other.py", 3, "unchecked input"),) if severity else ()
    parsed = ParsedTrailer(reviewer_verdict, counts, findings)
    return ReviewerResult.completed(index, "test-agent", "test-model", f"r{index}.md", "", parsed)


def _two_clean_approvals_and(third: ReviewerResult) -> list[ReviewerResult]:
    return [*_approving_reviewers()[0][:2], third]


def _applied_without_diff_dispatcher(
    *ensemble_passes: tuple[Sequence[ReviewerResult], ConsensusVerdict],
) -> Callable[..., int]:
    remaining_passes = list(ensemble_passes)

    def fake_dispatcher(_role, _runner, _model, positional_args, **kwargs):
        result_file = Path(kwargs["result_file"])
        if "--resolve" in positional_args:
            findings = json.loads(result_file.read_text(encoding="utf-8")).get("findings", [])
            payload = {
                "resolver": True,
                "dispositions": [{"id": f["id"], "disposition": "applied"} for f in findings],
                "head_sha": "",
                "error": None,
                "exit_code": 0,
                "output_tail": "",
            }
            result_file.write_text(json.dumps(payload), encoding="utf-8")
            return 0
        reviewers, container_verdict = remaining_passes.pop(0) if len(remaining_passes) > 1 else remaining_passes[0]
        result_file.write_text(json.dumps(serialize_review_outcome(reviewers, container_verdict)), encoding="utf-8")
        return 0

    return fake_dispatcher


def _resumed_context(tmp_path: Path, dispatcher: Callable[..., int], last_reviewed_head: str = HEAD_A) -> FlowContext:
    ctx = _make_context(tmp_path, dispatcher=dispatcher, intent_data={"slug": "settle-applied"})
    ctx.carried_review_findings = serialize_open([CODE_FINDING, CI_FINDING], {})
    ctx.review_state["delta"] = {"last_reviewed_head": last_reviewed_head}
    return ctx


def _host_run(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HOLON_IN_SANDBOX", raising=False)
    monkeypatch.delenv("HOLON_ROLE", raising=False)


def _settled_lines(ctx: FlowContext) -> list[str]:
    return [line for line in ctx.logs if SETTLED in line]


def _names_missing_outcome(blockers: Sequence[str], finding_id: str) -> bool:
    return any(MISSING_OUTCOME in b and finding_id in b.split(MISSING_OUTCOME)[1].split(", ") for b in blockers)


def _assert_still_blocked(res: dict[str, Any], ctx: FlowContext) -> None:
    assert res["consensus"]["approved"] is False
    assert _names_missing_outcome(res["consensus_blockers"], CODE_FINDING.id)
    assert _settled_lines(ctx) == []


@pytest.mark.parametrize("pre_pass_ci", [RED_CI, UNMEASURED_GREEN_CI])
def test_resumed_run_settles_applied_answers_once_ci_turns_green_in_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pre_pass_ci: dict
):
    _host_run(monkeypatch)
    log: list[str] = []
    ctx = _resumed_context(tmp_path, _applied_clean_tree_dispatcher(log))

    res = _run_with_seams(ctx, monkeypatch, head_sha=HEAD_B, ci_statuses=[pre_pass_ci, GREEN_CI])

    assert log == ["resolver:R1-F1,FIND-CI-001", "ensemble"]
    assert res["consensus"]["approved"] is True
    assert res["consensus"]["passes"] == 1
    assert res["no_convergence"] is False
    assert ctx.carried_review_findings == []
    assert len(_settled_lines(ctx)) == 1
    assert f"Settled 2 {SETTLED} on {HEAD_B[:8]}" in _settled_lines(ctx)[0]
    assert AWAITING_KEY not in ctx.review_state


def test_resumed_run_stays_blocked_when_ci_never_turns_green(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _host_run(monkeypatch)
    ctx = _resumed_context(tmp_path, _applied_clean_tree_dispatcher([]))
    ctx.max_review_iterations = 3

    res = _run_with_seams(ctx, monkeypatch, head_sha=HEAD_B, ci_statuses=[RED_CI])

    _assert_still_blocked(res, ctx)
    assert ctx.review_state[AWAITING_KEY] == _awaited(CODE_FINDING, CI_FINDING)


@pytest.mark.parametrize(
    ("third_reviewer", "container_verdict"),
    [
        (_reviewer(3, ReviewerVerdict.CHANGES_REQUESTED, "important"), ConsensusVerdict.CHANGES_REQUESTED),
        (_reviewer(3, ReviewerVerdict.APPROVED, "nit"), ConsensusVerdict.APPROVED),
    ],
)
def test_resumed_run_stays_blocked_when_a_reviewer_is_not_a_clean_approval(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    third_reviewer: ReviewerResult,
    container_verdict: ConsensusVerdict,
):
    _host_run(monkeypatch)
    dispatcher = _applied_without_diff_dispatcher((_two_clean_approvals_and(third_reviewer), container_verdict))
    ctx = _resumed_context(tmp_path, dispatcher)

    res = _run_with_seams(ctx, monkeypatch, head_sha=HEAD_B, ci_statuses=[RED_CI, GREEN_CI])

    _assert_still_blocked(res, ctx)


def test_resumed_run_stays_blocked_when_fewer_than_three_verdicts_return(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    _host_run(monkeypatch)
    failed = ReviewerResult.failed(3, "test-agent", "test-model", "r3.md", "reviewer timed out")
    dispatcher = _applied_without_diff_dispatcher((_two_clean_approvals_and(failed), ConsensusVerdict.FAILED))
    ctx = _resumed_context(tmp_path, dispatcher)

    res = _run_with_seams(ctx, monkeypatch, head_sha=HEAD_B, ci_statuses=[RED_CI, GREEN_CI])

    _assert_still_blocked(res, ctx)


def test_answer_on_the_last_reviewed_head_is_never_awaited(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _host_run(monkeypatch)
    awaited: list[tuple] = []
    monkeypatch.setattr(carried_findings, "await_green_ci", lambda *args: awaited.append(args))
    ctx = _resumed_context(tmp_path, _applied_clean_tree_dispatcher([]), last_reviewed_head=HEAD_B)

    res = _run_with_seams(ctx, monkeypatch, head_sha=HEAD_B, ci_statuses=[GREEN_CI])

    _assert_still_blocked(res, ctx)
    assert awaited == []
    assert AWAITING_KEY not in ctx.review_state


def test_in_loop_finding_reusing_an_awaited_id_stays_blocked_when_answered_without_a_diff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    _host_run(monkeypatch)
    raises_reused_id = [
        _reviewer(1, ReviewerVerdict.CHANGES_REQUESTED, REUSED_ID_FINDING.severity),
        *_approving_reviewers()[0][1:],
    ]
    dispatcher = _applied_without_diff_dispatcher(
        (raises_reused_id, ConsensusVerdict.CHANGES_REQUESTED), _approving_reviewers()
    )
    ctx = _resumed_context(tmp_path, dispatcher)
    ctx.max_review_iterations = 3

    res = _run_with_seams(ctx, monkeypatch, head_sha=HEAD_B, ci_statuses=[RED_CI, GREEN_CI])

    assert res["consensus"]["approved"] is False
    assert _names_missing_outcome(res["consensus_blockers"], REUSED_ID_FINDING.id)
    (settled_line,) = _settled_lines(ctx)
    assert f"Settled 2 {SETTLED} on {HEAD_B[:8]}" in settled_line
    assert AWAITING_KEY not in ctx.review_state


def _applied(row: FindingRow, commit_sha: str | None = None) -> FindingDisposition:
    return FindingDisposition(
        row.id, row.severity, row.path, row.line, row.summary, disposition="applied", commit_sha=commit_sha
    )


def _settleable_state(ctx: FlowContext, pending: Sequence[FindingDisposition]) -> _ReviewLoopState:
    carried_settlement.await_green_ci(ctx, pending)
    state = _ReviewLoopState.create(1, 3, False)
    state.carried_rows = [CODE_FINDING]
    state.iter_findings = [CODE_FINDING]
    state.pending_dispositions = tuple(pending)
    state.reviewers = _approving_reviewers()[0]
    state.last_ci_status = dict(GREEN_CI)
    state.resolved_target = ReviewTarget(raw=EXEC_TARGET, head_branch=EXEC_TARGET, head_sha=HEAD_B)
    return state


def test_in_loop_check_does_not_settle_while_the_iteration_has_a_ci_finding(tmp_path: Path):
    ctx = _make_context(tmp_path, intent_data={"slug": "settle-ci-finding"})
    state = _settleable_state(ctx, [_applied(CODE_FINDING)])

    cleared = carried_findings._clear_stale_ci_in_loop(ctx, state, True)

    assert cleared is False
    assert state.pending_dispositions == (_applied(CODE_FINDING),)
    assert ctx.review_state[AWAITING_KEY] == _awaited(CODE_FINDING)
    blockers = verdict._finding_outcome_blockers(state.reviewers, state.iter_findings, state.pending_dispositions)
    assert _names_missing_outcome(blockers, CODE_FINDING.id)
    assert _settled_lines(ctx) == []


def test_in_loop_check_settles_when_the_iteration_has_no_ci_finding(tmp_path: Path):
    ctx = _make_context(tmp_path, intent_data={"slug": "settle-in-loop"})
    state = _settleable_state(ctx, [_applied(CODE_FINDING)])

    settled = carried_findings._clear_stale_ci_in_loop(ctx, state, False)

    assert settled is True
    assert state.pending_dispositions == (_applied(CODE_FINDING, HEAD_B),)
    assert verdict._finding_outcome_blockers(state.reviewers, state.iter_findings, state.pending_dispositions) == []


def test_await_green_ci_stores_only_applied_answers_without_a_commit(tmp_path: Path):
    ctx = _make_context(tmp_path, intent_data={"slug": "await"})
    rejected = FindingDisposition("R1-F3", "nit", "src/app.py", 4, "naming", rejection_reason="style only")
    pending = [_applied(CODE_FINDING), _applied(OTHER_FINDING, HEAD_A), rejected, _applied(CI_FINDING)]

    carried_settlement.await_green_ci(ctx, [*pending, _applied(CODE_FINDING)])

    assert ctx.review_state[AWAITING_KEY] == _awaited(CODE_FINDING, CI_FINDING)
    assert type(ctx.review_state[AWAITING_KEY]) is list


@pytest.mark.parametrize("pending", [[], [_applied(CODE_FINDING, HEAD_A)]])
def test_await_green_ci_stores_nothing_without_an_uncommitted_applied_answer(
    tmp_path: Path, pending: list[FindingDisposition]
):
    ctx = _make_context(tmp_path, intent_data={"slug": "await-nothing"})
    review_state_before = dict(ctx.review_state)

    carried_settlement.await_green_ci(ctx, pending)

    assert ctx.review_state == review_state_before


def test_forget_awaiting_green_ci_removes_the_record_and_tolerates_its_absence(tmp_path: Path):
    ctx = _make_context(tmp_path, intent_data={"slug": "forget"})
    ctx.review_state["delta"] = {"last_reviewed_head": HEAD_A}
    carried_settlement.await_green_ci(ctx, [_applied(CODE_FINDING)])

    carried_settlement.forget_awaiting_green_ci(ctx)
    carried_settlement.forget_awaiting_green_ci(ctx)

    assert ctx.review_state == {"delta": {"last_reviewed_head": HEAD_A}}


def test_awaiting_record_round_trips_through_the_flow_context_dict(tmp_path: Path):
    ctx = _make_context(tmp_path, intent_data={"slug": "round-trip"})
    carried_settlement.await_green_ci(ctx, [_applied(CODE_FINDING), _applied(CI_FINDING)])

    restored = FlowContext.from_dict(json.loads(json.dumps(ctx.to_dict())))

    assert restored.review_state[AWAITING_KEY] == _awaited(CODE_FINDING, CI_FINDING)


def _lose_the_reviewed_head(_ctx: FlowContext, state: _ReviewLoopState) -> None:
    state.resolved_target = None


def _turn_ci_red(_ctx: FlowContext, state: _ReviewLoopState) -> None:
    state.last_ci_status = dict(RED_CI)


def _leave_ci_unmeasured(_ctx: FlowContext, state: _ReviewLoopState) -> None:
    state.last_ci_status = local_tests_ci_status()


def _raise_a_consensus_blocker(_ctx: FlowContext, state: _ReviewLoopState) -> None:
    state.blockers.append("reviewer 1 security role CHANGES")


def _return_two_verdicts(_ctx: FlowContext, state: _ReviewLoopState) -> None:
    state.reviewers = state.reviewers[:2]


def _let_one_reviewer_request_changes(_ctx: FlowContext, state: _ReviewLoopState) -> None:
    state.reviewers = _two_clean_approvals_and(_reviewer(3, ReviewerVerdict.CHANGES_REQUESTED, "important"))


def _let_one_approval_raise_a_finding(_ctx: FlowContext, state: _ReviewLoopState) -> None:
    state.reviewers = _two_clean_approvals_and(_reviewer(3, ReviewerVerdict.APPROVED, "nit"))


def _drop_the_record(ctx: FlowContext, _state: _ReviewLoopState) -> None:
    carried_settlement.forget_awaiting_green_ci(ctx)


def _store_a_malformed_record(ctx: FlowContext, _state: _ReviewLoopState) -> None:
    ctx.review_state[AWAITING_KEY] = _awaited(CODE_FINDING)[0]


@pytest.mark.parametrize(
    "break_one_condition",
    [
        _drop_the_record,
        _store_a_malformed_record,
        _lose_the_reviewed_head,
        _turn_ci_red,
        _leave_ci_unmeasured,
        _raise_a_consensus_blocker,
        _return_two_verdicts,
        _let_one_reviewer_request_changes,
        _let_one_approval_raise_a_finding,
    ],
)
def test_settle_on_green_ci_changes_nothing_unless_every_condition_holds(
    tmp_path: Path, break_one_condition: Callable[[FlowContext, _ReviewLoopState], None]
):
    ctx = _make_context(tmp_path, intent_data={"slug": "settle-guard"})
    state = _settleable_state(ctx, [_applied(CODE_FINDING)])
    break_one_condition(ctx, state)
    review_state_before = json.loads(json.dumps(ctx.review_state))

    settled = carried_settlement.settle_on_green_ci(ctx, state)

    assert settled is False
    assert state.pending_dispositions == (_applied(CODE_FINDING),)
    assert ctx.review_state == review_state_before
    assert _settled_lines(ctx) == []


def test_settle_on_green_ci_stamps_only_the_awaited_applied_answers(tmp_path: Path):
    ctx = _make_context(tmp_path, intent_data={"slug": "settle"})
    awaited = [_applied(CODE_FINDING), _applied(CI_FINDING, HEAD_A)]
    state = _settleable_state(ctx, awaited)
    ctx.review_state[AWAITING_KEY] = _awaited(CODE_FINDING, CI_FINDING)
    state.pending_dispositions = (*awaited, _applied(OTHER_FINDING))

    settled = carried_settlement.settle_on_green_ci(ctx, state)

    assert settled is True
    assert state.pending_dispositions == (
        _applied(CODE_FINDING, HEAD_B),
        _applied(CI_FINDING, HEAD_A),
        _applied(OTHER_FINDING),
    )
    assert AWAITING_KEY not in ctx.review_state
    (settled_line,) = _settled_lines(ctx)
    assert settled_line.endswith(
        f"[Review Loop] Settled 2 {SETTLED} on {HEAD_B[:8]} (CI is green and all three reviewers approved)."
    )


def test_settle_on_green_ci_leaves_an_in_loop_answer_that_reuses_an_awaited_id(tmp_path: Path):
    ctx = _make_context(tmp_path, intent_data={"slug": "settle-reused-id"})
    state = _settleable_state(ctx, [_applied(CODE_FINDING)])
    state.iter_findings = [CODE_FINDING, REUSED_ID_FINDING]
    state.pending_dispositions = (_applied(CODE_FINDING), _applied(REUSED_ID_FINDING))

    settled = carried_settlement.settle_on_green_ci(ctx, state)

    assert settled is True
    assert state.pending_dispositions == (_applied(CODE_FINDING, HEAD_B), _applied(REUSED_ID_FINDING))
    assert f"Settled 1 {SETTLED}" in _settled_lines(ctx)[0]
    blockers = verdict._finding_outcome_blockers(state.reviewers, state.iter_findings, state.pending_dispositions)
    assert _names_missing_outcome(blockers, REUSED_ID_FINDING.id)


def test_settle_on_green_ci_counts_a_finding_answered_twice_once(tmp_path: Path):
    ctx = _make_context(tmp_path, intent_data={"slug": "settle-count"})
    state = _settleable_state(ctx, [_applied(CODE_FINDING)])
    raised_again = dataclasses.replace(CODE_FINDING, id="R2-F1")
    state.pending_dispositions = (_applied(CODE_FINDING), _applied(raised_again))

    settled = carried_settlement.settle_on_green_ci(ctx, state)

    assert settled is True
    assert state.pending_dispositions == (_applied(CODE_FINDING, HEAD_B), _applied(raised_again, HEAD_B))
    assert f"Settled 1 {SETTLED}" in _settled_lines(ctx)[0]


def test_settle_on_green_ci_drops_a_record_without_a_matching_pending_answer(tmp_path: Path):
    ctx = _make_context(tmp_path, intent_data={"slug": "settle-stale"})
    state = _settleable_state(ctx, [_applied(CODE_FINDING)])
    state.pending_dispositions = (_applied(OTHER_FINDING),)

    settled = carried_settlement.settle_on_green_ci(ctx, state)

    assert settled is False
    assert state.pending_dispositions == (_applied(OTHER_FINDING),)
    assert AWAITING_KEY not in ctx.review_state
    assert ctx.logs == []


def _resume_after_a_run_that_never_saw_green_ci(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FlowContext:
    ctx = _resumed_context(tmp_path, _applied_clean_tree_dispatcher([]))
    ctx.max_review_iterations = 1
    first = _run_with_seams(ctx, monkeypatch, head_sha=HEAD_B, ci_statuses=[RED_CI])
    _assert_still_blocked(first, ctx)
    resumed = load_checkpoint(save_checkpoint(ctx)).context
    resumed.max_review_iterations = 2
    resumed.logs.clear()
    return resumed


def test_stale_record_is_dropped_by_the_loop_when_the_next_resume_carries_no_finding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    _host_run(monkeypatch)
    resumed = _resume_after_a_run_that_never_saw_green_ci(tmp_path, monkeypatch)
    assert resumed.review_state[AWAITING_KEY] == _awaited(CODE_FINDING, CI_FINDING)
    assert resumed.carried_review_findings == []
    second_log: list[str] = []
    resumed.dispatcher = _dispatcher(second_log, None)

    second = _run_with_seams(resumed, monkeypatch, head_sha=HEAD_B, ci_statuses=[GREEN_CI])

    assert second_log == ["ensemble"]
    assert second["consensus"]["passes"] == 1
    assert _settled_lines(resumed) == []
    assert AWAITING_KEY not in resumed.review_state


def test_stale_record_settles_nothing_when_the_next_resume_answers_no_finding_applied(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    _host_run(monkeypatch)
    resumed = _resume_after_a_run_that_never_saw_green_ci(tmp_path, monkeypatch)
    resumed.carried_review_findings = serialize_open([CODE_FINDING], {})
    second_log: list[str] = []
    resumed.dispatcher = _dispatcher(second_log, None)

    second = _run_with_seams(resumed, monkeypatch, head_sha=HEAD_B, ci_statuses=[GREEN_CI])

    assert second_log[:2] == ["resolver:R1-F1", "ensemble"]
    _assert_still_blocked(second, resumed)
    assert AWAITING_KEY not in resumed.review_state
