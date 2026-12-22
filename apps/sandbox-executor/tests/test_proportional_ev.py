from __future__ import annotations

import json
import subprocess
from dataclasses import asdict
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.calibration import (
    ActualMetrics,
    EntropyFactors,
    PredictedMetrics,
    compute_calibration_deltas,
    format_markdown_report,
    generate_calibration,
    parse_actual_metrics,
    record_calibration_action,
)
from sandbox_executor.calibration_predicted import overall_plan_metrics
from sandbox_executor.calibration_record import calibration_action_row
from sandbox_executor.entrypoint.planner_helpers import PlanContext, build_plan_entry
from sandbox_executor.harness_reference_patterns import sample_reference
from sandbox_executor.intent_assumption_rules import default_assumptions_fields
from sandbox_executor.intent_payload_rules import check_intent_payload
from sandbox_executor.plan_ev_sync import PlanMetrics, rounded_plan_ev, write_plan_ev
from sandbox_executor.proportional_metric import (
    ProportionalMetric,
    delivered_delta,
    format_metric_section,
    metric_from_payload,
    planned_delta,
    proportional_impact,
    proportional_plan_impact,
    resolve_measured_after,
)

from tests.calibrate_scenarios import run_sync_git
from tests.test_calibration_evaluating_agent import EXEC_BRANCH, build_planned_repo
from tests.test_calibration_evaluating_agent import PLAN_METRICS as PLANNED_REPO_METRICS
from tests.test_planner import VALID_PLAN

COVERAGE_METRIC = {
    "name": "coverage",
    "before": 100.0,
    "target_after": 40.0,
    "ev_per_unit": 2.0,
}


def _clean_payload(**extra: Any) -> dict[str, Any]:
    return {
        **default_assumptions_fields(),
        "goal": "Raise coverage from 100 to 40 failing tests.",
        "description": "One metric delta is delivered.",
        "rationale": "Fixed per-PR scales reward splitting.",
        "scope": ["apps/sandbox-executor/src/sandbox_executor/proportional_metric.py"],
        "acceptance_criteria": ["Validation refuses a malformed metric."],
        **extra,
    }


def test_valid_metric_payload_passes_validation() -> None:
    findings = check_intent_payload(_clean_payload(metric=dict(COVERAGE_METRIC)))
    assert findings.violations == []


def test_null_metric_behaves_like_an_absent_metric() -> None:
    without = check_intent_payload(_clean_payload())
    with_null = check_intent_payload(_clean_payload(metric=None))
    assert with_null.violations == without.violations
    assert metric_from_payload({"metric": None}) is None


@pytest.mark.parametrize(
    "metric",
    [
        "coverage",
        {"before": 100.0, "target_after": 40.0, "ev_per_unit": 2.0},
        {"name": "  ", "before": 100.0, "target_after": 40.0, "ev_per_unit": 2.0},
        {"name": "coverage", "target_after": 40.0, "ev_per_unit": 2.0},
        {"name": "coverage", "before": 100.0, "ev_per_unit": 2.0},
        {"name": "coverage", "before": 100.0, "ev_per_unit": -1.0},
        {"name": "coverage", "before": True, "target_after": 40.0, "ev_per_unit": 2.0},
        {"name": "coverage", "before": float("inf"), "target_after": 40.0, "ev_per_unit": 2.0},
        {"name": "coverage", "before": 100.0, "target_after": float("nan"), "ev_per_unit": 2.0},
        {"name": "coverage", "before": 100.0, "target_after": "40", "ev_per_unit": 2.0},
        {"name": "coverage", "before": 100.0, "target_after": 40.0, "ev_per_unit": 2.0, "after": float("inf")},
        {"name": "coverage", "before": 100.0, "ev_per_unit": 2.0, "after": 55.0},
    ],
)
def test_malformed_metric_payloads_are_refused(metric: Any) -> None:
    findings = check_intent_payload(_clean_payload(metric=metric))
    assert findings.refused
    assert any("metric" in violation for violation in findings.violations)


def test_control_plane_label_in_metric_name_is_refused() -> None:
    metric = {**COVERAGE_METRIC, "name": sample_reference("task id")}
    findings = check_intent_payload(_clean_payload(metric=metric))
    assert any("control-plane" in violation for violation in findings.violations)


def _make_ctx(repo_dir: Path) -> PlanContext:
    plan_md_rel = "plans/I-1-metric/P-1-test.md"
    return PlanContext(
        repo_dir=str(repo_dir),
        intent_branch="I-1-metric/_",
        intent_branch_prefix="I-1-metric",
        plan_id="P-1-test",
        plan_branch="I-1-metric/P-1-test/_",
        plan_seq=1700000000,
        agent_name="pi-agent",
        model_name="test-model",
        safe_model="test-model",
        entropy_budget=10.0,
        plan_md_rel=plan_md_rel,
        plan_md_path=str(repo_dir / plan_md_rel),
    )


