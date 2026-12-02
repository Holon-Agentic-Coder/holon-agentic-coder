from __future__ import annotations

import logging
import pathlib
import unittest
from collections.abc import Iterator

import pytest
from sandbox_executor import formatting, plan_artifact_format
from sandbox_executor.decomposition_rule import (
    DECISION_DECOMPOSED,
    DecompositionDecision,
    parse_sub_intent_list,
    should_decompose,
)
from sandbox_executor.entrypoint import planner
from sandbox_executor.plan_artifact_format import RUFF_NOT_FOUND_REASON, FenceFormatOutcome
from sandbox_executor.touch_set import parse_touch_set_section

from tests.test_plan_artifact_format import (
    OVERLONG_STATEMENT,
    RUFF_PYPROJECT,
    passes_ruff_format_check,
    python_fence,
    python_fence_body,
)
from tests.test_planner import (
    ALIGNED_STEP_TABLE,
    INTENT,
    MISALIGNED_STEP_TABLE,
    VALID_PLAN,
    _PlannerHarness,
    align_step_table,
    passes_repository_prettier_table_check,
    write_file,
)

OVERALL_METRICS = {"p_success": 0.8, "entropy": 2.5, "impact": 10.0, "cost": 0.5, "learning_value": 0.5, "ev": 7.0}
PLAN_WITH_OVERLONG_FENCE = (
    VALID_PLAN.replace("| ev_pred             | 6.0   |", "| ev_pred             | 7.0   |", 1)
    + "\n## Sketch\n\n"
    + python_fence(OVERLONG_STATEMENT)
    + "\n## Touch Set\n\n- `src/validator.py` symbols: validate\n- `tests/test_validator.py`\n"
    + "\n## Sub-intent list\n\n- Add the validator module\n- Document the write protocol\n"
)

PLAN_WITH_OVERLONG_FENCE_AND_MISALIGNED_TABLE = PLAN_WITH_OVERLONG_FENCE.replace(
    ALIGNED_STEP_TABLE, MISALIGNED_STEP_TABLE, 1
)


class _RuffConfiguredHarness(_PlannerHarness):
    def _seed_workspace(self) -> None:
        super()._seed_workspace()
        (pathlib.Path(self.repo_dir) / "pyproject.toml").write_text(RUFF_PYPROJECT, encoding="utf-8")

    def plan_row(self) -> dict:
        return self.ledger_lines("plans.jsonl")[0]

    def committed_plan(self) -> str:
        return (pathlib.Path(self.repo_dir) / self.plan_row()["plan_file"]).read_text(encoding="utf-8")


@pytest.fixture
def harness() -> Iterator[_RuffConfiguredHarness]:
    planner_harness = _RuffConfiguredHarness(unittest.TestCase(), [write_file(PLAN_WITH_OVERLONG_FENCE)])
    yield planner_harness
    planner_harness.cleanup()


def test_committed_plan_passes_ruff_format_check(harness: _RuffConfiguredHarness) -> None:
    harness.run()

    assert harness.exit_code == 0, harness.stderr
    assert harness.committed()
    committed_plan = harness.committed_plan()
    assert passes_ruff_format_check(harness.plan_row()["plan_file"], pathlib.Path(harness.repo_dir))
    assert OVERLONG_STATEMENT not in committed_plan
    assert python_fence_body(committed_plan) != python_fence_body(PLAN_WITH_OVERLONG_FENCE)


def test_plan_row_fields_are_read_from_the_formatted_plan(harness: _RuffConfiguredHarness) -> None:
    harness.run()

    assert harness.exit_code == 0, harness.stderr
    row, committed_plan = harness.plan_row(), harness.committed_plan()
    assert committed_plan != PLAN_WITH_OVERLONG_FENCE
    declared_touch_set = parse_touch_set_section(committed_plan)
    assert declared_touch_set is not None
    assert row["touch_set"] == declared_touch_set.to_row()
    assert [entry["path"] for entry in row["touch_set"]] == ["src/validator.py", "tests/test_validator.py"]
    assert row["sub_intents"] == parse_sub_intent_list(committed_plan)
    assert len(row["sub_intents"]) == 2
    assert row["decomposition_decision"] == DECISION_DECOMPOSED
    assert DecompositionDecision.from_plan_row(row) == should_decompose(row, committed_plan, INTENT)
    assert planner.parse_metrics(committed_plan) == OVERALL_METRICS
    assert {metric: row[metric] for metric in OVERALL_METRICS} == pytest.approx(OVERALL_METRICS)


