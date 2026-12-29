from __future__ import annotations

import json
import pathlib
from collections.abc import Iterator

import pytest
from sandbox_executor.calibration_predicted import overall_plan_metrics
from sandbox_executor.entrypoint import planner
from sandbox_executor.plan_attempt import PLAN_FAILURE_DETAIL_REL
from sandbox_executor.plan_ev_sync import (
    PlanEvSyncError,
    PlanMetrics,
    check_plan_ev,
    rounded_plan_ev,
    write_plan_ev,
)

from tests.test_planner import VALID_PLAN, _PlannerHarness, write_file

PLAN_ID = "P-1-CLA-CO5.5"
INTENT_BRANCH = "I-1-ev/_"
COMPUTED_EV = 7.0
PLAN_WITHOUT_EV_ROW = VALID_PLAN.replace("| ev_pred             | 6.0   |\n", "", 1)
PLAN_WITH_MATCHING_EV = VALID_PLAN.replace("| ev_pred             | 6.0   |", "| ev_pred             | 7.0   |", 1)


def write_plan(tmp_path: pathlib.Path, content: str) -> pathlib.Path:
    path = tmp_path / "plans" / "I-1-ev" / f"{PLAN_ID}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def write_plans_row(tmp_path: pathlib.Path, ev: float) -> pathlib.Path:
    path = tmp_path / "holon-knowledge" / "ledger" / "plans.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"plan_id": PLAN_ID, "intent_branch": INTENT_BRANCH, "ev": ev}) + "\n", encoding="utf-8")
    return path


def test_the_ev_is_computed_once_and_rounded_once() -> None:
    metrics = PlanMetrics(p_success=0.8, impact=10.0, learning_value=0.5, entropy=2.5, cost=0.5)
    assert rounded_plan_ev(metrics, ev_lambda=0.3, ev_mu=0.5) == COMPUTED_EV
    third = PlanMetrics(p_success=1 / 3, impact=1.0, learning_value=0.0, entropy=0.0, cost=0.0)
    assert rounded_plan_ev(third, ev_lambda=0.3, ev_mu=0.5) == 0.3333


@pytest.mark.parametrize("ev", [7.0, 43.9, -2.125])
def test_the_markdown_value_uses_the_plans_row_number_form(tmp_path: pathlib.Path, ev: float) -> None:
    plan = write_plan(tmp_path, VALID_PLAN)

    write_plan_ev(str(plan), ev)

    content = plan.read_text(encoding="utf-8")
    assert f"| {json.dumps(ev)} " in content
    assert overall_plan_metrics(content).get("ev") == ev


def test_an_agent_written_ev_that_differs_is_rewritten_to_the_computed_value(tmp_path: pathlib.Path) -> None:
    plan = write_plan(tmp_path, VALID_PLAN)

    assert write_plan_ev(str(plan), COMPUTED_EV) is True

    content = plan.read_text(encoding="utf-8")
    assert overall_plan_metrics(content).get("ev") == COMPUTED_EV
    assert "| ev_pred             | 7.0   |" in content
    assert content == PLAN_WITH_MATCHING_EV


def test_a_plan_without_an_ev_row_gets_one_in_the_overall_table(tmp_path: pathlib.Path) -> None:
    plan = write_plan(tmp_path, PLAN_WITHOUT_EV_ROW)

    assert write_plan_ev(str(plan), COMPUTED_EV) is True

    content = plan.read_text(encoding="utf-8")
    assert overall_plan_metrics(content).get("ev") == COMPUTED_EV
    assert "| learning_value_pred | 0.5   |\n| ev_pred             | 7.0   |\n\n### Strategy Rationale" in content
    assert content.count("ev_pred") == 1


def test_an_agent_written_bare_ev_row_is_rewritten_in_place(tmp_path: pathlib.Path) -> None:
    bare_ev_plan = VALID_PLAN.replace("| ev_pred             | 6.0   |", "| ev                  | 6.0   |", 1)
    plan = write_plan(tmp_path, bare_ev_plan)

    assert write_plan_ev(str(plan), COMPUTED_EV) is True

    content = plan.read_text(encoding="utf-8")
    assert overall_plan_metrics(content).get("ev") == COMPUTED_EV
    assert "| ev                  | 7.0   |" in content
    assert "ev_pred" not in content.split("### Strategy Rationale")[0]


