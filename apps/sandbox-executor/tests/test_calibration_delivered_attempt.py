from __future__ import annotations

import copy
import json
import subprocess
from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_executor.calibration import PredictedMetrics, parse_actual_metrics
from sandbox_executor.calibration.actual import ActualMetrics
from sandbox_executor.calibration_outcome import (
    SYNC_CONFLICT_STATUS,
    TOUCH_SET_FAILURE_REASON,
    without_superseded_refusals,
)
from sandbox_executor.flow.stages.touch_set_guard import TOUCH_SET_VIOLATION
from sandbox_executor.git import EMPTY_DIFF_FAILURE_REASON
from sandbox_executor.module_budget_guard import MODULE_BUDGET_CHANGE_REFUSED

PLAN = "I-t/P-t/_"
OTHER_PLAN = "I-t/P-other/_"
FIRST, SECOND = "E-1", "E-2"
IMPACT = 50.0
DELIVERED_FIGURES = {"tokens": 900_000, "elapsed_seconds": 1800.0}
LATER_FIGURES = {"tokens": 40_000, "elapsed_seconds": 120.0}
UNMEASURED_FIGURES = {"tokens": None, "elapsed_seconds": None}

Row = dict[str, Any]


def _attempt_row(minute: int, execution_id: str, figures: Row, failure_reason: str | None = None) -> Row:
    outcome = (
        {"status": "success", "ledger_revision": 1}
        if failure_reason is None
        else {"status": "failed", "ledger_revision": 2, "failure_reason": failure_reason}
    )
    return {
        "entry_type": "summary",
        "execution_id": execution_id,
        "plan_branch": PLAN,
        "created_at": f"2026-12-20T10:{minute:02d}:00Z",
        **outcome,
        **figures,
    }


def _review_row(minute: int, *, status: str = "approved", plan_branch: str = PLAN) -> Row:
    return {
        "entry_type": "summary",
        "execution_id": "REV-1798000000-abc-claude-agent",
        "plan_branch": plan_branch,
        "status": status,
        "created_at": f"2026-12-20T10:{minute:02d}:00Z",
    }


def _delivery_refused_for_touch_set() -> list[Row]:
    return [
        _attempt_row(1, FIRST, DELIVERED_FIGURES),
        _attempt_row(2, FIRST, DELIVERED_FIGURES, TOUCH_SET_FAILURE_REASON),
    ]


def _refused_attempt(
    execution_id: str,
    *,
    with_success_row: bool,
    figures: Row = LATER_FIGURES,
    reason: str = EMPTY_DIFF_FAILURE_REASON,
) -> list[Row]:
    own_success = [_attempt_row(11, execution_id, figures)] if with_success_row else []
    return [*own_success, _attempt_row(12, execution_id, figures, reason)]


@pytest.fixture
def score(monkeypatch: pytest.MonkeyPatch):
    def run_without_git(cmd: list[str], **_kwargs: object) -> SimpleNamespace:
        stdout = "1 file changed, 10 insertions(+), 2 deletions(-)\n" if "diff" in cmd else ""
        return SimpleNamespace(returncode=0, stdout=stdout)

    def score_rows(rows: list[Row]) -> ActualMetrics:
        ledger = "".join(json.dumps(row) + "\n" for row in rows)
        monkeypatch.setattr(
            "sandbox_executor.calibration.actual_evidence.read_git_file", lambda *_args, **_kwargs: ledger
        )
        monkeypatch.setattr(subprocess, "run", run_without_git)
        predicted = PredictedMetrics(p_success=0.95, entropy=1.0, impact=IMPACT, cost=4.0, learning_value=2.0, ev=46.0)
        actual, _meta = parse_actual_metrics(FIRST, PLAN, predicted)
        return actual

    return score_rows


def _assert_figures(actual: ActualMetrics, figures: Row) -> None:
    assert actual.tokens == figures["tokens"]
    assert actual.duration_seconds == figures["elapsed_seconds"]


def _assert_scored_as_delivered(actual: ActualMetrics, figures: Row = DELIVERED_FIGURES) -> None:
    _assert_figures(actual, figures)
    assert actual.exit_code == 0
    assert actual.p_success == actual.p_success_clean == actual.p_success_with_bugs == 1.0
    assert actual.impact == actual.impact_with_bugs == IMPACT
    assert actual.ev == actual.ev_clean == actual.ev_with_bugs
    assert actual.ev_clean > 0.0
    assert actual.bug_ev_drag == 0.0


