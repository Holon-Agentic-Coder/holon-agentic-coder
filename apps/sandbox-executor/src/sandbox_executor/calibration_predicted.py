from __future__ import annotations

import logging
import os
import re
from datetime import datetime
from typing import Any, NamedTuple

from sandbox_executor.calibration_ev import is_matching_record, parse_summary_records
from sandbox_executor.calibration_outcome import latest_summary_row, summary_row_order_key
from sandbox_executor.ledger import read_merged_text
from sandbox_executor.out_of_touch_set_evidence import CORRECTION_RECORDED_BY
from sandbox_executor.plan_paths import is_row_of_plan, plan_file_candidates, recorded_plan_file, split_plan_branch

logger = logging.getLogger(__name__)

PREDICTED_FIELDS = ("p_success", "entropy", "impact", "cost", "learning_value", "ev")
PLAN_METRIC_FIELDS = (
    "model",
    "p_success",
    "entropy",
    "impact",
    "cost",
    "learning_value",
    "ev",
    "ev_uncorrected",
    "ev_bias_correction",
    "ev_bias_rows",
)
MISMATCH_TOLERANCE = 0.01
OVERALL_HEADING = "## Overall Plan Metrics"
EXECUTIONS_JSONL_REL = os.path.join("holon-knowledge", "ledger", "executions.jsonl")

_METRIC_ROW = re.compile(r"\|\s*([a-zA-Z_0-9]+)\s*\|\s*([0-9\.\-]+)\s*\|")


class PlanEvMismatchError(RuntimeError):
    def __init__(self, plan_file: str, ledger_ev: float, plan_file_ev: float) -> None:
        self.plan_file = plan_file
        self.ledger_ev = ledger_ev
        self.plan_file_ev = plan_file_ev
        super().__init__(
            f"Predicted EV mismatch: plans.jsonl row ev={ledger_ev:g} vs plan file {plan_file} Overall Plan Metrics "
            f"ev={plan_file_ev:g}; calibration refused; append a plans correction row (ledger_revision >= 2) or "
            "correct the plan file so both carry one EV"
        )


class PredictedMismatch(NamedTuple):
    source: str
    field: str
    selected: float
    other: float


def plans_row_revision(row: dict[str, Any]) -> int:
    try:
        return int(row.get("ledger_revision") or 1)
    except (TypeError, ValueError):
        return 1


def _plan_row_rank(item: tuple[int, dict[str, Any]]) -> tuple[int, datetime, int]:
    index, row = item
    return plans_row_revision(row), summary_row_order_key(row)[0], index


def _newest_plan_row(
    rows: list[dict[str, Any]], plan_branch: str, *, skip_review_widening: bool
) -> dict[str, Any] | None:
    matching = [
        (index, row)
        for index, row in enumerate(rows)
        if is_row_of_plan(row, plan_branch)
        and not (skip_review_widening and row.get("correction_recorded_by") == CORRECTION_RECORDED_BY)
    ]
    if not matching:
        return None
    _, selected = max(matching, key=_plan_row_rank)
    return selected


def select_metrics_row(rows: list[dict[str, Any]], plan_branch: str) -> dict[str, Any] | None:
    return _newest_plan_row(rows, plan_branch, skip_review_widening=True)


def with_plan_metrics(current: dict[str, Any], metrics_row: dict[str, Any] | None) -> dict[str, Any]:
    if metrics_row is None or metrics_row is current:
        return current
    return {**current, **{field: metrics_row[field] for field in PLAN_METRIC_FIELDS if field in metrics_row}}


def select_plans_row(rows: list[dict[str, Any]], plan_branch: str) -> dict[str, Any] | None:
    current = _newest_plan_row(rows, plan_branch, skip_review_widening=False)
    if current is None:
        return None
    return with_plan_metrics(current, select_metrics_row(rows, plan_branch))


def metrics_from_row(source: dict[str, Any], strip_suffix: str = "") -> dict[str, float]:
    metrics: dict[str, float] = {}
    for name, value in source.items():
        field = name.removesuffix(strip_suffix) if strip_suffix else name
        if field not in PREDICTED_FIELDS or isinstance(value, bool):
            continue
        try:
            metrics[field] = float(value)
        except (TypeError, ValueError):
            continue
    return metrics


