from __future__ import annotations

import json
from dataclasses import asdict
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor import git_ref_helpers
from sandbox_executor.calibration.predicted import PredictedMetrics
from sandbox_executor.calibration_predicted import PREDICTED_FIELDS, execution_predicted_metrics, select_plans_row
from sandbox_executor.flow import git_refs
from sandbox_executor.flow.in_flight import read_plan_touch_set
from sandbox_executor.ledger import query_ledger, read_merged_rows, read_merged_text
from sandbox_executor.ledger.fragments import LEDGER_DIR_REL
from sandbox_executor.ledger.sourced_rows import SOURCE_IN_FLIGHT, query_sourced_rows
from sandbox_executor.plan_ev_calibration import usable_calibration_residuals
from sandbox_executor.touch_set import TouchSet

from tests.flow.helpers import OTHER_HEAD
from tests.process_helpers import write_json_lines
from tests.test_ledger_sourced_rows import (
    EXECUTIONS,
    OWN_PLAN_BRANCH,
    OWN_ROOT,
    PLANS,
    FakeGitTree,
    Row,
    action_row,
    build_three_source_ledgers,
    calibration_row,
    fragment_rel_path,
    plan_row,
)

SRC_DIR = Path(__file__).resolve().parents[1] / "src" / "sandbox_executor"
EV_LAMBDA, EV_MU = 0.3, 0.5
EXECUTION_ID = "E-102-own"
HEAD_ONLY_ACTION_IDS = {"A-head-only", "A-head-promotable", "A-calibration-head"}
HEAD_ONLY_REVISION, SELECTED_REVISION = 3, 2
SELECTED_PLAN_ROW = plan_row(SELECTED_REVISION)
SELECTED_METRICS = {name: SELECTED_PLAN_ROW[name] for name in PREDICTED_FIELDS}
IN_FLIGHT_READER_TOKENS = ("sourced_rows", "ledger_in_flight_rows", "read_in_flight_ledger_rows", "InFlightLedgerRows")
MODULES_ALLOWED_TO_READ_IN_FLIGHT_ROWS = {
    "ledger/sourced_rows.py",
    "flow/ledger_in_flight_rows.py",
    "cli/commands/ledger.py",
}
TRIPWIRED_READERS = (
    "sandbox_executor.ledger.sourced_rows.read_sourced_rows",
    "sandbox_executor.flow.ledger_in_flight_rows.read_in_flight_ledger_rows",
    "sandbox_executor.flow.in_flight.open_flow_pull_requests",
)