def _assert_scored_as_failed(actual: ActualMetrics, figures: Row) -> None:
    _assert_figures(actual, figures)
    assert actual.exit_code == 1
    assert actual.p_success == actual.p_success_clean == actual.p_success_with_bugs == 0.0
    assert actual.impact == actual.impact_with_bugs == 0.0
    assert actual.ev_clean == actual.ev_with_bugs < 0.0


both_empty_attempt_shapes = pytest.mark.parametrize(
    "with_success_row", [True, False], ids=["own_success", "no_success"]
)
shared_and_separate_ids = pytest.mark.parametrize("empty_id", [FIRST, SECOND], ids=["shared_id", "separate_id"])
other_failure_reasons = pytest.mark.parametrize("reason", [MODULE_BUDGET_CHANGE_REFUSED, "gates_failed", ""])
both_refusal_reasons = pytest.mark.parametrize("reason", [EMPTY_DIFF_FAILURE_REASON, TOUCH_SET_FAILURE_REASON])


class TestSupersededRefusal:
    @both_empty_attempt_shapes
    @shared_and_separate_ids
    @pytest.mark.parametrize("approved_status", ["approved", "halted_for_human"])
    def test_approved_delivery_keeps_its_figures_after_touch_set_and_empty_diff_refusals(
        self, score, with_success_row: bool, empty_id: str, approved_status: str
    ) -> None:
        rows = [
            *_delivery_refused_for_touch_set(),
            *_refused_attempt(empty_id, with_success_row=with_success_row),
            _review_row(20, status=approved_status),
        ]
        _assert_scored_as_delivered(score(rows))

    @both_empty_attempt_shapes
    @shared_and_separate_ids
    def test_approved_delivery_keeps_its_figures_after_an_empty_diff_refusal_alone(
        self, score, with_success_row: bool, empty_id: str
    ) -> None:
        rows = [
            _attempt_row(1, FIRST, DELIVERED_FIGURES),
            *_refused_attempt(empty_id, with_success_row=with_success_row),
            _review_row(20),
        ]
        _assert_scored_as_delivered(score(rows))

    def test_touch_set_refusal_directly_followed_by_an_approval_uses_the_refused_attempt(self, score) -> None:
        rows = [*_delivery_refused_for_touch_set(), _review_row(20)]
        _assert_scored_as_delivered(score(rows))

    def test_latest_delivered_attempt_wins_over_an_earlier_refused_one(self, score) -> None:
        rows = [
            _attempt_row(1, FIRST, LATER_FIGURES),
            _attempt_row(2, FIRST, LATER_FIGURES, TOUCH_SET_FAILURE_REASON),
            _attempt_row(3, FIRST, DELIVERED_FIGURES),
            _attempt_row(4, FIRST, DELIVERED_FIGURES, TOUCH_SET_FAILURE_REASON),
            _review_row(20),
        ]
        _assert_scored_as_delivered(score(rows))

    @both_empty_attempt_shapes
    @shared_and_separate_ids
    @both_refusal_reasons
    @pytest.mark.parametrize("figures", [DELIVERED_FIGURES, UNMEASURED_FIGURES], ids=["measured", "unmeasured"])
    def test_delivery_after_a_refused_attempt_never_takes_the_refused_figures(
        self, score, with_success_row: bool, empty_id: str, reason: str, figures: Row
    ) -> None:
        rows = [
            *_refused_attempt(empty_id, with_success_row=with_success_row, reason=reason),
            _attempt_row(15, FIRST, figures),
            _review_row(20),
        ]
        _assert_scored_as_delivered(score(rows), figures)

    @both_refusal_reasons
    def test_delivery_after_a_refused_attempt_never_takes_its_tool_call_failures(self, reason: str) -> None:
        refused_rows = [
            {**row, "tool_call_failure_count": 7}
            for row in _refused_attempt(FIRST, with_success_row=True, reason=reason)
        ]
        delivered = _attempt_row(15, FIRST, UNMEASURED_FIGURES)
        execution_rows = [*refused_rows, delivered]
        assert without_superseded_refusals(execution_rows, [*execution_rows, _review_row(20)]) == [delivered]


