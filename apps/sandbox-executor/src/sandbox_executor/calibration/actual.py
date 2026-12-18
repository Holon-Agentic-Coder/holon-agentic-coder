from __future__ import annotations

import dataclasses
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from sandbox_executor.calibration.actual_evidence import (
    ExecutionEvidence,
    gather_execution_evidence,
    parse_shortstat,
)
from sandbox_executor.calibration.physics import load_metrics_physics
from sandbox_executor.calibration.predicted import PredictedMetrics, metric_for_plan
from sandbox_executor.calibration_diff import parse_patch_numstat
from sandbox_executor.calibration_ev import DualEVMetrics, evaluate_dual_ev_outcomes
from sandbox_executor.calibration_outcome import is_converged_record, record_exit_code
from sandbox_executor.proportional_metric import (
    delivered_delta,
    metric_report_payload,
    proportional_impact,
    resolve_measured_after,
)


@dataclass
class ActualMetrics:
    p_success: float = 1.0
    entropy: float = 0.5
    impact: float = 50.0
    cost: float = 4.0
    learning_value: float = 3.0
    ev: float = 47.35
    duration_seconds: float | None = None
    tokens: int | None = None
    exit_code: int = 0
    # why: None means not measured, so a pass rate absent from the summary row is never reported as 0.0
    test_pass_rate: float | None = None
    files_changed: int = 0
    insertions: int = 0
    deletions: int = 0
    ev_clean: float = 0.0
    ev_with_bugs: float = 0.0
    p_success_clean: float = 0.0
    p_success_with_bugs: float = 0.0
    impact_clean: float = 0.0
    impact_with_bugs: float = 0.0
    bug_ev_drag: float = 0.0
    tool_call_failures: int | None = None
    tool_call_count: int | None = None

    def __post_init__(self) -> None:
        if self.ev != 0.0:
            self.ev_clean = self.ev_clean or self.ev
            self.p_success_clean = self.p_success_clean or self.p_success
            self.impact_clean = self.impact_clean or self.impact
        if self.bug_ev_drag == 0.0:
            self.ev_with_bugs = self.ev_with_bugs or self.ev_clean
            self.p_success_with_bugs = self.p_success_with_bugs or self.p_success_clean
            self.impact_with_bugs = self.impact_with_bugs or self.impact_clean

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)

    @classmethod
    def from_execution(
        cls,
        execution_id: str,
        plan_branch: str,
        predicted: PredictedMetrics,
        execution_branch: str = "",
        target_worktree: str = ".",
    ) -> tuple[ActualMetrics, dict[str, Any]]:
        evidence = gather_execution_evidence(execution_id, plan_branch, predicted, execution_branch, target_worktree)
        actual = cls()
        exec_meta: dict[str, Any] = {}
        for _metric, extract in ACTUAL_METRIC_EXTRACTORS:
            extract(actual, exec_meta, evidence)
        return actual, exec_meta


def _extract_run_outcome(actual: ActualMetrics, meta: dict[str, Any], evidence: ExecutionEvidence) -> None:
    record = evidence.best_record
    if record is None:
        return
    meta.update(record)
    # why: an integrated decomposed parent succeeded, yet its superseding row carries no exit_code
    converged = is_converged_record(record)
    actual.exit_code = 0 if converged else record_exit_code(record)
    actual.p_success = 1.0 if converged and actual.exit_code == 0 else 0.0


def _extract_duration(actual: ActualMetrics, _meta: dict[str, Any], evidence: ExecutionEvidence) -> None:
    if evidence.duration_seconds is not None:
        actual.duration_seconds = round(evidence.duration_seconds, 1)


def _extract_tokens(actual: ActualMetrics, _meta: dict[str, Any], evidence: ExecutionEvidence) -> None:
    actual.tokens = evidence.tokens


def _extract_tool_call_failures(actual: ActualMetrics, _meta: dict[str, Any], evidence: ExecutionEvidence) -> None:
    actual.tool_call_failures = evidence.tool_call_failures


def _extract_tool_call_count(actual: ActualMetrics, _meta: dict[str, Any], evidence: ExecutionEvidence) -> None:
    actual.tool_call_count = evidence.tool_call_count


def _extract_test_pass_rate(actual: ActualMetrics, _meta: dict[str, Any], evidence: ExecutionEvidence) -> None:
    raw_rate = (evidence.best_record or {}).get("test_pass_rate")
    if isinstance(raw_rate, int | float) and not isinstance(raw_rate, bool) and 0.0 <= float(raw_rate) <= 1.0:
        actual.test_pass_rate = float(raw_rate)


def _extract_patch_size(actual: ActualMetrics, meta: dict[str, Any], evidence: ExecutionEvidence) -> None:
    meta.update(evidence.patch_meta)
    actual.files_changed = 0
    actual.insertions = 0
    actual.deletions = 0
    # why: shortstat lists no paths, so its touch set becomes None (unscored) rather than empty
    meta["changed_paths"] = []
    text = evidence.numstat_stdout.strip()
    if not text:
        return
    if "\t" in text:
        meta["changed_paths"], actual.files_changed, actual.insertions, actual.deletions = parse_patch_numstat(text)
    else:
        meta["changed_paths"] = None
        actual.files_changed, actual.insertions, actual.deletions = parse_shortstat(text)