def test_fence_formatter_runs_before_prettier_and_before_the_ledger_append(
    harness: _RuffConfiguredHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_format_plan_artifact = formatting.format_plan_artifact
    stages_seen: list[str] = []
    state_at_format_call: dict[str, object] = {}

    def prettier_stand_in(_plan_rel: str, repo_dir: str) -> None:
        stages_seen.append("prettier")

    def recording_format(artifact_rel: str, repo_dir: str) -> FenceFormatOutcome:
        stages_seen.append("fence format")
        state_at_format_call["plan_rows"] = harness.ledger_lines("plans.jsonl")
        state_at_format_call["git_add_commands"] = [cmd for cmd in harness.git_cmds if cmd[:2] == ["git", "add"]]
        return real_format_plan_artifact(artifact_rel, repo_dir)

    harness.converge_side_effect = prettier_stand_in
    monkeypatch.setattr(formatting, "format_plan_artifact", recording_format)
    harness.run()

    assert harness.exit_code == 0, harness.stderr
    assert stages_seen == ["fence format", "prettier"]
    assert harness.prettier_calls[-1][0] == "--check"
    assert state_at_format_call == {"plan_rows": [], "git_add_commands": []}
    assert len(harness.ledger_lines("plans.jsonl")) == 1
    assert harness.committed()


def test_plan_with_an_overlong_fence_and_a_misaligned_table_is_committed_clean() -> None:
    harness = _RuffConfiguredHarness(unittest.TestCase(), [write_file(PLAN_WITH_OVERLONG_FENCE_AND_MISALIGNED_TABLE)])
    harness.converge_side_effect = align_step_table
    harness.prettier_check = passes_repository_prettier_table_check
    harness.run()

    try:
        assert harness.exit_code == 0, harness.stderr
        assert harness.committed()
        plan_rel = harness.plan_row()["plan_file"]
        committed_plan = harness.committed_plan()
        assert passes_ruff_format_check(plan_rel, pathlib.Path(harness.repo_dir))
        assert OVERLONG_STATEMENT not in committed_plan
        assert passes_repository_prettier_table_check(committed_plan)
        assert harness.prettier_calls[-1] == ("--check", plan_rel, harness.repo_dir)
    finally:
        harness.cleanup()


@pytest.fixture
def logging_as_in_the_planner_container(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    # why: the planner entrypoint configures no logging, so a warning reaches standard error through logging.lastResort
    fence_logger = logging.getLogger(plan_artifact_format.__name__)
    monkeypatch.setattr(fence_logger, "propagate", False)
    fence_logger.addHandler(logging.lastResort)
    yield
    fence_logger.removeHandler(logging.lastResort)


@pytest.mark.usefixtures("logging_as_in_the_planner_container")
def test_missing_ruff_does_not_abort_the_planner(tmp_path: pathlib.Path) -> None:
    empty_bin = tmp_path / "empty-bin"
    empty_bin.mkdir()
    harness = _RuffConfiguredHarness(
        unittest.TestCase(), [write_file(PLAN_WITH_OVERLONG_FENCE)], env={"PATH": str(empty_bin)}
    )
    harness.run()

    try:
        assert harness.exit_code == 0, harness.stderr
        assert harness.committed()
        assert harness.stderr.count(RUFF_NOT_FOUND_REASON) == 1
        assert harness.committed_plan() == PLAN_WITH_OVERLONG_FENCE
        assert harness.plan_row()["decomposition_decision"] == DECISION_DECOMPOSED
    finally:
        harness.cleanup()
