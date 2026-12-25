from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.calibration.predicted import PredictedMetrics
from sandbox_executor.flow.review.plan_correction_facts import _plan_rows_of_both_branches
from sandbox_executor.ledger import read_merged_rows, validate_ledger_unique_ids
from sandbox_executor.out_of_touch_set_evidence import OutOfTouchSetRequest, WidenDecision, widened_plan_row
from sandbox_executor.plan_paths import is_row_of_plan, plan_file_for_branch

from tests.flow.helpers import _git
from tests.process_helpers import write_json_lines

INTENT = "I-1798065000-amend"
PLAN_ID = "P-1798065920-CLA-CF5.2"
PLAN_BRANCH = f"{INTENT}/{PLAN_ID}/_"
EXEC_BRANCH = f"{INTENT}/{PLAN_ID}/E-1798066000-CLA-CF5.2/_"
PLANS = "holon-knowledge/ledger/plans.jsonl"
FRAGMENT = f"holon-knowledge/ledger/pending/plans/{INTENT}.jsonl"
PLAN_FILE = plan_file_for_branch(PLAN_BRANCH)
PLANNED_EV = 10.9425
AMENDED_EV = 10.59
PLANNED_ROW = {
    "intent_branch": f"{INTENT}/_",
    "plan_id": PLAN_ID,
    "plan_file": PLAN_FILE,
    "created_at": "2026-12-24T00:00:00Z",
    "p_success": 0.75,
    "ev": PLANNED_EV,
    "touch_set": [{"path": "src/app.py"}],
}


def _write_plan_file(work: Path, ev: float) -> None:
    path = work / PLAN_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"## Overall Plan Metrics\n\n| metric | value |\n| --- | --- |\n| ev_pred | {ev} |\n", "utf-8")


def _append_row(work: Path, rel: str, row: dict[str, Any]) -> None:
    path = work / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(row) + "\n")


def _commit_and_push(work: Path, branch: str, message: str) -> None:
    _git(work, "add", "-A")
    _git(work, "commit", "-q", "-m", message)
    _git(work, "push", "-q", "origin", f"HEAD:refs/heads/{branch}")


def _review_widening(work: Path, path: str, created_at: str) -> dict[str, Any]:
    rows = _plan_rows_of_both_branches(str(work), EXEC_BRANCH, PLAN_BRANCH)
    request = OutOfTouchSetRequest((path,), ("R1-F1",), ((path, "R1-F1"),), ())
    decision = WidenDecision("widen", (path,), "proven")
    row = widened_plan_row(
        [row for row in rows if is_row_of_plan(row, PLAN_BRANCH)], None, decision, request, created_at
    )
    assert row is not None
    return row


def _amend_in_place(work: Path) -> None:
    _git(work, "checkout", "-q", PLAN_BRANCH)
    _write_plan_file(work, AMENDED_EV)
    # why: a branch written before plan rows were numbered across branches reuses the widening's revision.
    amended = {**PLANNED_ROW, "ledger_revision": 2, "ev": AMENDED_EV, "created_at": "2026-12-24T03:20:00Z"}
    _append_row(work, FRAGMENT, amended)
    _commit_and_push(work, PLAN_BRANCH, "plan: amend in place")
    _git(work, "checkout", "-q", EXEC_BRANCH)
    _git(work, "merge", "-q", "--no-edit", PLAN_BRANCH)


def _run_flow(tmp_path: Path, *, amended: bool) -> Path:
    origin, work = tmp_path / "origin.git", tmp_path / "work"
    _git(tmp_path, "init", "-q", "--bare", str(origin))
    _git(tmp_path, "init", "-q", "-b", PLAN_BRANCH, str(work))
    _git(work, "remote", "add", "origin", str(origin))
    write_json_lines(work / PLANS, [PLANNED_ROW])
    _write_plan_file(work, PLANNED_EV)
    _commit_and_push(work, PLAN_BRANCH, "plan: create")
    _git(work, "checkout", "-q", "-b", EXEC_BRANCH)
    _append_row(work, PLANS, _review_widening(work, "tests/test_app.py", "2026-12-24T00:20:00Z"))
    _commit_and_push(work, EXEC_BRANCH, "review: widen")
    if amended:
        _amend_in_place(work)
    _append_row(work, FRAGMENT, _review_widening(work, "docs/guide.md", "2026-12-24T04:49:00Z"))
    _commit_and_push(work, EXEC_BRANCH, "review: widen again")
    return work


def _plan_rows(work: Path) -> list[dict[str, Any]]:
    return [row for row in read_merged_rows(str(work / PLANS)) if is_row_of_plan(row, PLAN_BRANCH)]


@pytest.mark.parametrize(("amended", "ev", "row_count"), [(True, AMENDED_EV, 4), (False, PLANNED_EV, 3)])
def test_widening_amendment_widening_then_calibration_reads_the_current_metrics(
    tmp_path: Path, amended: bool, ev: float, row_count: int
) -> None:
    work = _run_flow(tmp_path, amended=amended)

    predicted, record = PredictedMetrics.from_plan(PLAN_BRANCH, str(work))

    assert predicted.ev == ev
    assert record["ledger_revision"] == 3
    assert record["touch_set"][-1] == {"path": "docs/guide.md"}
    assert len(_plan_rows(work)) == row_count
    validate_ledger_unique_ids(read_merged_rows(str(work / PLANS)))


def test_the_second_widening_records_the_amended_metrics(tmp_path: Path) -> None:
    work = _run_flow(tmp_path, amended=True)

    first_widening, amendment, second_widening = _plan_rows(work)[1:]

    assert (first_widening["ev"], amendment["ev"], second_widening["ev"]) == (PLANNED_EV, AMENDED_EV, AMENDED_EV)
    assert first_widening["ledger_revision"] == amendment["ledger_revision"] == 2
