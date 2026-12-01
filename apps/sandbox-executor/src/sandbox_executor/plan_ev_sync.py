from __future__ import annotations

import json
import re

from sandbox_executor.calibration_predicted import OVERALL_HEADING, overall_plan_metrics
from sandbox_executor.ledger import read_merged_rows

EV_DECIMALS = 4
EV_ROW_NAME = "ev_pred"
MISSING_VALUE = "missing"

_TABLE_ROW = re.compile(r"^(?P<indent>\s*)\|(?P<name>[^|]*)\|(?P<value>[^|]*)\|(?P<rest>.*)$")
_METRIC_NAME = re.compile(r"[a-zA-Z_0-9]+")
_NUMBER = re.compile(r"[0-9.\-]+")


def round_ev(ev: float) -> float:
    # why: adding zero turns the negative zero that rounding a tiny negative EV leaves into plain zero
    return round(ev, EV_DECIMALS) + 0.0


def ev_text(ev: float) -> str:
    return json.dumps(ev)


def _overall_section(lines: list[str]) -> range:
    start = next((index for index, line in enumerate(lines) if line.startswith(OVERALL_HEADING)), None)
    if start is None:
        return range(0)
    following = range(start + 1, len(lines))
    end = next(
        (i for i in following if lines[i].startswith("## ") and not lines[i].startswith(OVERALL_HEADING)), len(lines)
    )
    return range(start + 1, end)


def _is_metric_row(row: re.Match[str]) -> bool:
    return bool(_METRIC_NAME.fullmatch(row["name"].strip()) and _NUMBER.fullmatch(row["value"].strip()))


def _last_metric_row_of_first_table(table_rows: dict[int, re.Match[str]]) -> int | None:
    metric_rows = [index for index, row in table_rows.items() if _is_metric_row(row)]
    if not metric_rows:
        return None
    table_end = metric_rows[0]
    while table_end + 1 in table_rows:
        table_end += 1
    return max(index for index in metric_rows if index <= table_end)


def _cell(text: str, width: int) -> str:
    return f" {text} ".ljust(width)


def _with_ev(row: re.Match[str], text: str) -> str:
    if row["value"].strip() == text:
        return row.string
    return f"{row['indent']}|{row['name']}|{_cell(text, len(row['value']))}|{row['rest']}"


def _row_after(last_metric_row: re.Match[str], text: str) -> str:
    name_cell = _cell(EV_ROW_NAME, len(last_metric_row["name"]))
    return f"{last_metric_row['indent']}|{name_cell}|{_cell(text, len(last_metric_row['value']))}|"


def overall_ev_written(content: str, ev: float) -> str:
    text = ev_text(ev)
    lines = content.split("\n")
    table_rows = {index: row for index in _overall_section(lines) if (row := _TABLE_ROW.match(lines[index]))}
    ev_rows = {index: row for index, row in table_rows.items() if row["name"].strip() == EV_ROW_NAME}
    for index, row in ev_rows.items():
        lines[index] = _with_ev(row, text)
    last_metric_row = _last_metric_row_of_first_table(table_rows)
    if not ev_rows and last_metric_row is not None:
        lines.insert(last_metric_row + 1, _row_after(table_rows[last_metric_row], text))
    return "\n".join(lines)


def write_overall_ev(plan_md_path: str, ev: float) -> None:
    with open(plan_md_path, encoding="utf-8", newline="") as plan_file:
        content = plan_file.read()
    written = overall_ev_written(content, ev)
    if written != content:
        with open(plan_md_path, "w", encoding="utf-8", newline="") as plan_file:
            plan_file.write(written)


def _plans_row_ev(plans_ledger_path: str, plan_id: str) -> float | None:
    rows = [row for row in read_merged_rows(plans_ledger_path) if row.get("plan_id") == plan_id]
    ev = rows[-1].get("ev") if rows else None
    return ev if isinstance(ev, int | float) and not isinstance(ev, bool) else None


def _plan_file_ev(plan_md_path: str) -> float | None:
    with open(plan_md_path, encoding="utf-8") as plan_file:
        return overall_plan_metrics(plan_file.read()).get("ev")


def ev_disagreement(
    plan_md_path: str, expected_ev: float, plans_ledger_path: str | None = None, plan_id: str | None = None
) -> str | None:
    reread = {f"plan file {EV_ROW_NAME}": _plan_file_ev(plan_md_path)}
    if plans_ledger_path and plan_id:
        reread["plans row ev"] = _plans_row_ev(plans_ledger_path, plan_id)
    if all(value is not None and value == expected_ev for value in reread.values()):
        return None
    seen = ", ".join(f"{label}={MISSING_VALUE if value is None else ev_text(value)}" for label, value in reread.items())
    return (
        f"predicted EV disagreement for plan file {plan_md_path}: expected ev={ev_text(expected_ev)}, re-read {seen}; "
        "the planner writes one EV to the plan file and the plans row, so the attempt stops"
    )
