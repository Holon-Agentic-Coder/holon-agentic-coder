from __future__ import annotations

import argparse
import subprocess
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.budgets import load_budgets
from sandbox_executor.flow import (
    FlowContext,
    FlowStage,
    PipelineEngine,
    StageResult,
    StageStatus,
    pipeline,
)
from sandbox_executor.flow.checkpoint import save_checkpoint
from sandbox_executor.flow.resume_guard import _resume_context_error
from sandbox_executor.flow.stages import empty_diff_outcome
from sandbox_executor.flow.stages import execute as execute_module
from sandbox_executor.flow.stages.empty_diff_outcome import empty_diff_failure
from sandbox_executor.flow.stages.execute import ExecuteStage

from tests.flow.helpers import SteppingClock

PLAN_BRANCH = "I-1-discard/P-2-discard/_"
EXEC_BRANCH = "I-1-discard/P-2-discard/E-3-discard/_"
EXEC_ID = "E-3-discard"
NOTES_REF = f"refs/remotes/origin/{EXEC_BRANCH}:executions/{EXEC_ID}.md"
START_TIME = "2026-12-13T00:00:00Z"

_DISCARD_RECORD = """# Execution Record: E-3-discard

## Summary

The run stopped before making any change.

## Actual Metrics

| metric | value |
| --- | --- |
| success_actual | 0.0 |

## Halt Reason

The plan's discard criterion 'the touch set grew beyond scope' was met.
"""


@pytest.fixture
def install_git_show(monkeypatch: pytest.MonkeyPatch) -> Any:
    def _install(markdown: str | None) -> list[list[str]]:
        calls: list[list[str]] = []

        def fake_run_git(args: list[str], cwd: str | None = None, check: bool = False, **_kwargs: Any) -> Any:
            calls.append(list(args))
            if markdown is None:
                return subprocess.CompletedProcess(args, 1, "", "path does not exist")
            return subprocess.CompletedProcess(args, 0, markdown, "")

        monkeypatch.setattr(empty_diff_outcome, "run_git", fake_run_git)
        return calls

    return _install


def _flow_context(tmp_path: Path) -> FlowContext:
    return FlowContext(
        target_worktree=str(tmp_path),
        intent_data={"slug": "discard-halt"},
        intent_branch="I-1-discard/_",
        plan_branch=PLAN_BRANCH,
    )


def _base_payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "execution_id": EXEC_ID,
        "execution_branch": EXEC_BRANCH,
        "status": "success",
        "exit_code": 0,
    }
    payload.update(overrides)
    return payload


def _call_empty_diff(
    tmp_path: Path,
    summary_row: dict[str, Any] | None = None,
    **payload_overrides: Any,
) -> tuple[FlowContext, StageResult]:
    context = _flow_context(tmp_path)
    result = empty_diff_failure(context, START_TIME, EXEC_BRANCH, summary_row, _base_payload(**payload_overrides))
    return context, result


def test_deliberate_discard_halt_classifies_and_quotes_the_redacted_reason(
    tmp_path: Path, install_git_show: Any
) -> None:
    calls = install_git_show(_DISCARD_RECORD)

    context, result = _call_empty_diff(tmp_path)

    assert calls == [["show", NOTES_REF]]
    assert result.stage is FlowStage.EXECUTE
    assert result.status is StageStatus.HALTED_NEEDS_RECUT
    assert result.error is not None
    assert "discard criterion 'the touch set grew beyond scope' was met" in result.error
    assert "--amend-intent" in result.error and "re-cut" not in result.error
    assert context.stage_results["execute"] is result
    assert result.payload["failure_reason"] == "discard_halt"
    assert result.payload["halt_reason"] == "The plan's discard criterion 'the touch set grew beyond scope' was met."
    assert result.payload["container_status"] == "success"
    assert result.payload["intent_id"] == "I-1-discard"
    assert result.payload["plan_id"] == "P-2-discard"
    assert result.payload["intent_branch"] == "I-1-discard/_"
    assert result.payload["plan_branch"] == PLAN_BRANCH
    assert result.summary_line().startswith("execute: halted-needs-recut")
    restored = StageResult.from_dict(result.to_dict())
    assert restored.status is StageStatus.HALTED_NEEDS_RECUT


