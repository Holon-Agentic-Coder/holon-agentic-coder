from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from sandbox_executor.calibration import generate_calibration
from sandbox_executor.calibration_record import calibration_action_row
from sandbox_executor.cli.commands import calibrate as calibrate_command
from sandbox_executor.cli.commands._flow_resume import resolve_resumed_runner
from sandbox_executor.flow import FlowContext
from sandbox_executor.flow.stage5 import run_stage5
from sandbox_executor.flow.stages.calibrate import stage5_steps

from tests.test_calibration_regression_merge_main import Repo

INTENT_ID = "I-1796093322-evaluator"
PLAN_ID = "P-1796094326-CLA-CO5.5"
EXECUTION_ID = "E-1796095083-COD-GC5"
PLAN_BRANCH = f"{INTENT_ID}/{PLAN_ID}/_"
EXECUTION_BRANCH = f"{INTENT_ID}/{PLAN_ID}/{EXECUTION_ID}/_"
PLAN_FILE = f"plans/{INTENT_ID}/{PLAN_ID}.md"
REPORT_FILE = f"plans/{INTENT_ID}/{PLAN_ID}_calibration.md"
PLANS_LEDGER = "holon-knowledge/ledger/plans.jsonl"
EXECUTIONS_LEDGER = "holon-knowledge/ledger/executions.jsonl"

PLAN_AGENT, PLAN_MODEL = "claude-agent", "claude-opus-5-5"
EXECUTOR_AGENT, EXECUTOR_MODEL = "codex-agent", "gpt-5-codex"
RESUMED_AGENT, RESUMED_MODEL = "antigravity-agent", "gemini-3.8-flash"
PLAN_AGENT_LINE = f"- **Plan Agent:** `{PLAN_AGENT}/{PLAN_MODEL}`"
EXECUTOR_EVALUATING_LINE = f"- **Evaluating Agent:** `{EXECUTOR_AGENT}/{EXECUTOR_MODEL}`"
RESUMED_EVALUATING_LINE = f"- **Evaluating Agent:** `{RESUMED_AGENT}/{RESUMED_MODEL}`"

ACT_CAL_KEYS_BEFORE_THE_EVALUATOR = (
    "action_id",
    "execution_id",
    "action",
    "category",
    "target",
    "outcome",
    "entry_type",
    "action_origin",
    "labels",
    "error_context",
    "plan_branch",
    "execution_branch",
    "evaluated_commit_sha",
    "predicted_metrics",
    "actual_metrics",
    "calibration_deltas",
    "calibration_report_path",
    "created_at",
    "touch_set_accuracy",
)
ACT_CAL_EVALUATOR_KEYS = ("calibration_agent", "calibration_model", "plan_agent", "plan_model")
GENERATED_PER_ROW = ("action_id", "execution_id", "created_at")


def plans_row(**overrides: Any) -> dict[str, Any]:
    row = {
        "plan_id": PLAN_ID,
        "intent_branch": f"{INTENT_ID}/_",
        "agent": PLAN_AGENT,
        "agent_version": "2.1.302",
        "model": PLAN_MODEL,
        "p_success": 0.9,
        "entropy": 2.0,
        "impact": 40.0,
        "cost": 5.0,
        "learning_value": 2.0,
        "ev": 31.4,
        "plan_file": PLAN_FILE,
    }
    return {**row, **overrides}


def plan_markdown(ev_pred: float = 31.4, cost_pred: float = 5.0) -> str:
    return (
        f"# Plan for {INTENT_ID}\n\n- **Plan ID:** {PLAN_ID}\n\n## Overall Plan Metrics\n\n"
        "| metric | value |\n| --- | --- |\n"
        f"| p_success_pred | 0.9 |\n| entropy_pred | 2.0 |\n| impact_pred | 40.0 |\n| cost_pred | {cost_pred} |\n"
        f"| learning_value_pred | 2.0 |\n| ev_pred | {ev_pred} |\n\n## Plan Description\n\nOne step.\n"
    )


def execution_summary_row(**overrides: Any) -> dict[str, Any]:
    row = {
        "entry_type": "summary",
        "execution_id": EXECUTION_ID,
        "plan_branch": PLAN_BRANCH,
        "agent": EXECUTOR_AGENT,
        "agent_version": "0.42.0",
        "model": EXECUTOR_MODEL,
        "status": "success",
        "exit_code": 0,
        "summary": "Plan executed successfully",
        "created_at": "2026-11-23T04:52:53+00:00",
    }
    return {**row, **overrides}