def test_a_plan_whose_ev_already_matches_is_unchanged_byte_for_byte(tmp_path: pathlib.Path) -> None:
    plan = write_plan(tmp_path, PLAN_WITH_MATCHING_EV)
    before = plan.read_bytes()

    assert write_plan_ev(str(plan), COMPUTED_EV) is False
    assert plan.read_bytes() == before


def test_only_the_overall_table_is_touched(tmp_path: pathlib.Path) -> None:
    step_table = "\n## Step 3: Measure\n\n| metric | value |\n| ------ | ----- |\n| ev_pred | 1.5 |\n"
    plan = write_plan(tmp_path, VALID_PLAN + step_table)

    write_plan_ev(str(plan), COMPUTED_EV)

    assert plan.read_text(encoding="utf-8").endswith(step_table)


def test_an_inserted_row_wider_than_the_table_still_parses_and_checks(tmp_path: pathlib.Path) -> None:
    plan = write_plan(tmp_path, PLAN_WITHOUT_EV_ROW)
    write_plan_ev(str(plan), 1234.5678)

    assert overall_plan_metrics(plan.read_text(encoding="utf-8")).get("ev") == 1234.5678
    check_plan_ev(str(plan), str(write_plans_row(tmp_path, 1234.5678)), PLAN_ID, INTENT_BRANCH)


def test_check_plan_ev_passes_when_both_values_are_equal(tmp_path: pathlib.Path) -> None:
    plan = write_plan(tmp_path, PLAN_WITH_MATCHING_EV)
    check_plan_ev(str(plan), str(write_plans_row(tmp_path, COMPUTED_EV)), PLAN_ID, INTENT_BRANCH)


@pytest.mark.parametrize(
    ("markdown", "row_ev"),
    [(PLAN_WITH_MATCHING_EV, 8.5), (VALID_PLAN, COMPUTED_EV), (PLAN_WITHOUT_EV_ROW, COMPUTED_EV)],
)
def test_check_plan_ev_raises_on_a_tampered_or_missing_value(
    tmp_path: pathlib.Path, markdown: str, row_ev: float
) -> None:
    plan = write_plan(tmp_path, markdown)
    with pytest.raises(PlanEvSyncError, match=PLAN_ID):
        check_plan_ev(str(plan), str(write_plans_row(tmp_path, row_ev)), PLAN_ID, INTENT_BRANCH)


class _AssertHarness:
    def assertTrue(self, expr: object, msg: str = "") -> None:
        assert expr, msg


@pytest.fixture
def planner_run() -> Iterator[_PlannerHarness]:
    harness = _PlannerHarness(_AssertHarness(), [write_file(VALID_PLAN)])
    yield harness
    harness.cleanup()


def test_stage2_writes_the_same_ev_to_the_plans_row_and_the_plan_markdown(planner_run: _PlannerHarness) -> None:
    planner_run.run()

    assert planner_run.exit_code == 0
    row = planner_run.ledger_lines("plans.jsonl")[0]
    content = (pathlib.Path(planner_run.repo_dir) / row["plan_file"]).read_text(encoding="utf-8")
    assert row["ev"] == COMPUTED_EV
    assert overall_plan_metrics(content).get("ev") == row["ev"]
    assert f"| ev_pred             | {json.dumps(row['ev'])}   |" in content


def test_stage2_fails_the_attempt_when_the_reread_values_differ(
    planner_run: _PlannerHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    refusal = PlanEvSyncError("predicted EV differs between plans.jsonl (ev=7.0) and the plan (ev_pred=6.0)")

    def _raise_refusal(*_args: object, **_kwargs: object) -> None:
        raise refusal

    monkeypatch.setattr(planner, "check_plan_ev", _raise_refusal)
    planner_run.run()

    assert planner_run.exit_code == 1
    assert not planner_run.committed()
    assert planner_run.ledger_lines("plans.jsonl") == []
    detail = pathlib.Path(planner_run.repo_dir) / PLAN_FAILURE_DETAIL_REL
    assert "ev=7.0" in detail.read_text(encoding="utf-8")