PLAN_METRICS = {"p_success": 0.9, "entropy": 3.0, "impact": 50.0, "cost": 3.0, "learning_value": 3.0}


def test_build_plan_entry_scores_the_planned_metric_delta(tmp_path: Path) -> None:
    entry, ev = build_plan_entry(
        _make_ctx(tmp_path), "1.0.0", PLAN_METRICS, _clean_payload(metric=dict(COVERAGE_METRIC))
    )
    assert entry["impact"] == 120.0
    assert entry["ev_bias_correction"] == 0.0
    assert entry["ev_bias_rows"] == 0
    assert ev == rounded_plan_ev(PlanMetrics(0.9, 120.0, 3.0, 3.0, 3.0), 0.3, 0.5)


def test_build_plan_entry_keeps_legacy_shape_without_metric(tmp_path: Path) -> None:
    legacy_entry, _ev = build_plan_entry(_make_ctx(tmp_path), "1.0.0", PLAN_METRICS)
    metric_entry, _metric_ev = build_plan_entry(
        _make_ctx(tmp_path), "1.0.0", PLAN_METRICS, _clean_payload(metric=dict(COVERAGE_METRIC))
    )
    assert legacy_entry["impact"] == 50.0
    assert list(metric_entry) == list(legacy_entry)


def test_metric_from_payload_reads_both_directions() -> None:
    decreasing = metric_from_payload({"metric": COVERAGE_METRIC})
    assert decreasing is not None and planned_delta(decreasing) == 60.0
    assert delivered_delta(55.0, decreasing) == 45.0
    increasing = metric_from_payload(
        {"metric": {"name": "speed", "before": 10.0, "target_after": 30.0, "ev_per_unit": 1.0}}
    )
    assert increasing is not None and planned_delta(increasing) == 20.0
    assert delivered_delta(15.0, increasing) == 5.0
    assert delivered_delta(None, increasing) == 0.0


def test_resolve_measured_after_prefers_the_latest_carried_value() -> None:
    metric = metric_from_payload({"metric": COVERAGE_METRIC})
    assert metric is not None
    records = [{"coverage": 70.0}, {"other": 1}, {"metric": {"coverage": 55.0}}]
    assert resolve_measured_after(records, metric) == 55.0
    assert resolve_measured_after([{"other": 1}], metric) is None


def _metric_worktree(tmp_path: Path, *, with_metric: bool = True) -> str:
    ledger = tmp_path / "holon-knowledge" / "ledger"
    ledger.mkdir(parents=True)
    (ledger / "plans.jsonl").write_text(
        json.dumps({"plan_id": "P-1", "intent_branch": "I-metric/_"}) + "\n", encoding="utf-8"
    )
    intent_row = {"branch": "I-metric/_", "intent_id": "I-metric"}
    if with_metric:
        intent_row["metric"] = dict(COVERAGE_METRIC)
    (ledger / "intents.jsonl").write_text(json.dumps(intent_row) + "\n", encoding="utf-8")
    return str(tmp_path)


def _completed_process(returncode: int = 0, stdout: str = "") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout, stderr="")


def _numstat_or_shortstat(stdout: str):
    def fake(cmd, **_kwargs):
        if isinstance(cmd, list) and "diff" in cmd:
            return _completed_process(0, stdout)
        return _completed_process(1)

    return fake


def _actual_with_rows(monkeypatch, tmp_path: Path, rows: list[dict]) -> tuple[ActualMetrics, dict[str, Any]]:
    jsonl = "".join(json.dumps(row) + "\n" for row in rows)
    monkeypatch.setattr(
        "sandbox_executor.calibration.actual_evidence.read_git_file",
        lambda _ref, rel, _repo=".": jsonl if "executions.jsonl" in rel else None,
    )
    monkeypatch.setattr(subprocess, "run", _numstat_or_shortstat("1 file changed, 2 insertions(+)\n"))
    return parse_actual_metrics(
        "E-1", "I-metric/P-1/_", PredictedMetrics(), "exec-sha", target_worktree=_metric_worktree(tmp_path)
    )


SUMMARY_ROW = {"execution_id": "E-1", "plan_branch": "I-metric/P-1/_", "status": "success", "exit_code": 0}