def jsonl(*rows: dict[str, Any]) -> str:
    return "".join(json.dumps(row) + "\n" for row in rows)


def build_calibration_repository(
    path: Path, plans_ledger_row: dict[str, Any] | None = None, plan_text: str | None = None
) -> Path:
    repo = Repo(path / "host")
    repo.path.mkdir(parents=True)
    repo.git("init", "-q", "-b", "main")
    repo.commit("base", {"README.md": "base\n"})
    repo.git("checkout", "-qb", PLAN_BRANCH)
    repo.commit(
        "plan",
        {
            PLAN_FILE: plan_markdown() if plan_text is None else plan_text,
            PLANS_LEDGER: jsonl(plans_row() if plans_ledger_row is None else plans_ledger_row),
        },
    )
    repo.git("checkout", "-qb", EXECUTION_BRANCH)
    repo.commit("execute", {"src/feature.py": "VALUE = 1\n", EXECUTIONS_LEDGER: jsonl(execution_summary_row())})
    return repo.path


@pytest.fixture(autouse=True)
def no_prettier_and_no_pr_head(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("HOLON_PR_HEAD_SHA", raising=False)
    with patch("sandbox_executor.calibration.run.format_calibration_report"):
        yield


@pytest.fixture
def repository(tmp_path: Path) -> Path:
    return build_calibration_repository(tmp_path)


def report_lines(repository: Path) -> list[str]:
    return (repository / REPORT_FILE).read_text(encoding="utf-8").splitlines()


def context_resumed_with_another_runner(repository: Path) -> FlowContext:
    checkpoint_data = FlowContext(
        target_worktree=str(repository),
        execution_branch=EXECUTION_BRANCH,
        agent=PLAN_AGENT,
        model=PLAN_MODEL,
        dry_run=True,
    ).to_dict()
    context = FlowContext.from_dict(checkpoint_data)
    resume_args = argparse.Namespace(agent=RESUMED_AGENT, model=RESUMED_MODEL)
    context.agent, context.model = resolve_resumed_runner(resume_args, context, "checkpoint.json")
    return context


def test_a_resume_with_another_runner_names_that_runner_as_evaluator_and_the_plan_agent_separately(
    repository: Path,
) -> None:
    context = context_resumed_with_another_runner(repository)

    outcome = run_stage5(context, stage5_steps(), verdict=None, report_only=True)

    lines = report_lines(repository)
    assert RESUMED_EVALUATING_LINE in lines
    assert PLAN_AGENT_LINE in lines
    assert lines.index(PLAN_AGENT_LINE) == lines.index(RESUMED_EVALUATING_LINE) + 1
    assert (outcome.report_dict["agent_id"], outcome.report_dict["model_name"]) == (RESUMED_AGENT, RESUMED_MODEL)
    assert (outcome.report_dict["plan_agent"], outcome.report_dict["plan_model"]) == (PLAN_AGENT, PLAN_MODEL)


def test_the_standalone_command_keeps_the_execution_row_attribution(repository: Path) -> None:
    args = argparse.Namespace(
        execution_branch=EXECUTION_BRANCH,
        target_worktree=str(repository),
        json=False,
        skip_commit=True,
        report_only=True,
    )

    assert calibrate_command.run(args) == 0

    lines = report_lines(repository)
    assert EXECUTOR_EVALUATING_LINE in lines
    assert PLAN_AGENT_LINE in lines
    assert [line for line in lines if line.startswith("- **Evaluating Agent:**")] == [EXECUTOR_EVALUATING_LINE]


@pytest.mark.parametrize(
    ("evaluating_agent", "evaluating_model"),
    [(RESUMED_AGENT, None), (RESUMED_AGENT, ""), (RESUMED_AGENT, "  "), (None, RESUMED_MODEL), ("", RESUMED_MODEL)],
)
def test_half_an_evaluator_pair_falls_back_to_the_execution_row_for_both_values(
    repository: Path, evaluating_agent: str | None, evaluating_model: str | None
) -> None:
    report = generate_calibration(
        EXECUTION_BRANCH,
        target_worktree=str(repository),
        evaluating_agent=evaluating_agent,
        evaluating_model=evaluating_model,
    )

    assert (report.agent_id, report.model_name) == (EXECUTOR_AGENT, EXECUTOR_MODEL)
    assert EXECUTOR_EVALUATING_LINE in report.markdown_content.splitlines()


def test_the_evaluator_is_named_in_the_agent_form_the_ledger_rows_carry(repository: Path) -> None:
    report = generate_calibration(
        EXECUTION_BRANCH,
        target_worktree=str(repository),
        evaluating_agent="antigravity",
        evaluating_model=RESUMED_MODEL,
    )

    assert (report.agent_id, report.model_name) == (RESUMED_AGENT, RESUMED_MODEL)
    assert report.agent_version == "0.42.0"
    assert (report.plan_agent, report.plan_model) == (PLAN_AGENT, PLAN_MODEL)


def test_a_plans_row_without_agent_and_model_adds_no_plan_agent_line(tmp_path: Path) -> None:
    repository = build_calibration_repository(tmp_path, plans_ledger_row=plans_row(agent=None, model=None))

    report = generate_calibration(EXECUTION_BRANCH, target_worktree=str(repository))

    assert (report.plan_agent, report.plan_model) == (None, None)
    assert "Plan Agent" not in report.markdown_content


def test_a_plans_row_with_only_an_agent_shows_the_missing_model_as_unknown(tmp_path: Path) -> None:
    repository = build_calibration_repository(tmp_path, plans_ledger_row=plans_row(model=None))

    report = generate_calibration(EXECUTION_BRANCH, target_worktree=str(repository))

    assert f"- **Plan Agent:** `{PLAN_AGENT}/unknown`" in report.markdown_content.splitlines()


def report_data(**evaluator: Any) -> dict[str, Any]:
    data = {
        "plan_id": PLAN_ID,
        "intent_branch": f"{INTENT_ID}/_",
        "plan_branch": PLAN_BRANCH,
        "execution_branch": EXECUTION_BRANCH,
        "calibrated_branch": f"{INTENT_ID}/{PLAN_ID}/{EXECUTION_ID}/calibrated",
        "evaluated_commit_sha": "0123456789abcdef0123456789abcdef01234567",
        "predicted": {"ev": 31.4},
        "actual": {"ev": 33.0},
        "deltas": {"delta_ev": 1.6},
        "touch_set": {"precision": 1.0, "recall": 1.0},
    }
    return {**data, **evaluator}


def action_row(data: dict[str, Any], outcome: str = "success", error_context: str | None = None) -> dict[str, Any]:
    return calibration_action_row(data, REPORT_FILE, outcome, error_context)


def test_the_act_cal_row_records_the_evaluator_and_the_plan_agent_after_the_unchanged_keys() -> None:
    without_evaluator = action_row(report_data())
    with_evaluator = action_row(
        report_data(agent_id=RESUMED_AGENT, model_name=RESUMED_MODEL, plan_agent=PLAN_AGENT, plan_model=PLAN_MODEL)
    )

    assert tuple(with_evaluator) == ACT_CAL_KEYS_BEFORE_THE_EVALUATOR + ACT_CAL_EVALUATOR_KEYS
    assert [with_evaluator[key] for key in ACT_CAL_EVALUATOR_KEYS] == [
        RESUMED_AGENT,
        RESUMED_MODEL,
        PLAN_AGENT,
        PLAN_MODEL,
    ]
    assert tuple(without_evaluator)[: len(ACT_CAL_KEYS_BEFORE_THE_EVALUATOR)] == ACT_CAL_KEYS_BEFORE_THE_EVALUATOR
    for key in ACT_CAL_KEYS_BEFORE_THE_EVALUATOR:
        if key not in GENERATED_PER_ROW:
            assert with_evaluator[key] == without_evaluator[key], key
    assert not {"agent", "model"} & set(with_evaluator)


def test_the_failure_row_carries_the_evaluator_keys_as_null() -> None:
    partial_failure_data = {
        "plan_id": PLAN_ID,
        "calibrated_branch": None,
        "execution_branch": EXECUTION_BRANCH,
        "plan_branch": PLAN_BRANCH,
    }

    row = action_row(partial_failure_data, outcome="failure", error_context="Calibration run failed: boom")

    assert row["outcome"] == "failure"
    assert tuple(row) == ACT_CAL_KEYS_BEFORE_THE_EVALUATOR + ACT_CAL_EVALUATOR_KEYS
    assert [row[key] for key in ACT_CAL_EVALUATOR_KEYS] == [None, None, None, None]
