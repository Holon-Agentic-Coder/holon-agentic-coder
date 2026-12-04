"""Hermetic tests for a plan's final summary row: flow order by instant and superseded sync conflicts."""

from __future__ import annotations

import json
import subprocess
from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_executor.calibration import PredictedMetrics, parse_actual_metrics
from sandbox_executor.calibration_ev import evaluate_dual_ev_outcomes
from sandbox_executor.calibration_outcome import (
    is_converged_record,
    latest_summary_row,
    summary_row_order_key,
)

PLAN = "I-t/P-t/_"
IMPACT, COST = 50.0, 4.0


def _row(status: str, created_at: str, **extra: Any) -> dict[str, Any]:
    return {"entry_type": "summary", "plan_branch": PLAN, "status": status, "created_at": created_at, **extra}


def _conflict_flow(
    *, conflict_exit_code: int = 0, resolved: bool = True, resolved_status: str = "halted_for_human"
) -> list[dict[str, Any]]:
    rows = [
        _row("success", "2026-11-20T01:00:00+00:00", execution_id="E-1", exit_code=0, ledger_revision=1),
        _row(
            "sync_conflict",
            "2026-11-20T01:05:00+00:00",
            execution_id="E-1",
            exit_code=conflict_exit_code,
            ledger_revision=2,
        ),
    ]
    if resolved:
        rows.append(_row(resolved_status, "2026-11-20T02:00:00Z", execution_id="REV-1"))
    return rows


def _evaluate(rows: list[dict[str, Any]]) -> Any:
    return evaluate_dual_ev_outcomes(rows, "E-1", PLAN, IMPACT, COST)


class TestResolvedSyncConflict:
    @pytest.mark.parametrize("resolved_status", ("halted_for_human", "approved"))
    def test_resolved_conflict_converges_with_full_impact(self, resolved_status: str) -> None:
        metrics = _evaluate(_conflict_flow(resolved_status=resolved_status))
        assert metrics.p_success_clean == 1.0
        assert metrics.impact_clean == IMPACT
        assert metrics.p_success_with_bugs == 1.0
        assert metrics.impact_with_bugs == IMPACT
        assert metrics.ev_with_bugs == metrics.ev_clean
        assert metrics.bug_ev_drag == 0.0

    def test_resolved_conflict_with_nonzero_exit_is_not_a_bug(self) -> None:
        metrics = _evaluate(_conflict_flow(conflict_exit_code=1))
        assert metrics.p_success_with_bugs == 1.0
        assert metrics.bug_ev_drag == 0.0


class TestUnresolvedSyncConflict:
    def _assert_failed(self, metrics: Any) -> None:
        assert metrics.p_success_clean == 0.0
        assert metrics.impact_clean == 0.0
        assert metrics.p_success_with_bugs == 0.0
        assert metrics.ev_with_bugs == -COST

    def test_final_conflict_with_copied_zero_exit_scores_failed(self) -> None:
        self._assert_failed(_evaluate(_conflict_flow(resolved=False)))

    def test_final_conflict_with_nonzero_exit_scores_failed(self) -> None:
        self._assert_failed(_evaluate(_conflict_flow(conflict_exit_code=1, resolved=False)))


class TestOrderingByInstant:
    def test_offset_and_z_formats_order_by_instant_not_string(self) -> None:
        failed = _row("failed", "2026-11-20T09:00:00+00:00", execution_id="E-1", exit_code=1)
        middle = _row("failed", "2026-11-20T10:30:00+01:00", execution_id="E-1", exit_code=1)
        success = _row("success", "2026-11-20T10:00:00Z", execution_id="E-1", exit_code=0)
        rows = [success, middle, failed]
        assert max(r["created_at"] for r in rows) == middle["created_at"]
        assert latest_summary_row(rows) is success
        assert _evaluate(rows).p_success_clean == 1.0

    def test_revision_breaks_a_tie_at_the_same_instant(self) -> None:
        later = _row("success", "2026-11-20T10:00:00Z", exit_code=0, ledger_revision=2)
        earlier = _row("failed", "2026-11-20T10:00:00+00:00", exit_code=1, ledger_revision=1)
        assert latest_summary_row([later, earlier]) is later

    def test_full_tie_keeps_ledger_line_order(self) -> None:
        first = _row("failed", "2026-11-20T10:00:00Z", exit_code=1)
        second = _row("success", "2026-11-20T10:00:00Z", exit_code=0)
        assert latest_summary_row([first, second]) is second

    def test_missing_or_malformed_timestamp_sorts_earliest(self) -> None:
        dated = _row("success", "2026-11-20T10:00:00", exit_code=0)
        assert summary_row_order_key({"created_at": "not-a-date"}) < summary_row_order_key(dated)
        assert summary_row_order_key({}) < summary_row_order_key(dated)
        assert summary_row_order_key({"ledger_revision": "x"})[1] == 1
        assert latest_summary_row([]) is None