@pytest.fixture
def in_flight_readers_raise(monkeypatch: pytest.MonkeyPatch) -> None:
    def tripwire(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("calibration and admission must not read in-flight rows")

    for dotted_name in TRIPWIRED_READERS:
        monkeypatch.setattr(dotted_name, tripwire)


def test_the_query_shows_the_head_only_rows_that_calibration_must_ignore(tmp_path: Path) -> None:
    ledgers = build_three_source_ledgers(tmp_path)
    plans, executions = ledgers.in_flight(PLANS), ledgers.in_flight(EXECUTIONS)
    plan_rows = query_sourced_rows(ledgers.ledger_path(PLANS), plans.current_branch, plans.rows_by_branch)
    assert [(sourced.row["ledger_revision"], sourced.source, sourced.branch) for sourced in plan_rows][-1] == (
        HEAD_ONLY_REVISION,
        SOURCE_IN_FLIGHT,
        OTHER_HEAD,
    )
    calibrations = query_sourced_rows(
        ledgers.ledger_path(), executions.current_branch, executions.rows_by_branch, origin="calibration"
    )
    assert [sourced.row["action_id"] for sourced in calibrations if sourced.source == SOURCE_IN_FLIGHT] == [
        "A-calibration-head"
    ]


@pytest.mark.usefixtures("in_flight_readers_raise")
def test_calibration_ledger_reads_hold_no_head_only_row(tmp_path: Path) -> None:
    ledgers = build_three_source_ledgers(tmp_path)
    path = ledgers.ledger_path()
    merged_rows, queried_rows = read_merged_rows(path), query_ledger(path)
    assert merged_rows == queried_rows
    assert {row["action_id"] for row in merged_rows} == set(ledgers.expected_labels) - HEAD_ONLY_ACTION_IDS
    merged_text = read_merged_text(path) or ""
    assert not any(action_id in merged_text for action_id in HEAD_ONLY_ACTION_IDS)
    plans_path = ledgers.ledger_path(PLANS)
    merged_plan_rows = read_merged_rows(plans_path)
    assert [row["ledger_revision"] for row in merged_plan_rows] == [1, SELECTED_REVISION]
    assert query_ledger(plans_path) == merged_plan_rows
    assert read_merged_text(plans_path) == "".join(json.dumps(row) + "\n" for row in merged_plan_rows)


@pytest.mark.usefixtures("in_flight_readers_raise")
def test_calibration_selects_the_pending_plan_revision_not_the_head_only_one(tmp_path: Path) -> None:
    ledgers = build_three_source_ledgers(tmp_path)
    selected = select_plans_row(read_merged_rows(ledgers.ledger_path(PLANS)), OWN_PLAN_BRANCH)
    assert selected == SELECTED_PLAN_ROW
    predicted, record = PredictedMetrics.from_plan(OWN_PLAN_BRANCH, str(ledgers.worktree))
    assert (asdict(predicted), record) == (SELECTED_METRICS, SELECTED_PLAN_ROW)
    assert predicted.impact != plan_row(HEAD_ONLY_REVISION)["impact"]


@pytest.mark.usefixtures("in_flight_readers_raise")
def test_the_calibration_window_counts_only_canonical_and_pending_rows(tmp_path: Path) -> None:
    ledgers = build_three_source_ledgers(tmp_path)
    usable_on_checked_out_branch = [
        action_id
        for action_id, (source, _branch) in ledgers.expected_labels.items()
        if "calibration" in action_id and source != SOURCE_IN_FLIGHT
    ]
    residuals = usable_calibration_residuals(str(ledgers.worktree), EV_LAMBDA, EV_MU)
    assert len(residuals) == len(usable_on_checked_out_branch) == 2


def test_only_the_query_modules_name_the_in_flight_readers() -> None:
    naming_modules = {
        path.relative_to(SRC_DIR).as_posix()
        for path in SRC_DIR.rglob("*.py")
        if any(token in path.read_text(encoding="utf-8") for token in IN_FLIGHT_READER_TOKENS)
    }
    assert naming_modules == MODULES_ALLOWED_TO_READ_IN_FLIGHT_ROWS


FORMS = ("canonical", "pending", "split")
SUMMARY_ROW = {
    "entry_type": "summary",
    "execution_id": EXECUTION_ID,
    "plan_branch": OWN_PLAN_BRANCH,
    "status": "success",
    "created_at": "2026-12-01T00:02:00.000000Z",
    "predicted_metrics": SELECTED_METRICS,
}
LOGICAL_ROWS: dict[str, list[Row]] = {
    PLANS: [plan_row(1), SELECTED_PLAN_ROW],
    EXECUTIONS: [
        calibration_row("A-calibration-first", 1),
        SUMMARY_ROW,
        calibration_row("A-calibration-second", 3),
        action_row("A-plain-work", 4, outcome="failure"),
        calibration_row("A-calibration-third", 5),
    ],
}
READERS = (
    "predicted-from-plan",
    "selected-plans-row",
    "calibration-residuals",
    "execution-predicted-metrics",
    "query-all",
    "query-calibration-limit-2",
    "plan-touch-set",
)


def rows_by_form(rows: list[Row], form: str) -> tuple[list[Row], list[Row]]:
    middle = len(rows) // 2
    # why: the split form repeats one row in both files, as a ledger does between a promotion and the fragment trim
    return {"canonical": (rows, []), "pending": ([], rows), "split": (rows[:middle], rows[middle - 1 :])}[form]


def write_form(worktree: Path, form: str) -> FakeGitTree:
    plan_branch_tree: dict[str, str] = {}
    for ledger_name, rows in LOGICAL_ROWS.items():
        canonical_rows, pending_rows = rows_by_form(rows, form)
        files = {
            f"{LEDGER_DIR_REL}/{ledger_name}": canonical_rows,
            fragment_rel_path(ledger_name, OWN_ROOT): pending_rows,
        }
        for rel_path, file_rows in files.items():
            if file_rows:
                plan_branch_tree[rel_path] = write_json_lines(worktree / rel_path, file_rows)
    git = FakeGitTree()
    git.files_by_ref[f"refs/remotes/origin/{OWN_PLAN_BRANCH}"] = plan_branch_tree
    return git


def reader_answers(worktree: Path) -> dict[str, Any]:
    repo_dir = str(worktree)
    plans_path, executions_path = (str(worktree / LEDGER_DIR_REL / name) for name in (PLANS, EXECUTIONS))
    predicted, record = PredictedMetrics.from_plan(OWN_PLAN_BRANCH, repo_dir, execution_id=EXECUTION_ID)
    answers = (
        (asdict(predicted), record),
        select_plans_row(read_merged_rows(plans_path), OWN_PLAN_BRANCH),
        usable_calibration_residuals(repo_dir, EV_LAMBDA, EV_MU),
        execution_predicted_metrics(executions_path, EXECUTION_ID, OWN_PLAN_BRANCH),
        query_ledger(executions_path),
        query_ledger(executions_path, origin="calibration", limit=2),
        read_plan_touch_set(repo_dir, OWN_PLAN_BRANCH),
    )
    return dict(zip(READERS, answers, strict=True))


@pytest.fixture
def answers_by_form(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, in_flight_readers_raise: None
) -> dict[str, dict[str, Any]]:
    answers: dict[str, dict[str, Any]] = {}
    for form in FORMS:
        worktree = tmp_path / form
        fake_git = write_form(worktree, form)
        monkeypatch.setattr(git_refs, "run_git", fake_git)
        monkeypatch.setattr(git_ref_helpers, "run_git", fake_git)
        answers[form] = reader_answers(worktree)
    return answers


def test_the_three_forms_store_the_rows_in_different_files(tmp_path: Path) -> None:
    for form in FORMS:
        write_form(tmp_path / form, form)
    stored_files = {
        form: sorted(path.relative_to(tmp_path / form).as_posix() for path in (tmp_path / form).rglob("*.jsonl"))
        for form in FORMS
    }
    canonical_files = [f"{LEDGER_DIR_REL}/{name}" for name in (EXECUTIONS, PLANS)]
    pending_files = [fragment_rel_path(name, OWN_ROOT) for name in (EXECUTIONS, PLANS)]
    assert stored_files == {
        "canonical": canonical_files,
        "pending": pending_files,
        "split": sorted([*canonical_files, *pending_files]),
    }


@pytest.mark.parametrize("reader", READERS)
def test_a_reader_answers_the_same_for_canonical_pending_and_split_rows(
    answers_by_form: dict[str, dict[str, Any]], reader: str
) -> None:
    canonical, pending, split = (answers_by_form[form][reader] for form in FORMS)
    assert canonical
    assert pending == canonical
    assert split == canonical


def test_the_shared_answers_are_the_expected_ones(answers_by_form: dict[str, dict[str, Any]]) -> None:
    answers = answers_by_form["pending"]
    assert answers["predicted-from-plan"] == (SELECTED_METRICS, SELECTED_PLAN_ROW)
    assert answers["selected-plans-row"] == SELECTED_PLAN_ROW
    assert len(answers["calibration-residuals"]) == 3
    assert answers["execution-predicted-metrics"] == SELECTED_METRICS
    assert answers["query-all"] == LOGICAL_ROWS[EXECUTIONS]
    assert [row["action_id"] for row in answers["query-calibration-limit-2"]] == [
        "A-calibration-first",
        "A-calibration-second",
    ]
    assert answers["plan-touch-set"] == TouchSet.from_row(SELECTED_PLAN_ROW["touch_set"])
    assert answers["plan-touch-set"].entries
