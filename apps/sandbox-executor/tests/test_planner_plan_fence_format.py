from __future__ import annotations

import logging
import pathlib
import subprocess
import unittest
from collections.abc import Iterator

import pytest
from sandbox_executor import formatting, plan_artifact_format
from sandbox_executor.calibration_format import PRETTIER_PASSES
from sandbox_executor.decomposition_rule import (
    DECISION_DECOMPOSED,
    DecompositionDecision,
    parse_sub_intent_list,
    should_decompose,
)
from sandbox_executor.entrypoint import planner
from sandbox_executor.plan_artifact_format import RUFF_NOT_FOUND_REASON, FenceFormatOutcome
from sandbox_executor.plan_attempt import PLAN_FAILURE_DETAIL_REL
from sandbox_executor.touch_set import parse_touch_set_section

from tests.test_plan_artifact_format import (
    OVERLONG_STATEMENT,
    RUFF_PYPROJECT,
    passes_ruff_format_check,
    python_fence,
    python_fence_body,
)
from tests.test_planner import INTENT, VALID_PLAN, _PlannerHarness, write_file

ALIGNED_STEP_TABLE = (
    "| metric         | value |\n| -------------- | ----- |\n| p_success_pred | 0.9   |\n| entropy_pred   | 1.0   |\n"
)
MISALIGNED_STEP_TABLE = "| metric | value |\n|---|---|\n| p_success_pred | 0.9 |\n| entropy_pred | 1.0 |\n"
MISALIGNED_TABLE_PLAN = VALID_PLAN.replace(ALIGNED_STEP_TABLE, MISALIGNED_STEP_TABLE, 1)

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


def align_step_table(plan_rel: str, repo_dir: str) -> None:
    path = pathlib.Path(repo_dir) / plan_rel
    aligned = path.read_text(encoding="utf-8").replace(MISALIGNED_STEP_TABLE, ALIGNED_STEP_TABLE)
    path.write_text(aligned, encoding="utf-8")


def passes_repository_prettier_table_check(text: str) -> bool:
    return MISALIGNED_STEP_TABLE not in text and ALIGNED_STEP_TABLE in text


def write_file_in_git_repo(content: str):
    def turn(cmd, watch_path):
        subprocess.run(["git", "init", "-q", str(pathlib.Path(watch_path).parents[2])], check=True)
        return write_file(content)(cmd, watch_path)

    return turn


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

    harness.prettier_write_side_effect = prettier_stand_in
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
    harness.prettier_write_side_effect = align_step_table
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


def test_misaligned_table_is_committed_prettier_clean() -> None:
    harness = _PlannerHarness(unittest.TestCase(), [write_file(MISALIGNED_TABLE_PLAN)])
    harness.prettier_write_side_effect = align_step_table
    harness.prettier_check = passes_repository_prettier_table_check
    harness.run()

    try:
        assert harness.exit_code == 0, harness.stderr
        assert harness.committed()
        plan_rel = harness.ledger_lines("plans.jsonl")[0]["plan_file"]
        plan_content = (pathlib.Path(harness.repo_dir) / plan_rel).read_text(encoding="utf-8")
        assert passes_repository_prettier_table_check(plan_content)
        assert harness.prettier_calls[-1] == ("--check", plan_rel, harness.repo_dir)
    finally:
        harness.cleanup()


@pytest.mark.parametrize(
    ("attribute", "value", "reason"),
    [
        pytest.param("npx_path", None, "npx is not on PATH", id="npx missing"),
        pytest.param("prettier_write_returncode", 2, "write exited 2", id="write fails"),
        pytest.param("prettier_check", lambda _text: False, "check exited 1", id="check never passes"),
    ],
)
def test_prettier_failure_stops_stage_2_with_a_named_cause(attribute: str, value: object, reason: str) -> None:
    harness = _PlannerHarness(unittest.TestCase(), [write_file_in_git_repo(VALID_PLAN)])
    setattr(harness, attribute, value)
    harness.run()

    try:
        assert harness.exit_code == 1
        assert "failed the repository Prettier check" in harness.stderr
        assert reason in harness.stderr
        detail = (pathlib.Path(harness.repo_dir) / PLAN_FAILURE_DETAIL_REL).read_text()
        assert "failed the repository Prettier check" in detail
        assert harness.ledger_lines("plans.jsonl") == []
        assert not harness.committed()
        assert list((pathlib.Path(harness.repo_dir) / "plans").rglob("P-*.md")) == []
    finally:
        harness.cleanup()


def test_prettier_check_retries_up_to_the_bounded_passes() -> None:
    harness = _PlannerHarness(unittest.TestCase(), [write_file(VALID_PLAN)])
    harness.prettier_check = lambda _text: False
    harness.run()

    try:
        assert harness.exit_code == 1
        assert len(harness.prettier_calls) == 2 * PRETTIER_PASSES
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
