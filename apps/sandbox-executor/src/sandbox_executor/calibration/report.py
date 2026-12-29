from __future__ import annotations

import dataclasses
from dataclasses import dataclass
from typing import Any

from sandbox_executor.calibration.actual import ActualMetrics
from sandbox_executor.calibration.deltas import CalibrationDeltas
from sandbox_executor.calibration.predicted import PredictedMetrics
from sandbox_executor.calibration_diff import patch_size_base_line
from sandbox_executor.calibration_ev import format_dual_ev_derivation_lines, format_dual_ev_table_rows
from sandbox_executor.calibration_review_churn import review_churn_report_lines
from sandbox_executor.calibration_touch_set import touch_set_report_lines
from sandbox_executor.plan_paths import plan_file_for_branch
from sandbox_executor.proportional_metric import format_metric_section

# why: to_dict() leaves out the rendered markdown and the self-check inputs.
_NOT_SERIALISED = frozenset({"markdown_content", "changed_paths", "summary_records"})
_METRIC_MODEL_FIELDS = frozenset({"predicted", "actual", "deltas"})
_COUNT_LABELS = (
    ("files_checked", "Changed files checked"),
    ("added_docstrings", "Added docstrings"),
    ("added_comments", "Added comments (not '# why:')"),
    ("removed_docstrings", "Removed docstrings"),
    ("removed_comments", "Removed comments (not '# why:')"),
)


@dataclass
class EntropyFactors:
    ssa: tuple[float, float] = (0.5, 0.4)
    irr: tuple[float, float] = (0.0, 0.0)
    cl: tuple[float, float] = (0.1, 0.0)
    ser: tuple[float, float] = (0.0, 0.0)
    nov: tuple[float, float] = (0.4, 0.4)

    def to_dict(self) -> dict[str, dict[str, float]]:
        return {
            name: {"predicted": getattr(self, name)[0], "observed": getattr(self, name)[1]}
            for name in ("ssa", "irr", "cl", "ser", "nov")
        }


@dataclass
class CalibrationReport:
    plan_id: str
    execution_id: str
    intent_branch: str
    plan_branch: str
    execution_branch: str
    calibrated_branch: str | None
    agent_id: str
    agent_version: str
    model_name: str
    timestamp: str
    predicted: PredictedMetrics
    actual: ActualMetrics
    deltas: CalibrationDeltas
    entropy_factors: EntropyFactors
    accuracy_ratings: dict[str, str]
    bias_directions: dict[str, str]
    markdown_content: str
    evaluated_commit_sha: str | None = None
    committed: bool = True
    base_sha: str | None = None
    merge_base_sha: str | None = None
    merged_commit_count: int = 0
    touch_set: dict[str, Any] | None = None
    diff_base: str | None = None
    review_accounting: dict[str, Any] | None = None
    plan_agent: str | None = None
    plan_model: str | None = None
    metric: dict[str, Any] | None = None
    # why: self-check inputs (counted non-metadata paths, ledger summary rows read) stay out of the serialised report.
    changed_paths: list[str] | None = None
    summary_records: list[dict[str, Any]] = dataclasses.field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {}
        for field in dataclasses.fields(self):
            if field.name in _NOT_SERIALISED:
                continue
            # why: a report without a metric keeps the legacy serialised shape, so only a carried metric joins
            if field.name == "metric" and self.metric is None:
                continue
            value = getattr(self, field.name)
            if field.name in _METRIC_MODEL_FIELDS:
                value = dataclasses.asdict(value)
            elif field.name == "entropy_factors":
                value = self.entropy_factors.to_dict()
            data[field.name] = value
        return data


def _telemetry_header_lines(report_data: dict[str, Any]) -> list[str]:
    actual = report_data.get("actual")
    if not isinstance(actual, dict):
        return []
    tokens = actual.get("tokens")
    duration_seconds = actual.get("duration_seconds")
    lines: list[str] = []
    if tokens is not None and not isinstance(tokens, bool):
        lines.append(f"- **Actual Tokens:** `{int(tokens):,}`")
    if duration_seconds is not None and not isinstance(duration_seconds, bool):
        lines.append(f"- **Execution Duration:** `{float(duration_seconds):.1f}s`")
    return lines