def overall_plan_metrics(content: str) -> dict[str, float]:
    rows: dict[str, str] = {}
    in_overall = False
    for line in content.splitlines():
        if line.startswith(OVERALL_HEADING):
            in_overall = True
        elif in_overall and line.startswith("## "):
            break
        elif in_overall and (match := _METRIC_ROW.search(line)):
            rows[match.group(1).strip()] = match.group(2).strip()
    return metrics_from_row(rows, strip_suffix="_pred")


def plan_file_overall_metrics(
    row: dict[str, Any], plan_branch: str, target_worktree: str
) -> tuple[str, dict[str, float]]:
    parent, plan_id = split_plan_branch(plan_branch)
    candidates = [recorded_plan_file(row.get("plan_file"), plan_branch), *plan_file_candidates(parent, plan_id)]
    for rel in dict.fromkeys(c for c in candidates if c):
        path = os.path.join(target_worktree, rel)
        if not os.path.exists(path):
            continue
        try:
            with open(path, encoding="utf-8") as f:
                return rel, overall_plan_metrics(f.read())
        except OSError:
            continue
    return "", {}


def execution_predicted_metrics(executions_path: str, execution_id: str, plan_branch: str) -> dict[str, float]:
    content = read_merged_text(executions_path) if execution_id else None
    if content is None:
        return {}
    records = parse_summary_records(content)
    carrying = [
        record
        for record in records
        if isinstance(record.get("predicted_metrics"), dict)
        and str(record.get("execution_id", "")) == execution_id
        and is_matching_record(record, execution_id, plan_branch)
    ]
    latest = latest_summary_row(carrying)
    return metrics_from_row(latest["predicted_metrics"]) if latest else {}


# why: advisory, only the plan file EV fails closed; calibration uses the selected plans row and only reads ledgers
def cross_check_predicted(
    selected: dict[str, Any], sources: list[tuple[str, dict[str, float]]]
) -> list[PredictedMismatch]:
    selected_metrics = metrics_from_row(selected)
    revision = plans_row_revision(selected)
    mismatches: list[PredictedMismatch] = []
    for label, other in sources:
        found = [
            PredictedMismatch(label, field, selected_metrics[field], other[field])
            for field in PREDICTED_FIELDS
            if field in selected_metrics
            and field in other
            and abs(selected_metrics[field] - other[field]) > MISMATCH_TOLERANCE
        ]
        if found:
            details = ", ".join(f"{m.field}={m.selected:g} vs {m.field}={m.other:g}" for m in found)
            logger.warning(
                "Plan %s: plans.jsonl row (ledger_revision %d) disagrees with %s: %s; calibration uses the plans.jsonl "
                "row; append a plans correction row (ledger_revision >= 2) to fix it",
                selected.get("plan_id", "?"),
                revision,
                label,
                details,
            )
        mismatches.extend(found)
    return mismatches


def plan_ev_mismatch(
    selected: dict[str, Any], plan_file: str, plan_metrics: dict[str, float]
) -> PlanEvMismatchError | None:
    ledger_ev = metrics_from_row(selected).get("ev")
    plan_file_ev = plan_metrics.get("ev")
    if ledger_ev is None or plan_file_ev is None or abs(ledger_ev - plan_file_ev) <= MISMATCH_TOLERANCE:
        return None
    return PlanEvMismatchError(plan_file, ledger_ev, plan_file_ev)


def cross_check_selected_row(
    selected: dict[str, Any], plan_branch: str, target_worktree: str, execution_id: str = ""
) -> list[PredictedMismatch]:
    ev_mismatch: PlanEvMismatchError | None = None
    mismatches: list[PredictedMismatch] = []
    try:
        plan_file, plan_metrics = plan_file_overall_metrics(selected, plan_branch, target_worktree)
        ev_mismatch = plan_ev_mismatch(selected, plan_file, plan_metrics)
        executions_path = os.path.join(target_worktree, EXECUTIONS_JSONL_REL)
        sources = [
            (
                f"plan file {plan_file} Overall Plan Metrics",
                {field: value for field, value in plan_metrics.items() if field != "ev"},
            ),
            (
                f"execution {execution_id} predicted_metrics",
                execution_predicted_metrics(executions_path, execution_id, plan_branch),
            ),
        ]
        mismatches = cross_check_predicted(selected, [(label, metrics) for label, metrics in sources if metrics])
    except Exception as e:
        logger.debug("Predicted-metric cross-check skipped: %s", e)
    # why: raised outside the try so the broad except above cannot turn the fail-closed EV check back into a warning
    if ev_mismatch is not None:
        raise ev_mismatch
    return mismatches