def test_halt_reason_secret_is_redacted_before_it_is_quoted(tmp_path: Path, install_git_show: Any) -> None:
    token = "ghp_NOTREAL_not-a-live-key_9f3Aq7ZxR2tKp8Wm"
    record = _DISCARD_RECORD.replace("was met.", f"was met. token={token}")
    install_git_show(record)

    _, result = _call_empty_diff(tmp_path)

    assert result.status is StageStatus.HALTED_NEEDS_RECUT
    assert result.error is not None and token not in result.error
    assert token not in str(result.payload["halt_reason"])


def test_discard_criterion_and_summary_sections_also_supply_the_reason(tmp_path: Path, install_git_show: Any) -> None:
    install_git_show(
        _DISCARD_RECORD.replace("## Halt Reason", "## Discard Criterion").replace("The plan's", "Criterion hit:")
    )
    _, criterion = _call_empty_diff(tmp_path)
    assert criterion.status is StageStatus.HALTED_NEEDS_RECUT
    assert "Criterion hit:" in (criterion.error or "")

    summary_only = _DISCARD_RECORD.split("## Halt Reason")[0]
    install_git_show(summary_only)
    _, summary = _call_empty_diff(tmp_path)
    assert summary.status is StageStatus.HALTED_NEEDS_RECUT
    assert "stopped before making any change" in (summary.error or "")


def test_missing_execution_record_keeps_the_failed_contract(tmp_path: Path, install_git_show: Any) -> None:
    install_git_show(None)

    _, result = _call_empty_diff(tmp_path)

    assert result.status is StageStatus.FAILED
    assert (result.error or "").startswith("Execute stage failed: Execution produced no changes")
    assert "halted" not in (result.error or "")


def test_partial_credit_success_actual_keeps_the_failed_contract(tmp_path: Path, install_git_show: Any) -> None:
    install_git_show(_DISCARD_RECORD.replace("| success_actual | 0.0 |", "| success_actual | 0.4 |"))

    _, result = _call_empty_diff(tmp_path)

    assert result.status is StageStatus.FAILED
    assert (result.error or "").startswith("Execute stage failed: Execution produced no changes")


def test_the_last_parseable_success_actual_row_wins(tmp_path: Path, install_git_show: Any) -> None:
    record = _DISCARD_RECORD.replace(
        "| success_actual | 0.0 |",
        "| success_actual | 0.0 |\n| success_actual | 0.4 |",
    )
    install_git_show(record)

    _, result = _call_empty_diff(tmp_path)

    assert result.status is StageStatus.FAILED


def test_an_unparseable_success_actual_row_does_not_end_the_scan(tmp_path: Path, install_git_show: Any) -> None:
    record = _DISCARD_RECORD.replace(
        "| success_actual | 0.0 |",
        "| success_actual | 1.2.3 |\n| success_actual | 0.0 |",
    )
    install_git_show(record)

    _, result = _call_empty_diff(tmp_path)

    assert result.status is StageStatus.HALTED_NEEDS_RECUT


def test_nonzero_exit_keeps_the_failed_contract(tmp_path: Path, install_git_show: Any) -> None:
    install_git_show(_DISCARD_RECORD)

    _, result = _call_empty_diff(tmp_path, exit_code=2)

    assert result.status is StageStatus.FAILED
    assert "exited with code 2" in (result.error or "")


def test_failed_container_status_keeps_the_failed_contract(tmp_path: Path, install_git_show: Any) -> None:
    install_git_show(_DISCARD_RECORD)
    row = {"entry_type": "summary", "status": "failure", "summary": "Plan execution failed"}

    _, result = _call_empty_diff(tmp_path, row, status="failure")

    assert result.status is StageStatus.FAILED
    assert "already recorded status 'failure'" in (result.error or "")


