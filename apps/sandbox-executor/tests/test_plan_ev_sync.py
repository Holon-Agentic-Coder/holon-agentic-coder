from __future__ import annotations

import json
import math
import os
import pathlib
import unittest
from collections.abc import Callable, Iterator

import pytest
from sandbox_executor.calibration_predicted import overall_plan_metrics
from sandbox_executor.entrypoint import planner
from sandbox_executor.ledger import atomic_ledger_append, read_merged_rows
from sandbox_executor.plan_ev_sync import (
    EV_DECIMALS,
    ev_disagreement,
    ev_text,
    overall_ev_written,
    round_ev,
    write_overall_ev,
)

from tests.test_planner import VALID_PLAN, _PlannerHarness, write_file

AGENT_EV_ROW = "| ev_pred             | 6.0   |"
COMPUTED_EV = 7.0
COMPUTED_EV_ROW = "| ev_pred             | 7.0   |"
LAST_INPUT_ROW = "| learning_value_pred | 0.5   |"
PLAN_WITHOUT_EV_ROW = VALID_PLAN.replace(AGENT_EV_ROW + "\n", "", 1)
PLAN_WITH_STEP_EV_ROW = VALID_PLAN.replace(
    "| entropy_pred   | 1.0   |", "| entropy_pred   | 1.0   |\n| ev_pred        | 4.2   |", 1
)
PLAN_WITH_UNROUNDED_EV = VALID_PLAN.replace(
    "| p_success_pred      | 0.8   |", "| p_success_pred      | 0.777 |", 1
).replace("| impact_pred         | 10.0  |", "| impact_pred         | 13.33 |", 1)
UNROUNDED_EV = 0.777 * 13.33 + 0.5 * 0.5 - 0.3 * 2.5 - 0.5
PLAN_ID = "P-1796094326-PI-GEM"


def written_plan(tmp_path: pathlib.Path, content: str) -> pathlib.Path:
    plan_file = tmp_path / "plan.md"
    plan_file.write_bytes(content.encode("utf-8"))
    return plan_file


def plans_ledger(tmp_path: pathlib.Path, *rows: dict) -> str:
    ledger = tmp_path / "holon-knowledge" / "ledger" / "plans.jsonl"
    ledger.parent.mkdir(parents=True, exist_ok=True)
    ledger.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    return str(ledger)


class _EvHarness(_PlannerHarness):
    def plan_row(self) -> dict:
        return self.ledger_lines("plans.jsonl")[0]

    def committed_plan(self) -> str:
        return (pathlib.Path(self.repo_dir) / self.plan_row()["plan_file"]).read_text(encoding="utf-8")


@pytest.fixture
def planner_run() -> Iterator[Callable[[str], _EvHarness]]:
    harnesses: list[_EvHarness] = []

    def run(plan_text: str, converge_side_effect: Callable[..., None] | None = None) -> _EvHarness:
        harness = _EvHarness(unittest.TestCase(), [write_file(plan_text)])
        harness.converge_side_effect = converge_side_effect
        harnesses.append(harness)
        return harness.run()

    yield run
    for harness in harnesses:
        harness.cleanup()


def test_ev_is_rounded_once_to_the_named_precision() -> None:
    assert EV_DECIMALS == 4
    assert round_ev(7.123456) == 7.1235
    assert round_ev(UNROUNDED_EV) == 9.3574
    assert round_ev(round_ev(UNROUNDED_EV)) == round_ev(UNROUNDED_EV)


def test_a_tiny_negative_ev_rounds_to_plain_zero() -> None:
    rounded = round_ev(-0.00001)

    assert rounded == 0.0
    assert math.copysign(1.0, rounded) == 1.0
    assert ev_text(rounded) == "0.0"


@pytest.mark.parametrize(("ev", "text"), [(7.0, "7.0"), (39.7, "39.7"), (-3.25, "-3.25"), (0.0001, "0.0001")])
def test_ev_text_is_the_json_number_text(ev: float, text: str) -> None:
    assert ev_text(ev) == text
    assert json.loads(json.dumps({"ev": ev}))["ev"] == float(ev_text(ev))


def test_an_agent_ev_differing_from_the_computed_ev_is_replaced() -> None:
    written = overall_ev_written(VALID_PLAN, COMPUTED_EV)

    assert written == VALID_PLAN.replace(AGENT_EV_ROW, COMPUTED_EV_ROW, 1)
    assert overall_plan_metrics(written)["ev"] == COMPUTED_EV


def test_a_row_already_showing_the_ev_leaves_the_file_byte_identical(tmp_path: pathlib.Path) -> None:
    unaligned = VALID_PLAN.replace(AGENT_EV_ROW, "|ev_pred|7.0|", 1).replace("\n", "\r\n")
    plan_file = written_plan(tmp_path, unaligned)
    os.utime(plan_file, ns=(1_000_000_000, 1_000_000_000))

    write_overall_ev(str(plan_file), COMPUTED_EV)

    assert plan_file.read_bytes() == unaligned.encode("utf-8")
    assert plan_file.stat().st_mtime_ns == 1_000_000_000