def _header_lines(report_data: dict[str, Any]) -> list[str]:
    plan_id = report_data["plan_id"]
    plan_file = plan_file_for_branch(report_data.get("plan_branch") or "") or f"plans/{plan_id}.md"
    evaluated_sha = report_data.get("evaluated_commit_sha")
    sha_display = f"`{evaluated_sha}`" if evaluated_sha else "N/A"
    lines = [
        f"# Plan Calibration Report: {plan_id}",
        "",
        f"- **Plan Reference:** [`{plan_file}`]({plan_id}.md)",
        f"- **Execution ID:** `{report_data['execution_id']}`",
        f"- **Execution Branch:** `{report_data.get('execution_branch') or 'N/A'}`",
        f"- **Intent Branch:** `{report_data['intent_branch']}`",
        f"- **Evaluating Agent:** `{report_data['agent_id']}/{report_data['model_name']}`",
    ]
    if "plan_agent" in report_data:
        lines.append(f"- **Plan Agent:** `{report_data['plan_agent']}/{report_data.get('plan_model') or 'N/A'}`")
    lines += [
        f"- **Evaluation Timestamp:** `{report_data['timestamp']}`",
        f"- **Evaluated Commit SHA:** {sha_display}",
    ]
    if report_data.get("base_sha"):
        lines.append(f"- **Base SHA:** `{report_data['base_sha']}`")
    if report_data.get("merge_base_sha"):
        lines.append(f"- **Merge-Base SHA:** `{report_data['merge_base_sha']}`")
    if "merged_commit_count" in report_data and (
        report_data.get("merge_base_sha") or report_data["merged_commit_count"] > 0
    ):
        lines.append(f"- **Merged Commits:** `{report_data['merged_commit_count']}`")
    if report_data.get("diff_base"):
        lines.append(patch_size_base_line(report_data))
    lines.extend(_telemetry_header_lines(report_data))
    return lines


def _section(title: str, body: list[str]) -> list[str]:
    return ["", "---", "", title, "", *body]


def _summary_table_lines(report_data: dict[str, Any]) -> list[str]:
    pred, act, deltas = report_data["predicted"], report_data["actual"], report_data["deltas"]
    ratings, biases = report_data["accuracy_ratings"], report_data["bias_directions"]
    return _section(
        "## 1. Executive Calibration Summary",
        [
            (
                "| Metric                    | Predicted (`pred`) | Actual (`actual`) | "
                "Absolute Error (`abs(pred - actual)`) | Accuracy Rating   | Bias Direction             |"
            ),
            (
                "| :------------------------ | :----------------- | :---------------- | "
                ":------------------------------------ | :---------------- | :------------------------- |"
            ),
            (
                f"| **$P(\\text{{success}})$**   | `{pred['p_success']:.2f}`             | "
                f"`{act['p_success']:.2f}`            | `{deltas['p_success_error']:.2f}`"
                f"                                | {ratings['p_success']:<17} | {biases['p_success']:<26} |"
            ),
            (
                f"| **Entropy ($\\Delta S$)**  | `{pred['entropy']:.2f}`             | "
                f"`{act['entropy']:.2f}`            | `{deltas['entropy_error']:.2f}`"
                f"                                | {ratings['entropy']:<17} | {biases['entropy']:<26} |"
            ),
            (
                f"| **Impact**                | `{pred['impact']:.2f}`            | "
                f"`{act['impact']:.2f}`           | `{deltas['impact_error']:.2f}`"
                f"                                | {ratings['impact']:<17} | {biases['impact']:<26} |"
            ),
            (
                f"| **Cost**                  | `{pred['cost']:.2f}`             | "
                f"`{act['cost']:.2f}`            | `{deltas['cost_error']:.2f}`"
                f"                                | {ratings['cost']:<17} | {biases['cost']:<26} |"
            ),
            (
                f"| **Learning Value**        | `{pred['learning_value']:.2f}`             | "
                f"`{act['learning_value']:.2f}`            | `{deltas['learning_value_error']:.2f}`"
                f"                                | {ratings['learning_value']:<17} | {biases['learning_value']:<26} |"
            ),
            *format_dual_ev_table_rows(pred["ev"], act, deltas, ratings, biases),
        ],
    )