def test_unknown_model_summary_keeps_the_failed_contract(tmp_path: Path, install_git_show: Any) -> None:
    install_git_show(_DISCARD_RECORD)
    row = {
        "entry_type": "summary",
        "status": "failure",
        "summary": "Plan execution failed with exit code 1 (unknown model)",
        "agent": "antigravity-agent",
        "model": "gemini-4-hydrogen",
    }

    _, result = _call_empty_diff(tmp_path, row, status="failure")

    assert result.status is StageStatus.FAILED
    assert (result.error or "").startswith(
        "Execute stage failed: the runner did not recognise model 'gemini-4-hydrogen' (antigravity-agent);"
    )


def test_halted_result_bypasses_step_down_and_quota_park(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        empty_diff_outcome,
        "run_git",
        lambda args, cwd=None, check=False, **_kwargs: subprocess.CompletedProcess(args, 0, _DISCARD_RECORD, ""),
    )
    context = _flow_context(tmp_path)
    halted = empty_diff_failure(context, START_TIME, EXEC_BRANCH, None, _base_payload())
    monkeypatch.setattr(ExecuteStage, "steps", lambda _self: (lambda: halted,))
    forbidden: list[str] = []
    monkeypatch.setattr(execute_module, "execution_step_down", lambda *_a, **_k: forbidden.append("step_down"))
    monkeypatch.setattr(execute_module, "park_execution", lambda *_a, **_k: forbidden.append("park"))

    result = execute_module.run_execute_stage(context)

    assert result.status is StageStatus.HALTED_NEEDS_RECUT
    assert forbidden == []


def test_stage_budget_breach_never_overwrites_the_halted_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    context = FlowContext(repo_dir=str(tmp_path), intent_data={"slug": "halt", "goal": "H"}, dry_run=True)
    budget = load_budgets({"HOLON_STAGE_BUDGET_EXECUTE_MINUTES": "1"})
    engine = PipelineEngine(context, budgets=budget, clock=SteppingClock(step=120))
    halted = StageResult(stage=FlowStage.EXECUTE, status=StageStatus.HALTED_NEEDS_RECUT, error="halted")
    monkeypatch.setattr(pipeline, "run_execute_stage", lambda _context: halted)

    result = engine.timed_execute_stage(FlowStage.EXECUTE)

    assert result.status is StageStatus.HALTED_NEEDS_RECUT
    assert "budget_breach" not in result.payload


