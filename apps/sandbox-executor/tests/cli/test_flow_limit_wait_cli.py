from __future__ import annotations

import argparse
from typing import Any

import pytest
from sandbox_executor import cli
from sandbox_executor.cli.commands import flow as flow_command
from sandbox_executor.flow import FlowContext, FlowStage, StageResult, StageStatus
from sandbox_executor.flow_limits import FlowLimits, current_flow_limits


def _flow_args(*argv: str) -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    flow_command.register(parser.add_subparsers())
    return parser.parse_args(["flow", *argv])


def _pipeline_leaving(monkeypatch: pytest.MonkeyPatch, result: StageResult) -> list[FlowLimits]:
    context = FlowContext()
    seen: list[FlowLimits] = []

    def run_flow_pipeline(context: FlowContext, **_options: Any) -> dict[str, Any]:
        seen.append(current_flow_limits())
        context.stage_results[result.stage.value] = result
        return {}

    monkeypatch.setattr(flow_command, "_resolve_checkpoint_and_intent", lambda _args: (context, {}, "a", "m"))
    for helper in ("_check_skip_push", "ensure_flow_worktree", "redirect_default_branch_target"):
        monkeypatch.setattr(flow_command, helper, lambda *_args: None)
    monkeypatch.setattr(flow_command, "_check_dry_run_and_preflight", lambda *_args: None)
    monkeypatch.setattr(flow_command, "_build_flow_context", lambda _args, ctx, *_rest: ctx)
    monkeypatch.setattr(flow_command, "_report_flow_summary", lambda *_args: None)
    monkeypatch.setattr(cli, "run_flow_pipeline", run_flow_pipeline)
    return seen


def _exit_code(args: argparse.Namespace) -> object:
    with pytest.raises(SystemExit) as exc_info:
        flow_command.run(args)
    return exc_info.value.code


def _execute(status: StageStatus, payload: dict[str, Any] | None = None) -> StageResult:
    return StageResult(stage=FlowStage.EXECUTE, status=status, payload=payload or {})


def test_flags_default_to_the_previous_behaviour() -> None:
    args = _flow_args()
    assert args.no_fallback is False
    assert args.max_transient_retries == 2


def test_negative_transient_retry_cap_is_refused(capsys: pytest.CaptureFixture[str]) -> None:
    assert _exit_code(_flow_args("--max-transient-retries", "-1")) == 1
    assert "Error: --max-transient-retries must be at least 0." in capsys.readouterr().err


def test_flags_apply_for_the_run_and_are_restored_after(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _pipeline_leaving(monkeypatch, _execute(StageStatus.SUCCESS))
    assert _exit_code(_flow_args("--no-fallback", "--max-transient-retries", "5")) == 0
    assert seen == [FlowLimits(no_fallback=True, max_transient_retries=5)]
    assert current_flow_limits() == FlowLimits()


def test_deferred_usage_limit_exits_with_code_3(monkeypatch: pytest.MonkeyPatch) -> None:
    _pipeline_leaving(monkeypatch, _execute(StageStatus.FAILED, {"limit_wait": {"status": "deferred"}}))
    assert _exit_code(_flow_args()) == 3


def test_plain_failure_still_exits_with_code_1(monkeypatch: pytest.MonkeyPatch) -> None:
    _pipeline_leaving(monkeypatch, _execute(StageStatus.FAILED))
    assert _exit_code(_flow_args()) == 1