def test_converged_execution_with_measured_after_scores_the_measured_delta(monkeypatch, tmp_path: Path) -> None:
    actual, meta = _actual_with_rows(monkeypatch, tmp_path, [{**SUMMARY_ROW, "coverage": 55.0}])
    assert actual.impact == 90.0
    assert meta["metric"]["after"] == 55.0
    assert meta["metric"]["delta"] == 45.0
    assert meta["metric"]["impact"] == 90.0


def test_converged_execution_defaults_to_target_after(monkeypatch, tmp_path: Path) -> None:
    actual, meta = _actual_with_rows(monkeypatch, tmp_path, [dict(SUMMARY_ROW)])
    assert actual.impact == 120.0
    assert meta["metric"]["after"] == 40.0
    assert meta["metric"]["delta"] == 60.0


def test_failed_execution_scores_a_zero_delta(monkeypatch, tmp_path: Path) -> None:
    failed = {**SUMMARY_ROW, "status": "failure", "exit_code": 1}
    actual, meta = _actual_with_rows(monkeypatch, tmp_path, [failed])
    assert actual.impact == 0.0
    assert meta["metric"]["delta"] == 0.0


def test_failed_execution_carrying_a_metric_value_still_scores_a_zero_delta(monkeypatch, tmp_path: Path) -> None:
    failed = {**SUMMARY_ROW, "status": "failure", "exit_code": 1, "coverage": 55.0}
    actual, meta = _actual_with_rows(monkeypatch, tmp_path, [failed])
    assert actual.impact == 0.0
    assert meta["metric"]["after"] == 100.0
    assert meta["metric"]["delta"] == 0.0
    assert meta["metric"]["impact"] == 0.0


def test_metric_free_execution_keeps_the_copied_predicted_impact(monkeypatch, tmp_path: Path) -> None:
    _metric_worktree(tmp_path, with_metric=False)
    jsonl = json.dumps(SUMMARY_ROW) + "\n"
    monkeypatch.setattr(
        "sandbox_executor.calibration.actual_evidence.read_git_file",
        lambda _ref, rel, _repo=".": jsonl if "executions.jsonl" in rel else None,
    )
    monkeypatch.setattr(subprocess, "run", _numstat_or_shortstat("1 file changed, 2 insertions(+)\n"))
    actual, meta = parse_actual_metrics(
        "E-1", "I-metric/P-1/_", PredictedMetrics(), "exec-sha", target_worktree=str(tmp_path)
    )
    assert "metric" not in meta
    assert actual.impact == PredictedMetrics().impact


def _report_data(**extra: Any) -> dict[str, Any]:
    predicted = PredictedMetrics(p_success=0.9, entropy=2.0, impact=50.0, cost=5.0, learning_value=3.0, ev=35.0)
    actual = ActualMetrics(p_success=1.0, entropy=1.5, impact=50.0, cost=4.0, learning_value=3.0, ev=46.0)
    deltas, ratings, biases = compute_calibration_deltas(predicted, actual)
    return {
        "plan_id": "P-1",
        "execution_id": "E-1",
        "intent_branch": "I-1",
        "plan_branch": "I-1/P-1/_",
        "execution_branch": "I-1/P-1/E-1/_",
        "agent_id": "agent",
        "model_name": "model",
        "timestamp": "2026-01-01T00:00:00.000Z",
        "predicted": asdict(predicted),
        "actual": asdict(actual),
        "deltas": asdict(deltas),
        "entropy_factors": EntropyFactors().to_dict(),
        "accuracy_ratings": ratings,
        "bias_directions": biases,
        "lambda": 0.3,
        "mu": 0.5,
        **extra,
    }


def test_metric_free_report_omits_the_section_and_metric_report_appends_it() -> None:
    without = format_markdown_report(_report_data())
    with_metric = format_markdown_report(
        _report_data(
            metric={
                "name": "coverage",
                "before": 100.0,
                "target_after": 40.0,
                "after": 40.0,
                "delta": 60.0,
                "ev_per_unit": 2.0,
                "impact": 120.0,
            }
        )
    )
    assert "Proportional EV Metric" not in without
    assert with_metric.startswith(without)
    assert "## Proportional EV Metric" in with_metric
    assert "- **Metric name:** `coverage`" in with_metric
    assert "- **Proportional impact:** `120.00`" in with_metric


def test_legacy_act_cal_row_keys_are_unchanged_and_metric_appends() -> None:
    data = {"plan_id": "P-1", "plan_branch": "I-1/P-1/_", "agent_id": "agent", "model_name": "model"}
    legacy = calibration_action_row(data, "plans/I-1/P-1_cal.md", "success", None)
    metric = calibration_action_row({**data, "metric": dict(COVERAGE_METRIC)}, "plans/I-1/P-1_cal.md", "success", None)
    assert "metric" not in legacy
    assert list(metric)[:-1] == list(legacy)
    assert metric["metric"] == COVERAGE_METRIC