class TestRefusalThatStands:
    @both_empty_attempt_shapes
    @shared_and_separate_ids
    def test_refusals_without_an_approval_score_as_failed(self, score, with_success_row: bool, empty_id: str) -> None:
        actual = score(
            [*_delivery_refused_for_touch_set(), *_refused_attempt(empty_id, with_success_row=with_success_row)]
        )
        _assert_figures(actual, LATER_FIGURES)
        assert actual.exit_code == 1
        assert actual.p_success_with_bugs == 0.0
        assert actual.ev_with_bugs < 0.0

    @both_empty_attempt_shapes
    def test_empty_diff_without_a_delivered_attempt_stays_failed_after_an_approval(
        self, score, with_success_row: bool
    ) -> None:
        rows = [*_refused_attempt(FIRST, with_success_row=with_success_row), _review_row(20)]
        _assert_scored_as_failed(score(rows), LATER_FIGURES)

    def test_unmeasured_attempts_that_cannot_be_told_apart_stay_failed(self, score) -> None:
        rows = [
            _attempt_row(1, FIRST, UNMEASURED_FIGURES),
            *_refused_attempt(FIRST, with_success_row=True, figures=UNMEASURED_FIGURES),
            _review_row(20),
        ]
        _assert_scored_as_failed(score(rows), UNMEASURED_FIGURES)

    def test_approval_before_the_refusal_supersedes_nothing(self, score) -> None:
        delivered, refusal = _delivery_refused_for_touch_set()
        rows = [delivered, _review_row(1), refusal]
        _assert_scored_as_failed(score(rows), DELIVERED_FIGURES)

    def test_delivery_followed_by_its_own_empty_diff_refusal_supersedes_no_earlier_refusal(self, score) -> None:
        rows = [
            _attempt_row(1, FIRST, DELIVERED_FIGURES, TOUCH_SET_FAILURE_REASON),
            *_refused_attempt(SECOND, with_success_row=True),
            _review_row(20),
        ]
        _assert_scored_as_failed(score(rows), LATER_FIGURES)

    def test_approval_of_another_plan_supersedes_nothing(self, score) -> None:
        rows = [*_delivery_refused_for_touch_set(), _review_row(20, plan_branch=OTHER_PLAN)]
        _assert_scored_as_failed(score(rows), DELIVERED_FIGURES)

    def test_failed_review_supersedes_nothing(self, score) -> None:
        rows = [*_delivery_refused_for_touch_set(), _review_row(20, status="failed")]
        _assert_scored_as_failed(score(rows), DELIVERED_FIGURES)


