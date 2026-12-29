from __future__ import annotations

import json
from pathlib import Path

import pytest
from sandbox_executor.calibration import run_calibrate
from sandbox_executor.calibration_record import calibration_action_row
from sandbox_executor.flow import FlowContext
from sandbox_executor.flow.stage5 import run_stage5
from sandbox_executor.flow.stages.calibrate import stage5_steps

from tests.calibrate_scenarios import run_sync_git

INTENT_BRANCH = "I-1-cal/_"
PLAN_BRANCH = "I-1-cal/P-2/_"
EXEC_BRANCH = "I-1-cal/P-2/E-3/_"
PLAN_FILE = "plans/I-1-cal/P-2.md"
PLAN_AGENT, PLAN_MODEL = "claude-agent", "claude-opus-5-5"
RESUMED_AGENT, RESUMED_MODEL = "codex-agent", "gpt-5.5"
PLAN_METRICS = {"p_success": 0.8, "entropy": 2.0, "impact": 40.0, "cost": 5.0, "learning_value": 2.0, "ev": 27.4}


def plan_markdown(ev: float) -> str:
    return f"# Plan\n\n## Overall Plan Metrics\n\n| metric | value |\n| ------ | ----- |\n| ev_pred | {ev} |\n"


def build_planned_repo(root: Path, plan_row_ev: float, plan_file_ev: float) -> Path:
    repo = root / "repo"
    repo.mkdir(parents=True)
    run_sync_git(repo, "init", "-q", "-b", "main")
    summary = {
        "execution_id": "E-3",
        "plan_branch": PLAN_BRANCH,
        "agent": PLAN_AGENT,
        "model": PLAN_MODEL,
        "status": "success",
        "entry_type": "summary",
        "created_at": "2026-01-01T00:00:00.000Z",
        "exit_code": 0,
    }
    plan_row = {
        "plan_id": "P-2",
        "intent_branch": INTENT_BRANCH,
        "plan_file": PLAN_FILE,
        "agent": PLAN_AGENT,
        "model": PLAN_MODEL,
        **PLAN_METRICS,
        "ev": plan_row_ev,
    }
    files = {
        "holon-knowledge/ledger/executions.jsonl": json.dumps(summary) + "\n",
        "holon-knowledge/ledger/plans.jsonl": json.dumps(plan_row) + "\n",
        PLAN_FILE: plan_markdown(plan_file_ev),
    }
    for rel, text in files.items():
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text(text, encoding="utf-8")
    run_sync_git(repo, "add", "--", *files)
    run_sync_git(repo, "commit", "-qm", "plan")
    run_sync_git(repo, "checkout", "-q", "-b", PLAN_BRANCH)
    run_sync_git(repo, "checkout", "-q", "-b", EXEC_BRANCH)
    (repo / "feature.py").write_text("print('hello')\n", encoding="utf-8")
    run_sync_git(repo, "add", "feature.py")
    run_sync_git(repo, "commit", "-qm", "feature")
    return repo


def header_value(markdown: str, label: str) -> str:
    prefix = f"- **{label}:** "
    return next(line.removeprefix(prefix) for line in markdown.splitlines() if line.startswith(prefix))


def test_a_resumed_stage5_names_the_resumed_runner_and_shows_the_plan_agent_apart(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    planned_repo = build_planned_repo(tmp_path, PLAN_METRICS["ev"], PLAN_METRICS["ev"])
    context = FlowContext(
        target_worktree=str(planned_repo),
        execution_branch=EXEC_BRANCH,
        dry_run=True,
        token_reduce=False,
        agent=RESUMED_AGENT,
        model=RESUMED_MODEL,
    )
    monkeypatch.setattr("sandbox_executor.calibration.run.format_calibration_report", lambda *_args, **_kwargs: None)
    outcome = run_stage5(context, stage5_steps(), None, report_only=True)

    report = outcome.report_dict
    assert (report["agent_id"], report["model_name"]) == (RESUMED_AGENT, RESUMED_MODEL)
    assert (report["plan_agent"], report["plan_model"]) == (PLAN_AGENT, PLAN_MODEL)
    written = (planned_repo / "plans/I-1-cal/P-2_calibration.md").read_text(encoding="utf-8")
    assert header_value(written, "Evaluating Agent") == f"`{RESUMED_AGENT}/{RESUMED_MODEL}`"
    assert header_value(written, "Plan Agent") == f"`{PLAN_AGENT}/{PLAN_MODEL}`"


def test_standalone_calibrate_without_an_evaluator_keeps_the_execution_row_attribution(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    planned_repo = build_planned_repo(tmp_path, PLAN_METRICS["ev"], PLAN_METRICS["ev"])
    monkeypatch.setattr("sandbox_executor.calibration.run.format_calibration_report", lambda *_args, **_kwargs: None)
    report = run_calibrate(EXEC_BRANCH, target_worktree=str(planned_repo), skip_commit=True)

    assert header_value(report.markdown_content, "Evaluating Agent") == f"`{PLAN_AGENT}/{PLAN_MODEL}`"
    assert header_value(report.markdown_content, "Plan Agent") == f"`{PLAN_AGENT}/{PLAN_MODEL}`"


def test_act_cal_row_adds_the_evaluator_and_plan_keys_and_keeps_every_existing_value(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    report = {
        "plan_id": "P-2",
        "plan_branch": PLAN_BRANCH,
        "execution_branch": EXEC_BRANCH,
        "calibrated_branch": "I-1-cal/P-2/E-3/calibrated",
        "evaluated_commit_sha": "0" * 40,
        "predicted": PLAN_METRICS,
        "touch_set": {"precision": 1.0},
    }
    evaluated = {
        **report,
        "agent_id": RESUMED_AGENT,
        "model_name": RESUMED_MODEL,
        "plan_agent": PLAN_AGENT,
        "plan_model": PLAN_MODEL,
    }
    monkeypatch.setattr("sandbox_executor.calibration_record.time.time", lambda: 1794446836.0)
    before = calibration_action_row(report, "plans/I-1-cal/P-2_calibration.md", "success", None)
    after = calibration_action_row(evaluated, "plans/I-1-cal/P-2_calibration.md", "success", None)

    added = {key: after.pop(key) for key in ("calibration_agent", "calibration_model", "plan_agent", "plan_model")}
    assert added == {
        "calibration_agent": RESUMED_AGENT,
        "calibration_model": RESUMED_MODEL,
        "plan_agent": PLAN_AGENT,
        "plan_model": PLAN_MODEL,
    }
    volatile = ("action_id", "created_at", "execution_id")
    assert list(after) == [key for key in before if key not in added]
    assert {k: v for k, v in after.items() if k not in volatile} == {
        k: v for k, v in before.items() if k not in volatile and k not in added
    }
    assert "agent" not in after and "model" not in after