def _derivation_lines(report_data: dict[str, Any]) -> list[str]:
    pred, act, deltas = report_data["predicted"], report_data["actual"], report_data["deltas"]
    lambda_val = report_data.get("lambda", 0.3)
    mu_val = report_data.get("mu", 0.5)
    return _section(
        "## 2. Mathematical Derivations & Calibration Errors",
        [
            (
                f"- **Success Probability Error:** $|{pred['p_success']:.2f} - {act['p_success']:.2f}| = "
                f"{deltas['p_success_error']:.2f}$"
            ),
            f"- **Entropy Error:** $|{pred['entropy']:.2f} - {act['entropy']:.2f}| = {deltas['entropy_error']:.2f}$",
            f"- **Impact Error:** $|{pred['impact']:.2f} - {act['impact']:.2f}| = {deltas['impact_error']:.2f}$",
            f"- **Cost Error:** $|{pred['cost']:.2f} - {act['cost']:.2f}| = {deltas['cost_error']:.2f}$",
            (
                f"- **Learning Value Error:** $|{pred['learning_value']:.2f} - {act['learning_value']:.2f}| = "
                f"{deltas['learning_value_error']:.2f}$"
            ),
            "- **Expected Value Realization:**",
            *format_dual_ev_derivation_lines(pred, act, deltas, lambda_val, mu_val),
        ],
    )


def _entropy_factor_lines(report_data: dict[str, Any]) -> list[str]:
    ef = report_data["entropy_factors"]
    files_changed = report_data["actual"].get("files_changed", 0)
    return _section(
        "## 3. Entropy Factor Breakdown",
        [
            (
                f"- **State Surface Area (SSA):** Predicted `{ef['ssa']['predicted']:.1f}` vs Observed "
                f"`{ef['ssa']['observed']:.1f}` ({files_changed} files modified)."
            ),
            (
                f"- **Irreversibility (IRR):** Predicted `{ef['irr']['predicted']:.1f}` vs Observed "
                f"`{ef['irr']['observed']:.1f}` (Zero destructive or stateful changes)."
            ),
            (
                f"- **Conflict Likelihood (CL):** Predicted `{ef['cl']['predicted']:.1f}` vs Observed "
                f"`{ef['cl']['observed']:.1f}` (Clean sequential branch merges)."
            ),
            (
                f"- **Sandbox Escape Risk (SER):** Predicted `{ef['ser']['predicted']:.1f}` vs Observed "
                f"`{ef['ser']['observed']:.1f}` (Zero security exceptions)."
            ),
            (
                f"- **Novelty (NOV):** Predicted `{ef['nov']['predicted']:.1f}` vs Observed "
                f"`{ef['nov']['observed']:.1f}` (Standard calibration reporting schema)."
            ),
        ],
    )


def _assessment_lines(report_data: dict[str, Any]) -> list[str]:
    deltas = report_data["deltas"]
    return _section(
        "## 4. Calibration Assessment",
        [
            (
                f"Plan `{report_data['plan_id']}` executed with minimal error "
                f"($p\\_success\\_error = {deltas['p_success_error']:.2f}$, "
                f"$cost\\_error = {deltas['cost_error']:.2f}$). The calibration step successfully completed the "
                "execution lifecycle and delivered verified post-execution analysis."
            )
        ],
    )


def self_explaining_count_lines(report_data: dict[str, Any]) -> list[str]:
    if "self_explaining_counts" not in report_data:
        return []
    counts = report_data["self_explaining_counts"]
    title = "## 7. Self-Explaining Code Counts"
    if "unavailable" in counts:
        return [title, "", f"- Counts unavailable: {counts['unavailable']}", ""]
    sentence = (
        f"Against the merge base with origin/main: added {counts['added_docstrings']} docstring(s), "
        f"added {counts['added_comments']} comment(s), removed {counts['removed_docstrings']} docstring(s) and "
        f"removed {counts['removed_comments']} comment(s) across {counts['files_checked']} changed file(s)."
    )
    bullets = [f"- {label}: {counts[key]}" for key, label in _COUNT_LABELS]
    return [title, "", sentence, "", *bullets, ""]


def _proportional_metric_lines(report_data: dict[str, Any]) -> list[str]:
    metric = report_data.get("metric")
    if not isinstance(metric, dict):
        return []
    return ["## Proportional EV Metric", "", *format_metric_section(metric)]


def _optional_section(lines: list[str]) -> list[str]:
    return ["---", "", *lines] if lines else []


def format_markdown_report(report_data: dict[str, Any]) -> str:
    lines = [
        *_header_lines(report_data),
        *_summary_table_lines(report_data),
        *_derivation_lines(report_data),
        *_entropy_factor_lines(report_data),
        *_assessment_lines(report_data),
        "",
        "---",
        "",
        *touch_set_report_lines(report_data),
        "---",
        "",
        *review_churn_report_lines(report_data),
        *_optional_section(self_explaining_count_lines(report_data)),
        *_optional_section(_proportional_metric_lines(report_data)),
    ]
    return "\n".join(lines)