class TestOtherFailuresKeepTheirMeaning:
    @pytest.mark.parametrize("reason", ["gates_failed", "diff_unverified", ""])
    def test_failure_for_another_reason_after_a_delivery_is_a_bug_despite_an_approval(self, score, reason: str) -> None:
        rows = [
            _attempt_row(1, FIRST, DELIVERED_FIGURES),
            _attempt_row(11, SECOND, LATER_FIGURES, reason),
            _review_row(20),
        ]
        actual = score(rows)
        _assert_figures(actual, LATER_FIGURES)
        assert actual.exit_code == 1
        assert actual.p_success_clean == 1.0
        assert actual.p_success_with_bugs == 0.0
        assert actual.bug_ev_drag == IMPACT

    @other_failure_reasons
    def test_later_attempt_that_failed_for_another_reason_never_replaces_the_refused_delivery(
        self, score, reason: str
    ) -> None:
        rows = [
            *_delivery_refused_for_touch_set(),
            *_refused_attempt(SECOND, with_success_row=True, reason=reason),
            _review_row(20),
        ]
        actual = score(rows)
        _assert_figures(actual, LATER_FIGURES)
        assert actual.exit_code == 1
        assert actual.p_success_clean == 1.0
        assert actual.ev_clean > 0.0
        assert actual.p_success_with_bugs == 0.0
        assert actual.bug_ev_drag == IMPACT

    @other_failure_reasons
    def test_later_failure_under_the_id_of_the_refused_delivery_stays_failed(self, score, reason: str) -> None:
        rows = [
            *_delivery_refused_for_touch_set(),
            *_refused_attempt(FIRST, with_success_row=True, reason=reason),
            _review_row(20),
        ]
        _assert_scored_as_failed(score(rows), LATER_FIGURES)

    @other_failure_reasons
    def test_failed_retry_under_the_id_of_the_refused_delivery_never_revives_an_older_refused_attempt(
        self, score, reason: str
    ) -> None:
        delivered = _attempt_row(11, SECOND, LATER_FIGURES)
        failed_retry = _attempt_row(13, SECOND, UNMEASURED_FIGURES, reason)
        execution_rows = [
            *_delivery_refused_for_touch_set(),
            delivered,
            _attempt_row(12, SECOND, LATER_FIGURES, TOUCH_SET_FAILURE_REASON),
            failed_retry,
        ]
        rows = [*execution_rows, _review_row(20)]
        assert without_superseded_refusals(execution_rows, rows) == [delivered, failed_retry]
        actual = score(rows)
        assert actual.exit_code == 1
        assert actual.p_success_clean == actual.p_success_with_bugs == 0.0
        assert actual.bug_ev_drag == 0.0

    @other_failure_reasons
    @pytest.mark.parametrize("approval_minute", [12, 20], ids=["approved_before_retry", "approved_after_retry"])
    def test_failed_retry_under_the_id_of_an_unrefused_delivery_never_revives_an_older_refused_attempt(
        self, score, reason: str, approval_minute: int
    ) -> None:
        delivered = _attempt_row(11, SECOND, LATER_FIGURES)
        failed_retry = _attempt_row(13, SECOND, UNMEASURED_FIGURES, reason)
        execution_rows = [*_delivery_refused_for_touch_set(), delivered, failed_retry]
        rows = [*execution_rows, _review_row(approval_minute)]
        assert without_superseded_refusals(execution_rows, rows) == [delivered, failed_retry]
        actual = score(rows)
        assert actual.exit_code == 1
        assert actual.p_success_clean == actual.p_success_with_bugs == 0.0
        assert actual.bug_ev_drag == 0.0

    def test_failure_after_the_approval_never_overturns_an_approved_delivery_with_equal_figures(self) -> None:
        delivered = _attempt_row(11, SECOND, UNMEASURED_FIGURES)
        failed_retry = _attempt_row(13, SECOND, UNMEASURED_FIGURES, "gates_failed")
        execution_rows = [*_delivery_refused_for_touch_set(), delivered, failed_retry]
        kept = without_superseded_refusals(execution_rows, [*execution_rows, _review_row(12)])
        assert kept == [delivered, failed_retry]

    def test_later_attempt_with_a_resolved_sync_conflict_is_the_delivery(self) -> None:
        success = _attempt_row(11, SECOND, LATER_FIGURES)
        conflict = {**success, "status": SYNC_CONFLICT_STATUS, "ledger_revision": 2}
        execution_rows = [*_delivery_refused_for_touch_set(), success, conflict]
        kept = without_superseded_refusals(execution_rows, [*execution_rows, _review_row(20)])
        assert kept == [success, conflict]

    def test_red_gates_before_a_superseded_empty_attempt_still_score_as_failed(self, score) -> None:
        rows = [
            _attempt_row(1, FIRST, DELIVERED_FIGURES),
            _attempt_row(2, FIRST, DELIVERED_FIGURES, "gates_failed"),
            *_refused_attempt(SECOND, with_success_row=True),
            _review_row(20),
        ]
        _assert_scored_as_failed(score(rows), DELIVERED_FIGURES)

    def test_single_successful_attempt_scores_as_before(self, score) -> None:
        rows = [_attempt_row(1, FIRST, DELIVERED_FIGURES), _review_row(20)]
        _assert_scored_as_delivered(score(rows))


class TestRuleOnRows:
    def test_only_superseded_rows_are_left_out_and_no_row_is_changed(self) -> None:
        delivered, touch_set_refusal = _delivery_refused_for_touch_set()
        execution_rows = [delivered, touch_set_refusal, *_refused_attempt(FIRST, with_success_row=True)]
        plan_rows = [*execution_rows, _review_row(20)]
        recorded = copy.deepcopy(plan_rows)
        kept = without_superseded_refusals(execution_rows, plan_rows)
        assert len(kept) == 1
        assert kept[0] is delivered
        assert plan_rows == recorded

    @both_refusal_reasons
    def test_delivery_after_the_approval_supersedes_no_earlier_refusal(self, reason: str) -> None:
        refused_rows = _refused_attempt(SECOND, with_success_row=False, reason=reason)
        execution_rows = [*refused_rows, _attempt_row(15, FIRST, DELIVERED_FIGURES)]
        assert without_superseded_refusals(execution_rows, [*execution_rows, _review_row(13)]) == execution_rows

    def test_rows_keep_their_input_order_when_nothing_is_superseded(self) -> None:
        rows = [*reversed(_delivery_refused_for_touch_set()), _attempt_row(0, SECOND, LATER_FIGURES)]
        assert without_superseded_refusals(rows, rows) == rows

    def test_touch_set_reason_matches_the_flow_engine(self) -> None:
        assert TOUCH_SET_FAILURE_REASON == TOUCH_SET_VIOLATION
