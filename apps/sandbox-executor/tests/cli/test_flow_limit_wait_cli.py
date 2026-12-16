from __future__ import annotations

import argparse
from typing import Any

import pytest
from sandbox_executor.cli.commands import flow as flow_command
from sandbox_executor.flow.context import FlowContext, FlowStage, StageResult, StageStatus
from sandbox_executor.flow.limit_wait import LIMIT_WAIT_KEY
from sandbox_executor.flow_limits import LIMIT_WAIT_MAX_SECONDS_ENV, FlowLimits, active_flow_limits


def _parse(*argv: str) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="holon")
    flow_command.register(parser.add_subparsers())
    return parser.parse_args(["flow", *argv])


class _StubbedPipeline:
    def __init__(self, *results: StageResult) -> None:
        self.results = results
        self.limits_seen: list[FlowLimits] = []

    def __call__(self, context: FlowContext, **_kwargs: Any) -> dict[str, Any]:
        self.limits_seen.append(active_flow_limits())
        for result in self.results:
            context.stage_results[result.stage.value] = result
        return context.to_dict()


def _run_flow(monkeypatch: pytest.MonkeyPatch, args: argparse.Namespace, pipeline: _StubbedPipeline) -> int:
    context = FlowContext(dry_run=True)
    monkeypatch.setattr(flow_command, "_resolve_checkpoint_and_intent", lambda _args: (context, {}, "a", "m"))
    monkeypatch.setattr(flow_command, "_check_skip_push", lambda *_args: None)
    monkeypatch.setattr(flow_command, "ensure_flow_worktree", lambda *_args: None)
    monkeypatch.setattr(flow_command, "_check_dry_run_and_preflight", lambda *_args: None)
    monkeypatch.setattr(flow_command, "redirect_default_branch_target", lambda *_args: None)
    monkeypatch.setattr(flow_command, "_build_flow_context", lambda *_args: context)
    monkeypatch.setattr(flow_command, "_report_flow_summary", lambda *_args: None)
    monkeypatch.setattr(flow_command.cli, "run_flow_pipeline", pipeline)
    with pytest.raises(SystemExit) as exited:
        flow_command.run(args)
    assert isinstance(exited.value.code, int)
    return exited.value.code


def _failed_plan(limit_wait: dict[str, Any] | None = None) -> StageResult:
    payload = {LIMIT_WAIT_KEY: limit_wait} if limit_wait is not None else {}
    return StageResult(stage=FlowStage.PLAN, status=StageStatus.FAILED, payload=payload)


def test_defaults_parse_to_fallback_on_and_three_transient_retries() -> None:
    args = _parse()
    assert (args.no_fallback, args.max_transient_retries) == (False, 3)


def test_flags_reach_the_active_flow_limits_only_during_the_pipeline(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(LIMIT_WAIT_MAX_SECONDS_ENV, "900")
    pipeline = _StubbedPipeline(StageResult(stage=FlowStage.PLAN, status=StageStatus.SUCCESS))
    code = _run_flow(monkeypatch, _parse("--no-fallback", "--max-transient-retries", "1"), pipeline)
    assert code == 0
    assert pipeline.limits_seen == [FlowLimits(no_fallback=True, max_transient_retries=1, limit_wait_max_seconds=900)]
    assert active_flow_limits() == FlowLimits()


def test_negative_transient_retries_exit_1(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture) -> None:
    pipeline = _StubbedPipeline()
    assert _run_flow(monkeypatch, _parse("--max-transient-retries", "-1"), pipeline) == 1
    assert "--max-transient-retries must be at least 0" in capsys.readouterr().err
    assert pipeline.limits_seen == []


def test_reset_beyond_the_window_exits_3(monkeypatch: pytest.MonkeyPatch) -> None:
    marker = {"status": "beyond_window", "resume_after": "2026-12-17T00:01:00Z", "max_wait_seconds": 3600}
    assert _run_flow(monkeypatch, _parse(), _StubbedPipeline(_failed_plan(marker))) == 3


def test_ordinary_failure_and_no_reset_halt_still_exit_1(monkeypatch: pytest.MonkeyPatch) -> None:
    assert _run_flow(monkeypatch, _parse(), _StubbedPipeline(_failed_plan())) == 1
    no_reset = _failed_plan({"status": "no_reset_time", "resume_after": None})
    assert _run_flow(monkeypatch, _parse(), _StubbedPipeline(no_reset)) == 1