def test_a_changed_ev_is_written_to_the_plan_file(tmp_path: pathlib.Path) -> None:
    plan_file = written_plan(tmp_path, VALID_PLAN)

    write_overall_ev(str(plan_file), COMPUTED_EV)

    assert plan_file.read_bytes() == VALID_PLAN.replace(AGENT_EV_ROW, COMPUTED_EV_ROW, 1).encode("utf-8")


def test_an_ev_wider_than_the_cell_grows_the_cell() -> None:
    written = overall_ev_written(VALID_PLAN, -12.3457)

    assert "| ev_pred             | -12.3457 |" in written
    assert overall_plan_metrics(written)["ev"] == -12.3457


def test_a_missing_ev_row_is_inserted_at_the_end_of_the_overall_table() -> None:
    written = overall_ev_written(PLAN_WITHOUT_EV_ROW, COMPUTED_EV)

    assert AGENT_EV_ROW not in PLAN_WITHOUT_EV_ROW
    assert written == PLAN_WITHOUT_EV_ROW.replace(LAST_INPUT_ROW, f"{LAST_INPUT_ROW}\n{COMPUTED_EV_ROW}", 1)
    assert written == VALID_PLAN.replace(AGENT_EV_ROW, COMPUTED_EV_ROW, 1)


def test_a_non_numeric_ev_row_is_replaced_not_duplicated() -> None:
    written = overall_ev_written(VALID_PLAN.replace(AGENT_EV_ROW, "| ev_pred             | TBD   |", 1), COMPUTED_EV)

    assert written == VALID_PLAN.replace(AGENT_EV_ROW, COMPUTED_EV_ROW, 1)


def test_ev_rows_of_step_tables_after_the_overall_section_are_unchanged() -> None:
    written = overall_ev_written(PLAN_WITH_STEP_EV_ROW, COMPUTED_EV)

    assert written == PLAN_WITH_STEP_EV_ROW.replace(AGENT_EV_ROW, COMPUTED_EV_ROW, 1)
    assert "| ev_pred        | 4.2   |" in written


def test_a_step_table_before_the_overall_section_gains_no_ev_row() -> None:
    step_first = PLAN_WITHOUT_EV_ROW.replace(
        "## Overall Plan Metrics",
        f"## Step 0: Survey\n\n| metric | value |\n| --- | --- |\n{LAST_INPUT_ROW}\n\n## Overall Plan Metrics",
        1,
    )

    written = overall_ev_written(step_first, COMPUTED_EV)

    assert written.count(COMPUTED_EV_ROW) == 1
    assert written.index(COMPUTED_EV_ROW) > written.index("## Overall Plan Metrics")
    assert written.index(COMPUTED_EV_ROW) < written.index("### Strategy Rationale")


def test_a_plan_without_an_overall_section_is_left_alone() -> None:
    no_section = VALID_PLAN.replace("## Overall Plan Metrics", "## Metrics", 1)

    assert overall_ev_written(no_section, COMPUTED_EV) == no_section


@pytest.mark.parametrize("ev", [-3.25, -0.0001, 0.0, round_ev(-0.00001), 7.0, 39.7, 9.3574])
@pytest.mark.parametrize("plan_text", [VALID_PLAN, PLAN_WITHOUT_EV_ROW])
def test_written_ev_round_trips_through_the_stage_5_reader(plan_text: str, ev: float) -> None:
    assert overall_plan_metrics(overall_ev_written(plan_text, ev))["ev"] == ev


def test_planner_commits_one_ev_when_the_agent_wrote_another(planner_run: Callable[..., _EvHarness]) -> None:
    harness = planner_run(VALID_PLAN)

    assert harness.exit_code == 0, harness.stderr
    assert harness.committed()
    committed_plan = harness.committed_plan()
    assert committed_plan == VALID_PLAN.replace(AGENT_EV_ROW, COMPUTED_EV_ROW, 1)
    assert overall_plan_metrics(committed_plan)["ev"] == harness.plan_row()["ev"] == COMPUTED_EV


def test_planner_adds_the_ev_row_a_plan_lacks(planner_run: Callable[..., _EvHarness]) -> None:
    harness = planner_run(PLAN_WITHOUT_EV_ROW)

    assert harness.exit_code == 0, harness.stderr
    assert harness.committed()
    assert COMPUTED_EV_ROW in harness.committed_plan()
    assert overall_plan_metrics(harness.committed_plan())["ev"] == harness.plan_row()["ev"] == COMPUTED_EV


def test_plans_row_ev_is_the_rounded_formula_result(planner_run: Callable[..., _EvHarness]) -> None:
    harness = planner_run(PLAN_WITH_UNROUNDED_EV)

    assert harness.exit_code == 0, harness.stderr
    row = harness.plan_row()
    assert row["ev"] == round_ev(UNROUNDED_EV) == 9.3574
    assert row["ev"] != UNROUNDED_EV
    assert "| ev_pred             | 9.3574 |" in harness.committed_plan()
    assert overall_plan_metrics(harness.committed_plan())["ev"] == row["ev"]