def test_splitting_one_metric_into_three_prs_sums_to_the_whole() -> None:
    whole = ProportionalMetric("coverage", 100.0, 40.0, 40.0, 2.0)
    whole_impact = proportional_impact(delivered_delta(40.0, whole), whole.ev_per_unit)
    parts = [
        ProportionalMetric("coverage", 100.0, 80.0, 80.0, 2.0),
        ProportionalMetric("coverage", 80.0, 60.0, 60.0, 2.0),
        ProportionalMetric("coverage", 60.0, 40.0, 40.0, 2.0),
    ]
    part_impacts = [proportional_impact(delivered_delta(part.after, part), part.ev_per_unit) for part in parts]
    assert sum(part_impacts) == pytest.approx(whole_impact, abs=0.01)

    whole_ev = rounded_plan_ev(PlanMetrics(1.0, whole_impact, 3.0, 3.0, 3.0), 0.3, 0.5)
    part_evs = [rounded_plan_ev(PlanMetrics(1.0, impact, 1.0, 1.0, 1.0), 0.3, 0.5) for impact in part_impacts]
    assert sum(part_evs) == pytest.approx(whole_ev, abs=0.01)


def test_format_metric_section_never_emits_an_unescaped_name() -> None:
    lines = format_metric_section({"name": "co`verage\nrate", "before": 100.0})
    assert lines[0] == "- **Metric name:** `coverage rate`"


PLAN_WITHOUT_IMPACT_ROW = VALID_PLAN.replace("| impact_pred         | 10.0  |\n", "", 1)


def _plan_file(tmp_path: Path, content: str) -> str:
    plan = tmp_path / "plan.md"
    plan.write_text(content, encoding="utf-8")
    return str(plan)


def test_write_plan_ev_rewrites_an_existing_impact_row(tmp_path: Path) -> None:
    path = _plan_file(tmp_path, VALID_PLAN)

    assert write_plan_ev(path, 7.0, proportional_plan_impact({"metric": dict(COVERAGE_METRIC)})) is True

    content = Path(path).read_text(encoding="utf-8")
    metrics = overall_plan_metrics(content)
    assert metrics["impact"] == 120.0
    assert metrics["ev"] == 7.0
    assert content.count("impact_pred") == 1


def test_write_plan_ev_inserts_a_missing_impact_row_after_the_last_table_row(tmp_path: Path) -> None:
    path = _plan_file(tmp_path, PLAN_WITHOUT_IMPACT_ROW)

    assert write_plan_ev(path, 7.0, 120.0) is True

    content = Path(path).read_text(encoding="utf-8")
    lines = content.splitlines()
    inserted = next(index for index, line in enumerate(lines) if "impact_pred" in line)
    assert lines[inserted - 1].startswith("| ev_pred")
    assert content.count("impact_pred") == 1
    assert overall_plan_metrics(content)["impact"] == 120.0


def test_write_plan_ev_without_an_impact_argument_keeps_the_legacy_table(tmp_path: Path) -> None:
    path = _plan_file(tmp_path, VALID_PLAN)

    assert write_plan_ev(path, 7.0) is True

    content = Path(path).read_text(encoding="utf-8")
    assert overall_plan_metrics(content)["impact"] == 10.0


def test_generate_calibration_carries_the_metric_into_the_act_cal_row(tmp_path: Path) -> None:
    repo = build_planned_repo(tmp_path / "work", PLANNED_REPO_METRICS["ev"], PLANNED_REPO_METRICS["ev"])
    intent_rel = "holon-knowledge/ledger/intents.jsonl"
    (repo / intent_rel).write_text(
        json.dumps({"branch": "I-1-cal/_", "intent_id": "I-1-cal", "metric": dict(COVERAGE_METRIC)}) + "\n",
        encoding="utf-8",
    )
    run_sync_git(repo, "add", "--", intent_rel)
    run_sync_git(repo, "commit", "-qm", "intent metric")

    report = generate_calibration(EXEC_BRANCH, target_worktree=str(repo))

    assert report.metric == {
        "name": "coverage",
        "before": 100.0,
        "target_after": 40.0,
        "after": 40.0,
        "delta": 60.0,
        "ev_per_unit": 2.0,
        "impact": 120.0,
    }
    assert report.to_dict()["metric"] == report.metric
    record = record_calibration_action(report, str(repo), "plans/I-1-cal/P-2_calibration.md")
    assert record is not None
    assert record["metric"] == report.metric