def _extract_value(actual: ActualMetrics, _meta: dict[str, Any], evidence: ExecutionEvidence) -> None:
    actual.impact = evidence.predicted.impact if actual.p_success > 0.5 else 0.0
    actual.learning_value = evidence.predicted.learning_value


def _extract_cost(actual: ActualMetrics, meta: dict[str, Any], evidence: ExecutionEvidence) -> None:
    if "cost" in meta:
        actual.cost = float(meta["cost"])
    elif "cost_actual" in meta:
        actual.cost = float(meta["cost_actual"])
    else:
        actual.cost = round(max(0.5, evidence.predicted.cost * (0.85 if actual.p_success == 1.0 else 1.1)), 2)


def _extract_entropy(actual: ActualMetrics, meta: dict[str, Any], evidence: ExecutionEvidence) -> None:
    if actual.files_changed == 0:
        ssa_obs = 0.0
    else:
        ssa_raw = actual.files_changed * 0.2 + (actual.insertions + actual.deletions) * 0.005
        ssa_obs = round(min(10.0, max(0.2, ssa_raw)), 2)
    irr_obs = 0.0
    cl_obs = 0.0
    ser_obs = 0.0
    nov_obs = 0.4
    u_weights = [0.30, 0.25, 0.20, 0.15, 0.10]
    actual.entropy = round(
        u_weights[0] * ssa_obs
        + u_weights[1] * irr_obs
        + u_weights[2] * cl_obs
        + u_weights[3] * ser_obs
        + u_weights[4] * nov_obs,
        2,
    )
    meta["ssa_obs"] = ssa_obs
    meta["summary_records"] = evidence.records


def _apply_dual_ev(actual: ActualMetrics, dual_ev: DualEVMetrics) -> None:
    actual.p_success_clean = dual_ev.p_success_clean
    actual.p_success_with_bugs = dual_ev.p_success_with_bugs
    actual.impact_clean = dual_ev.impact_clean
    actual.impact_with_bugs = dual_ev.impact_with_bugs
    actual.ev_clean = dual_ev.ev_clean
    actual.ev_with_bugs = dual_ev.ev_with_bugs
    actual.bug_ev_drag = dual_ev.bug_ev_drag

    actual.p_success = actual.p_success_clean
    actual.impact = actual.impact_clean
    actual.ev = actual.ev_clean


def _dual_ev_cost_effort(actual: ActualMetrics, target_worktree: str) -> float:
    lambda_p, mu_p = load_metrics_physics(target_worktree)
    return round(actual.cost + (lambda_p * actual.entropy) - (mu_p * actual.learning_value), 2)


def _proportional_scoring(meta: dict[str, Any], evidence: ExecutionEvidence) -> float | None:
    metric = metric_for_plan(evidence.plan_branch, evidence.target_worktree)
    if metric is None:
        return None
    # why: a failed execution delivered nothing, so only converged rows may carry the measured value
    measured = resolve_measured_after([record for record in evidence.records if is_converged_record(record)], metric)
    if measured is None and is_converged_record(evidence.best_record or {}):
        measured = metric.target_after
    after = measured if measured is not None else metric.before
    meta["metric"] = metric_report_payload(metric, after)
    return proportional_impact(delivered_delta(after, metric), metric.ev_per_unit)


def _extract_dual_ev(actual: ActualMetrics, meta: dict[str, Any], evidence: ExecutionEvidence) -> None:
    cost_effort = _dual_ev_cost_effort(actual, evidence.target_worktree)
    proportional = _proportional_scoring(meta, evidence)
    predicted_impact = proportional if proportional is not None else evidence.predicted.impact
    dual_ev = evaluate_dual_ev_outcomes(
        evidence.records, evidence.execution_id, evidence.plan_branch, predicted_impact, cost_effort
    )
    _apply_dual_ev(actual, dual_ev)


MetricExtractor = Callable[[ActualMetrics, dict[str, Any], ExecutionEvidence], None]

# why: patch metadata overrides the copied summary row, cost reads both, and dual EV reads cost and entropy last
# why: ACTUAL_METRIC_EXTRACTORS order is frozen by fixture tests, so proportional scoring lives inside dual_ev
ACTUAL_METRIC_EXTRACTORS: tuple[tuple[str, MetricExtractor], ...] = (
    ("run_outcome", _extract_run_outcome),
    ("duration", _extract_duration),
    ("tokens", _extract_tokens),
    ("tool_call_failures", _extract_tool_call_failures),
    ("tool_call_count", _extract_tool_call_count),
    ("test_pass_rate", _extract_test_pass_rate),
    ("patch_size", _extract_patch_size),
    ("value", _extract_value),
    ("cost", _extract_cost),
    ("entropy", _extract_entropy),
    ("dual_ev", _extract_dual_ev),
)


def parse_actual_metrics(
    execution_id: str,
    plan_branch: str,
    predicted: PredictedMetrics,
    execution_branch: str = "",
    target_worktree: str = ".",
) -> tuple[ActualMetrics, dict[str, Any]]:
    return ActualMetrics.from_execution(execution_id, plan_branch, predicted, execution_branch, target_worktree)