def test_planner_stops_when_the_formatter_changes_the_written_ev(planner_run: Callable[..., _EvHarness]) -> None:
    def ev_changing_formatter(files: list[str], repo_dir: str) -> None:
        plan_file = pathlib.Path(repo_dir) / files[0]
        formatted = plan_file.read_text(encoding="utf-8")
        assert COMPUTED_EV_ROW in formatted
        plan_file.write_text(formatted.replace(COMPUTED_EV_ROW, "| ev_pred             | 6.5   |", 1), encoding="utf-8")

    harness = planner_run(VALID_PLAN, ev_changing_formatter)

    assert harness.exit_code == 1
    assert "expected ev=7.0" in harness.stderr
    assert "plan file ev_pred=6.5" in harness.stderr
    assert not harness.committed()
    assert harness.ledger_lines("plans.jsonl") == []


def test_planner_stops_when_the_appended_row_disagrees_with_the_plan_file(
    planner_run: Callable[..., _EvHarness], monkeypatch: pytest.MonkeyPatch
) -> None:
    def later_row_with_another_ev(ledger_path: str, **_keys: str) -> None:
        appended = read_merged_rows(ledger_path)[-1]
        with atomic_ledger_append(ledger_path) as ledger:
            ledger.write(json.dumps({**appended, "ev": 6.25, "ledger_revision": 2}) + "\n")

    monkeypatch.setattr(planner, "validate_ledger_file_unique_ids", later_row_with_another_ev)
    harness = planner_run(VALID_PLAN)

    assert harness.exit_code == 1
    assert "expected ev=7.0" in harness.stderr
    assert "plan file ev_pred=7.0" in harness.stderr
    assert "plans row ev=6.25" in harness.stderr
    assert not harness.committed()


def test_check_reports_nothing_when_plan_file_and_plans_row_agree(tmp_path: pathlib.Path) -> None:
    plan_file = written_plan(tmp_path, overall_ev_written(VALID_PLAN, COMPUTED_EV))
    ledger = plans_ledger(tmp_path, {"plan_id": PLAN_ID, "ev": 6.0}, {"plan_id": PLAN_ID, "ev": COMPUTED_EV})

    assert ev_disagreement(str(plan_file), COMPUTED_EV) is None
    assert ev_disagreement(str(plan_file), COMPUTED_EV, ledger, PLAN_ID) is None


def test_check_names_both_values_when_the_plans_row_differs(tmp_path: pathlib.Path) -> None:
    plan_file = written_plan(tmp_path, overall_ev_written(VALID_PLAN, COMPUTED_EV))
    ledger = plans_ledger(tmp_path, {"plan_id": PLAN_ID, "ev": COMPUTED_EV}, {"plan_id": PLAN_ID, "ev": 7.0001})

    message = ev_disagreement(str(plan_file), COMPUTED_EV, ledger, PLAN_ID)

    assert message is not None
    assert "expected ev=7.0," in message
    assert "plan file ev_pred=7.0," in message
    assert "plans row ev=7.0001" in message
    assert str(plan_file) in message


def test_check_reports_a_plan_file_differing_from_the_expected_ev(tmp_path: pathlib.Path) -> None:
    plan_file = written_plan(tmp_path, VALID_PLAN)

    message = ev_disagreement(str(plan_file), COMPUTED_EV)

    assert message is not None
    assert "expected ev=7.0," in message
    assert "plan file ev_pred=6.0" in message
    assert "plans row ev=" not in message


@pytest.mark.parametrize(
    "rows",
    [
        [],
        [{"plan_id": "P-1796094326-OTHER", "ev": COMPUTED_EV}],
        [{"plan_id": PLAN_ID}],
        [{"plan_id": PLAN_ID, "ev": None}],
        [{"plan_id": PLAN_ID, "ev": "7.0"}],
    ],
)
def test_check_reports_a_missing_plans_row_ev(tmp_path: pathlib.Path, rows: list[dict]) -> None:
    plan_file = written_plan(tmp_path, overall_ev_written(VALID_PLAN, COMPUTED_EV))

    message = ev_disagreement(str(plan_file), COMPUTED_EV, plans_ledger(tmp_path, *rows), PLAN_ID)

    assert message is not None
    assert "plans row ev=missing" in message


@pytest.mark.parametrize(
    "plan_text", [PLAN_WITHOUT_EV_ROW, VALID_PLAN.replace("## Overall Plan Metrics", "## Metrics")]
)
def test_check_reports_a_missing_plan_file_ev(tmp_path: pathlib.Path, plan_text: str) -> None:
    plan_file = written_plan(tmp_path, plan_text)
    ledger = plans_ledger(tmp_path, {"plan_id": PLAN_ID, "ev": COMPUTED_EV})

    message = ev_disagreement(str(plan_file), COMPUTED_EV, ledger, PLAN_ID)

    assert message is not None
    assert "plan file ev_pred=missing" in message
    assert "plans row ev=7.0" in message