class TestRealFailureStillCounts:
    @pytest.mark.parametrize("resolved_status", ("halted_for_human", "approved"))
    def test_review_approval_does_not_turn_a_failed_execution_into_a_delivery(self, resolved_status: str) -> None:
        rows = [
            _row("failed", "2026-11-20T01:00:00Z", execution_id="E-1", exit_code=1),
            _row(resolved_status, "2026-11-20T02:00:00Z", execution_id="REV-1"),
        ]
        metrics = _evaluate(rows)
        assert metrics.p_success_clean == 0.0
        assert metrics.p_success_with_bugs == 0.0
        assert metrics.ev_with_bugs == -COST
        assert metrics.bug_ev_drag == 0.0

    def test_failed_execution_attempt_after_delivery_is_a_bug(self) -> None:
        rows = [
            _row("success", "2026-11-20T01:00:00Z", execution_id="E-1", exit_code=0),
            _row("failed", "2026-11-20T02:00:00Z", execution_id="E-2", exit_code=1, summary="3 tests failed"),
        ]
        metrics = _evaluate(rows)
        assert metrics.p_success_clean == 1.0
        assert metrics.p_success_with_bugs == 0.0
        assert metrics.bug_ev_drag == IMPACT

    def test_failed_execution_resolved_by_a_later_delivery_is_not_a_bug(self) -> None:
        rows = [
            _row("failed", "2026-11-20T01:00:00Z", execution_id="E-1", exit_code=1),
            _row("success", "2026-11-20T02:00:00Z", execution_id="E-2", exit_code=0),
        ]
        metrics = _evaluate(rows)
        assert metrics.p_success_with_bugs == 1.0
        assert metrics.bug_ev_drag == 0.0


class TestSupersedingRevision:
    def test_later_revision_of_the_same_execution_replaces_its_success(self) -> None:
        rows = [
            _row("success", "2026-11-20T01:00:00Z", execution_id="E-1", exit_code=0, ledger_revision=1),
            _row("failed", "2026-11-20T02:00:00Z", execution_id="E-1", exit_code=1, ledger_revision=2),
        ]
        metrics = _evaluate(rows)
        assert metrics.p_success_clean == 0.0
        assert metrics.bug_ev_drag == 0.0


class TestParseActualMetricsFinalRow:
    @pytest.mark.parametrize("resolved_status", ("halted_for_human", "approved"))
    def test_resolved_conflict_flow_reports_success(
        self, monkeypatch: pytest.MonkeyPatch, resolved_status: str
    ) -> None:
        predicted = PredictedMetrics(p_success=0.95, entropy=1.0, impact=IMPACT, cost=COST, learning_value=2.0, ev=46.0)

        def fake_subprocess_run(cmd: list[str], **_kwargs: object) -> SimpleNamespace:
            if "diff" in cmd:
                return SimpleNamespace(returncode=0, stdout="1 file changed, 10 insertions(+), 2 deletions(-)\n")
            return SimpleNamespace(returncode=0, stdout="")

        jsonl = "".join(json.dumps(row) + "\n" for row in _conflict_flow(resolved_status=resolved_status))
        monkeypatch.setattr(
            "sandbox_executor.calibration.actual_evidence.read_git_file", lambda *_args, **_kwargs: jsonl
        )
        monkeypatch.setattr(subprocess, "run", fake_subprocess_run)
        actual, _meta = parse_actual_metrics("E-1", PLAN, predicted)
        assert actual.p_success == 1.0
        assert actual.exit_code == 0
        assert actual.p_success_with_bugs == 1.0
        assert actual.bug_ev_drag == 0.0


class TestConvergedRecords:
    def test_converged_record_statuses(self) -> None:
        assert is_converged_record({"status": "approved"})
        assert is_converged_record({"status": "halted_for_human"})
        assert is_converged_record({"status": "success"})
        assert is_converged_record({"status": "decomposed", "integrated": True})
        assert not is_converged_record({"status": "failed"})
        assert not is_converged_record({"status": "sync_conflict"})


def _fixture_rows() -> list[dict[str, Any]]:
    from pathlib import Path

    fixture = Path(__file__).resolve().parent / "fixtures" / "plan_ev_calibration_rows.ndjson"
    return [json.loads(line) for line in fixture.read_text(encoding="utf-8").splitlines()]


def test_predicted_ev_line_without_correction_is_the_legacy_formula_line() -> None:
    from sandbox_executor.calibration_ev import format_dual_ev_derivation_lines

    pred = dict(_fixture_rows()[0]["predicted_metrics"])
    line = format_dual_ev_derivation_lines(pred, {}, {}, 0.3, 0.5)[0]
    assert line == "  $$EV_{\\text{pred}} = 0.85 \\times 65.0 + 0.5 \\times 3.0 - 0.3 \\times 3.80 - 10.00 = 45.61$$"


def test_predicted_ev_line_renders_the_calibration_correction_term() -> None:
    import statistics

    from sandbox_executor.calibration_ev import format_dual_ev_derivation_lines
    from sandbox_executor.plan_ev_calibration import ordered_calibration_residuals

    rows = _fixture_rows()
    correction = round(statistics.median(ordered_calibration_residuals(rows, 0.3, 0.5)[-20:]), 4)
    pred = dict(rows[0]["predicted_metrics"])
    pred["ev"], pred["ev_bias_correction"] = round(45.61 + correction, 4), correction
    line = format_dual_ev_derivation_lines(pred, {}, {}, 0.3, 0.5)[0]
    sign = "+" if correction > 0 else "-"
    assert line == (
        "  $$EV_{\\text{pred}} = 0.85 \\times 65.0 + 0.5 \\times 3.0 - 0.3 \\times 3.80 - 10.00 "
        f"{sign} {abs(correction):.2f}_{{\\text{{calibration}}}} = {pred['ev']:.2f}$$"
    )
