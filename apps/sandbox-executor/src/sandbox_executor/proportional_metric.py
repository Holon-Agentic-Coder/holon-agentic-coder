from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class ProportionalMetric:
    name: str
    before: float
    target_after: float
    after: float | None
    ev_per_unit: float


def _finite_number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
        return None
    return float(value)


def validate_metric_payload(metric: Any) -> list[str]:
    if not isinstance(metric, Mapping):
        return ["intent field 'metric' must be an object carrying name, before, target_after and ev_per_unit"]
    violations: list[str] = []
    name = metric.get("name")
    if not isinstance(name, str) or not name.strip():
        violations.append("intent field 'metric.name' must be a non-blank string naming the delivered metric")
    if _finite_number(metric.get("before")) is None:
        violations.append("intent field 'metric.before' must be a finite number")
    target_after = metric.get("target_after")
    # why: planner-side scoring plans the delta to target_after, so an after-only metric would plan at zero impact
    if target_after is None:
        violations.append("intent field 'metric' must carry a finite target_after for the planned metric delta")
    elif _finite_number(target_after) is None:
        violations.append("intent field 'metric.target_after' must be a finite number")
    if metric.get("after") is not None and _finite_number(metric.get("after")) is None:
        violations.append("intent field 'metric.after' must be a finite number")
    ev_per_unit = _finite_number(metric.get("ev_per_unit"))
    if ev_per_unit is None or ev_per_unit < 0:
        violations.append("intent field 'metric.ev_per_unit' must be a finite number at or above 0")
    return violations


def metric_from_payload(payload: Mapping[str, Any] | None) -> ProportionalMetric | None:
    if not payload:
        return None
    metric = payload.get("metric")
    if not isinstance(metric, Mapping):
        return None
    name = metric.get("name")
    before = _finite_number(metric.get("before"))
    ev_per_unit = _finite_number(metric.get("ev_per_unit"))
    target_after = _finite_number(metric.get("target_after"))
    after = _finite_number(metric.get("after"))
    if not isinstance(name, str) or before is None or ev_per_unit is None or ev_per_unit < 0:
        return None
    if target_after is not None:
        target = target_after
    elif after is not None:
        target = after
    else:
        return None
    return ProportionalMetric(name, before, target, after, ev_per_unit)


def planned_delta(metric: ProportionalMetric) -> float:
    delta = metric.target_after - metric.before
    return abs(delta)


def delivered_delta(after: float | None, metric: ProportionalMetric) -> float:
    if after is None:
        return 0.0
    if metric.target_after < metric.before:
        # why: over-delivery beyond the planned distance never counts, so an outsized 'after' cannot inflate impact
        return min(max(0.0, metric.before - after), metric.before - metric.target_after)
    return min(max(0.0, after - metric.before), metric.target_after - metric.before)


def proportional_impact(delta: float, ev_per_unit: float) -> float:
    impact = delta * ev_per_unit
    return round(impact, 2)


def proportional_plan_impact(payload: Mapping[str, Any] | None) -> float | None:
    metric = metric_from_payload(payload)
    if metric is None:
        return None
    return proportional_impact(planned_delta(metric), metric.ev_per_unit)


def metric_report_payload(metric: ProportionalMetric, after: float | None) -> dict[str, Any]:
    delta = delivered_delta(after, metric)
    return {
        "name": metric.name,
        "before": metric.before,
        "target_after": metric.target_after,
        "after": after,
        "delta": delta,
        "ev_per_unit": metric.ev_per_unit,
        "impact": proportional_impact(delta, metric.ev_per_unit),
    }


def _metric_value_in(row: Any, name: str) -> float | None:
    if not isinstance(row, Mapping):
        return None
    return _finite_number(row.get(name))


def resolve_measured_after(records: list[dict[str, Any]], metric: ProportionalMetric) -> float | None:
    # why: ledger rows can restate earlier fields, so the latest row carrying a measured value wins
    for record in reversed(records):
        candidates = (record, record.get("metric"), record.get("metrics"))
        for candidate in candidates:
            if (value := _metric_value_in(candidate, metric.name)) is not None:
                return value
    return None


def _number(value: Any) -> str:
    number = _finite_number(value)
    return f"{number:.2f}" if number is not None else "n/a"


def _code_span_text(value: object) -> str:
    # why: the name lands inside a markdown code span, so a backtick or newline in it would break the section
    text = "" if value is None else str(value)
    return text.replace("`", "").replace("\n", " ").strip() or "n/a"


def format_metric_section(payload: dict[str, Any]) -> list[str]:
    return [
        f"- **Metric name:** `{_code_span_text(payload.get('name'))}`",
        f"- **Before:** `{_number(payload.get('before'))}`",
        f"- **Target after:** `{_number(payload.get('target_after'))}`",
        f"- **After:** `{_number(payload.get('after'))}`",
        f"- **Delivered delta:** `{_number(payload.get('delta'))}`",
        f"- **EV per unit:** `{_number(payload.get('ev_per_unit'))}`",
        f"- **Proportional impact:** `{_number(payload.get('impact'))}`",
    ]
