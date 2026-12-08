from __future__ import annotations

import json
import logging
import pathlib
import subprocess
from collections.abc import Iterator

import pytest
from sandbox_executor import calibration_format, formatting, plan_artifact_format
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

OVERALL_METRICS = {"p_success": 0.8, "entropy": 2.5, "impact": 10.0, "cost": 0.5, "learning_value": 0.5, "ev": 7.0}
PLAN_WITH_OVERLONG_FENCE = (
    VALID_PLAN.replace("| ev_pred             | 6.0   |", "| ev_pred             | 7.0   |", 1)
    + "\n## Sketch\n\n"
    + python_fence(OVERLONG_STATEMENT)
    + "\n## Touch Set\n\n- `src/validator.py` symbols: validate\n- `tests/test_validator.py`\n"
    + "\n## Sub-intent list\n\n- Add the validator module\n- Document the write protocol\n"
)


class _AssertAdapter:
    def assertTrue(self, expr: object, msg: str = "") -> None:
        assert expr, msg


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
    planner_harness = _RuffConfiguredHarness(_AssertAdapter(), [write_file(PLAN_WITH_OVERLONG_FENCE)])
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


def test_fence_formatter_runs_before_prettier_and_both_before_the_ledger_append(
    harness: _RuffConfiguredHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_format_plan_artifact = formatting.format_plan_artifact
    stages_seen: list[str] = []
    state_at_format_call: dict[str, object] = {}

    def prettier_stand_in(_plan_rel: str, _repo_dir: str) -> None:
        stages_seen.append("prettier")
        state_at_format_call["prettier_plan_rows"] = harness.ledger_lines("plans.jsonl")
        state_at_format_call["prettier_git_add_commands"] = [
            cmd for cmd in harness.git_cmds if cmd[:2] == ["git", "add"]
        ]
        return None

    def recording_format(artifact_rel: str, repo_dir: str) -> FenceFormatOutcome:
        stages_seen.append("fence format")
        state_at_format_call["plan_rows"] = harness.ledger_lines("plans.jsonl")
        state_at_format_call["git_add_commands"] = [cmd for cmd in harness.git_cmds if cmd[:2] == ["git", "add"]]
        return real_format_plan_artifact(artifact_rel, repo_dir)

    harness.prettier_side_effect = prettier_stand_in
    monkeypatch.setattr(formatting, "format_plan_artifact", recording_format)
    harness.run()

    assert harness.exit_code == 0, harness.stderr
    assert stages_seen == ["fence format", "prettier"]
    assert state_at_format_call == {
        "plan_rows": [],
        "git_add_commands": [],
        "prettier_plan_rows": [],
        "prettier_git_add_commands": [],
    }
    assert len(harness.ledger_lines("plans.jsonl")) == 1
    assert harness.committed()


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
        _AssertAdapter(), [write_file(PLAN_WITH_OVERLONG_FENCE)], env={"PATH": str(empty_bin)}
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


def test_misaligned_table_and_list_is_formatted_and_committed_prettier_clean(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    misaligned_table = "| metric | value |\n|---|---|\n| p_success_pred | 0.8 |\n"
    aligned_table = "| metric         | value |\n| -------------- | ----- |\n| p_success_pred | 0.8   |\n"
    misaligned_list = "-  Add the validator module\n  -   Verify formatting\n"
    aligned_list = "- Add the validator module\n  - Verify formatting\n"
    messy_plan = VALID_PLAN + "\n## Extra Table\n\n" + misaligned_table + "\n## Notes\n\n" + misaligned_list

    def normalize(text: str) -> str:
        return text.replace(misaligned_table, aligned_table).replace(misaligned_list, aligned_list)

    def fake_prettier(mode: str, plan_rel: str, repo_dir: str) -> subprocess.CompletedProcess[str]:
        target = pathlib.Path(repo_dir) / plan_rel
        text = target.read_text(encoding="utf-8")
        formatted = normalize(text)
        argv = [*calibration_format.CI_MATCHING_PRETTIER, mode, plan_rel]
        if mode == "--write":
            target.write_text(formatted, encoding="utf-8")
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
        if text != formatted:
            return subprocess.CompletedProcess(argv, 1, stdout="", stderr="[warn] Code style issues found")
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    real_prettier_failure = calibration_format.repository_prettier_failure
    planner_harness = _PlannerHarness(_AssertAdapter(), [write_file(messy_plan)])
    planner_harness.prettier_side_effect = real_prettier_failure
    monkeypatch.setattr(calibration_format.shutil, "which", lambda _name: "/usr/bin/npx")
    monkeypatch.setattr(calibration_format, "_run_prettier", fake_prettier)
    planner_harness.run()

    try:
        assert planner_harness.exit_code == 0, planner_harness.stderr
        assert planner_harness.committed()
        row = planner_harness.ledger_lines("plans.jsonl")[0]
        plan_content = (pathlib.Path(planner_harness.repo_dir) / row["plan_file"]).read_text(encoding="utf-8")
        assert aligned_table in plan_content
        assert aligned_list in plan_content
        assert fake_prettier("--check", row["plan_file"], planner_harness.repo_dir).returncode == 0
    finally:
        planner_harness.cleanup()


def test_prettier_failure_fails_closed_restores_ledger_and_redacts_secret() -> None:
    secret = "ghp_" + "P" * 36
    prior_row = json.dumps({"plan_id": "P-prior", "intent_branch": "I-12345/_"}) + "\n"

    planner_harness = _PlannerHarness(_AssertAdapter(), [write_file(VALID_PLAN)])
    seed_workspace = planner_harness._seed_workspace

    def seed_with_prior_plan_row() -> None:
        seed_workspace()
        subprocess.run(["git", "init", "-q", planner_harness.repo_dir], check=True)
        plans_ledger = pathlib.Path(planner_harness.repo_dir) / "holon-knowledge" / "ledger" / "plans.jsonl"
        plans_ledger.write_text(prior_row, encoding="utf-8")

    def fail_and_dirty_ledger(plan_rel: str, repo_dir: str) -> str:
        plans_ledger = pathlib.Path(repo_dir) / "holon-knowledge" / "ledger" / "plans.jsonl"
        with plans_ledger.open("a", encoding="utf-8") as lf:
            lf.write(json.dumps({"plan_id": "P-partial", "intent_branch": "I-12345/_"}) + "\n")
        return f"check exited 1: style mismatch token={secret}"

    planner_harness._seed_workspace = seed_with_prior_plan_row
    planner_harness.prettier_side_effect = fail_and_dirty_ledger
    planner_harness.run()

    try:
        assert planner_harness.exit_code == 1
        assert not planner_harness.committed()
        assert list((pathlib.Path(planner_harness.repo_dir) / "plans").rglob("P-*.md")) == []
        plans_ledger = pathlib.Path(planner_harness.repo_dir) / "holon-knowledge" / "ledger" / "plans.jsonl"
        assert plans_ledger.read_text(encoding="utf-8") == prior_row
        detail = (pathlib.Path(planner_harness.repo_dir) / PLAN_FAILURE_DETAIL_REL).read_text(encoding="utf-8")
        assert "failed the repository Prettier check" in detail
        assert "*******" in detail
        assert secret not in detail + planner_harness.stderr
    finally:
        planner_harness.cleanup()