def test_pipeline_halts_after_a_halted_execute_without_review(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    context = FlowContext(repo_dir=str(tmp_path), intent_data={"slug": "halt", "goal": "H"}, dry_run=True)
    halted = StageResult(stage=FlowStage.EXECUTE, status=StageStatus.HALTED_NEEDS_RECUT, error="halted")
    reviewed: list[FlowContext] = []
    monkeypatch.setattr(pipeline, "run_execute_stage", lambda _context, **_kwargs: halted)
    monkeypatch.setattr(pipeline, "run_review_stage", lambda context: reviewed.append(context))

    PipelineEngine(context, from_stage="execute").run()

    assert reviewed == []
    assert "execute" not in context.stage_results or context.stage_results["execute"].status is halted.status
    assert any("Pipeline halted due to failure in stage 'execute'." in log for log in context.logs)


def _halted_checkpoint(tmp_path: Path, payload: dict[str, Any]) -> str:
    context = FlowContext(target_worktree=str(tmp_path), intent_data={"slug": "discard-halt"})
    context.stage_results["execute"] = StageResult(
        stage=FlowStage.EXECUTE,
        status=StageStatus.HALTED_NEEDS_RECUT,
        error="halted",
        payload=payload,
    )
    return save_checkpoint(context)


_RECORD_PAYLOAD = {"execution_id": EXEC_ID, "intent_id": "I-1-discard", "plan_id": "P-2-discard"}


def _resume_context(tmp_path: Path, plan_branch: str = PLAN_BRANCH) -> FlowContext:
    return FlowContext(
        target_worktree=str(tmp_path),
        intent_data={"slug": "discard-halt"},
        intent_branch="I-1-discard/_",
        plan_branch=plan_branch,
    )


def test_resume_refuses_an_unchanged_halted_checkpoint(tmp_path: Path) -> None:
    checkpoint = _halted_checkpoint(tmp_path, dict(_RECORD_PAYLOAD))

    error = _resume_context_error(_resume_context(tmp_path), FlowStage.EXECUTE, checkpoint)

    assert error is not None
    assert EXEC_ID in error
    assert "--amend-intent" in error and "re-cut" not in error
    assert "checkpoint was left unchanged" in error


def test_resume_allows_once_the_recut_changes_the_plan_id(tmp_path: Path) -> None:
    checkpoint = _halted_checkpoint(tmp_path, dict(_RECORD_PAYLOAD))

    assert (
        _resume_context_error(_resume_context(tmp_path, "I-1-discard/P-3-recut/_"), FlowStage.EXECUTE, checkpoint)
        is None
    )


def test_resume_refuses_a_legacy_halted_payload_without_ids(tmp_path: Path) -> None:
    checkpoint = _halted_checkpoint(tmp_path, {"execution_id": EXEC_ID})

    error = _resume_context_error(_resume_context(tmp_path), FlowStage.EXECUTE, checkpoint)

    assert error is not None and "--amend-intent" in error and "re-cut" not in error


def test_a_legacy_failed_checkpoint_resumes_exactly_as_today(tmp_path: Path) -> None:
    context = FlowContext(target_worktree=str(tmp_path), intent_data={"slug": "discard-halt"})
    context.stage_results["execute"] = StageResult(stage=FlowStage.EXECUTE, status=StageStatus.FAILED, payload={})
    checkpoint = save_checkpoint(context)

    assert _resume_context_error(_resume_context(tmp_path), FlowStage.EXECUTE, checkpoint) is None


def test_flow_summary_quotes_the_halt_reason_and_exits_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from sandbox_executor.cli.commands import flow as flow_command

    context = FlowContext(target_worktree=str(tmp_path), intent_data={"slug": "discard-halt"})
    reason = "the touch set grew beyond scope"
    context.stage_results["execute"] = StageResult(
        stage=FlowStage.EXECUTE,
        status=StageStatus.HALTED_NEEDS_RECUT,
        error=(
            "Execute stage halted: the executor deliberately halted on a plan discard criterion with no code "
            f"changes: '{reason}'; amend the intent or plan and resume the flow from its checkpoint with "
            "--amend-intent before Stage 3 can run again; no PR will be created or updated."
        ),
    )
    monkeypatch.setattr(flow_command, "_resolve_checkpoint_and_intent", lambda _args: (context, {}, "agent", "model"))
    monkeypatch.setattr(flow_command, "_check_skip_push", lambda *_a, **_k: None)
    monkeypatch.setattr(flow_command, "ensure_flow_worktree", lambda *_a, **_k: None)
    monkeypatch.setattr(flow_command, "_check_dry_run_and_preflight", lambda *_a, **_k: None)
    monkeypatch.setattr(flow_command, "redirect_default_branch_target", lambda *_a, **_k: None)
    monkeypatch.setattr(flow_command, "_build_flow_context", lambda *_a, **_k: context)
    monkeypatch.setattr("sandbox_executor.cli.run_flow_pipeline", lambda **_kwargs: {})
    args = argparse.Namespace(json=False, from_stage=None, checkpoint=None, skip_push=False)

    with pytest.raises(SystemExit) as exc_info:
        flow_command.run(args)

    assert exc_info.value.code == 1
    output = capsys.readouterr().out
    assert "execute: halted-needs-recut" in output
    assert "-> Error:" in output and reason in output
