from __future__ import annotations

import os
import re
from dataclasses import dataclass

from sandbox_executor.calibration_predicted import MISMATCH_TOLERANCE, OVERALL_HEADING, overall_plan_metrics
from sandbox_executor.ledger import read_merged_rows
from sandbox_executor.ledger.fragments import iter_fragment_files

EV_ROW = re.compile(r"^(\|\s*ev(?:_pred)?\s*\|)([^|]*)(\|.*)$")
IMPACT_ROW = re.compile(r"^(\|\s*impact(?:_pred)?\s*\|)([^|]*)(\|.*)$")


class PlanEvSyncError(RuntimeError):
    pass


@dataclass(frozen=True)
class PlanMetrics:
    p_success: float
    impact: float
    learning_value: float
    entropy: float
    cost: float


def rounded_plan_ev(metrics: PlanMetrics, ev_lambda: float, ev_mu: float) -> float:
    reward = metrics.p_success * metrics.impact + ev_mu * metrics.learning_value
    return round(reward - ev_lambda * metrics.entropy - metrics.cost, 4)


def _overall_section_bounds(lines: list[str]) -> tuple[int, int] | None:
    start = next((index for index, line in enumerate(lines) if line.startswith(OVERALL_HEADING)), None)
    if start is None:
        return None
    end = next((index for index in range(start + 1, len(lines)) if lines[index].startswith("## ")), len(lines))
    return start, end


def _ev_row_with_value(match: re.Match[str], text: str) -> str:
    cell = f" {text} "
    return f"{match.group(1)}{cell.ljust(len(match.group(2)))}{match.group(3)}"


def _aligned_ev_row(previous_row: str, text: str, label: str) -> str:
    widths = [len(cell) for cell in previous_row.split("|")[1:-1]]
    if len(widths) != 2:
        return f"| {label} | {text} |"
    return f"|{f' {label} '.ljust(widths[0])}|{f' {text} '.ljust(widths[1])}|"


def _synced_section(section: list[str], text: str, row_pattern: re.Pattern[str], label: str) -> list[str]:
    for index, line in enumerate(section):
        if match := row_pattern.match(line):
            if match.group(2).strip() == text:
                return section
            return [*section[:index], _ev_row_with_value(match, text), *section[index + 1 :]]
    table_rows = [index for index, line in enumerate(section) if line.startswith("|")]
    if not table_rows:
        return [*section, f"| {label} | {text} |"]
    insert_at = table_rows[-1] + 1
    return [*section[:insert_at], _aligned_ev_row(section[insert_at - 1], text, label), *section[insert_at:]]


def write_plan_ev(plan_md_path: str, ev: float, impact: float | None = None) -> bool:
    with open(plan_md_path, encoding="utf-8") as f:
        content = f.read()
    lines = content.split("\n")
    bounds = _overall_section_bounds(lines)
    if bounds is None:
        return False
    start, end = bounds
    section = _synced_section(lines[start + 1 : end], repr(float(ev)), EV_ROW, "ev_pred")
    if impact is not None:
        section = _synced_section(section, repr(float(impact)), IMPACT_ROW, "impact_pred")
    synced = [*lines[: start + 1], *section, *lines[end:]]
    if synced == lines:
        return False
    with open(plan_md_path, "w", encoding="utf-8") as f:
        f.write("\n".join(synced))
    return True


def _plans_row_ev(plans_ledger_path: str, plan_id: str, intent_branch: str) -> float | None:
    rows = [
        row
        for row in read_merged_rows(plans_ledger_path)
        if row.get("plan_id") == plan_id and row.get("intent_branch") == intent_branch
    ]
    try:
        return float(rows[-1]["ev"]) if rows else None
    except (KeyError, TypeError, ValueError):
        return None


def _plan_file_ev(plan_md_path: str) -> float | None:
    with open(plan_md_path, encoding="utf-8") as f:
        return overall_plan_metrics(f.read()).get("ev")


def check_plan_ev(plan_md_path: str, plans_ledger_path: str, plan_id: str, intent_branch: str) -> None:
    markdown_ev = _plan_file_ev(plan_md_path)
    ledger_ev = _plans_row_ev(plans_ledger_path, plan_id, intent_branch)
    if markdown_ev is None or ledger_ev is None or abs(markdown_ev - ledger_ev) > MISMATCH_TOLERANCE:
        raise PlanEvSyncError(
            f"Plan {plan_id}: predicted EV differs between plans.jsonl (ev={ledger_ev}) and {plan_md_path} "
            f"Overall Plan Metrics (ev_pred={markdown_ev}); the plan attempt is refused"
        )


def plans_ledger_files(plans_ledger_path: str) -> list[str]:
    return [plans_ledger_path, *iter_fragment_files(plans_ledger_path)]


def snapshot_files(paths: list[str]) -> dict[str, bytes | None]:
    snapshot: dict[str, bytes | None] = {}
    for path in paths:
        try:
            with open(path, "rb") as f:
                snapshot[path] = f.read()
        except FileNotFoundError:
            snapshot[path] = None
    return snapshot


def restore_files(snapshot: dict[str, bytes | None], current_paths: list[str]) -> None:
    for path in current_paths:
        if snapshot.get(path) is None and os.path.exists(path):
            os.remove(path)
    for path, data in snapshot.items():
        if data is not None:
            with open(path, "wb") as f:
                f.write(data)
