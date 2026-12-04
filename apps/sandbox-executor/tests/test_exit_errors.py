from __future__ import annotations

import argparse
import importlib
from pathlib import Path

import pytest
from sandbox_executor import preflight, review_ensemble
from sandbox_executor.cli.commands import flow as flow_command
from sandbox_executor.cli.commands import review as review_command
from sandbox_executor.exit_errors import (
    CliRefusal,
    FlowRunLockRefused,
    HolonExitError,
    MissingAntigravitySessionError,
)
from sandbox_executor.flow import conflict_resolver_role, pipeline
from sandbox_executor.flow.conflict_resolver_attempt import MergeSnapshot
from sandbox_executor.flow.context import FlowContext, FlowStage
from sandbox_executor.flow.target_probe import TargetProbe
from sandbox_executor.launcher import mounts
from sandbox_executor.preflight_result import PreflightStatus

cli_main_module = importlib.import_module("sandbox_executor.cli.main")
_MISSING_SESSION = "Error: Missing Antigravity sandbox session directory on macOS.\nrerun this command."


def test_the_base_exception_defaults_to_exit_1_and_an_empty_message() -> None:
    refusal = HolonExitError()
    assert (refusal.exit_code, refusal.message, str(refusal)) == (1, "", "")
    assert HolonExitError("Error: x", exit_code=4).exit_code == 4


@pytest.mark.parametrize("subclass", [MissingAntigravitySessionError, FlowRunLockRefused, CliRefusal])
def test_every_refusal_is_a_holon_exit_error(subclass: type[HolonExitError]) -> None:
    assert isinstance(subclass("Error: x"), HolonExitError)


def _main_with_a_command_raising(monkeypatch: pytest.MonkeyPatch, refusal: HolonExitError) -> int | str | None:
    def raise_refusal(_args: argparse.Namespace) -> int:
        raise refusal

    parser = argparse.ArgumentParser(prog="holon")
    parser.set_defaults(_run=raise_refusal)
    monkeypatch.setattr(cli_main_module, "resolve_layered_configuration", lambda: None)
    monkeypatch.setattr(cli_main_module, "build_parser", lambda: parser)
    with pytest.raises(SystemExit) as exited:
        cli_main_module.main([])
    return exited.value.code


def test_main_prints_the_refusal_message_and_exits_with_its_code(monkeypatch, capsys) -> None:
    assert _main_with_a_command_raising(monkeypatch, CliRefusal("Error: boom")) == 1
    assert capsys.readouterr().err == "Error: boom\n"


def test_main_prints_nothing_for_an_empty_refusal(monkeypatch, capsys) -> None:
    assert _main_with_a_command_raising(monkeypatch, CliRefusal(exit_code=3)) == 3
    assert capsys.readouterr().err == ""


def test_the_flow_command_lets_a_refusal_through_its_broad_catch(monkeypatch, capsys) -> None:
    def refuse(_args: argparse.Namespace) -> None:
        raise CliRefusal("Error: Checkpoint file 'gone.json' does not exist.")

    monkeypatch.setattr(flow_command, "_resolve_checkpoint_and_intent", refuse)
    args = argparse.Namespace(max_review_iterations=None, ensemble_size=None)
    with pytest.raises(CliRefusal, match=r"gone\.json"):
        flow_command.run(args)
    assert "Error during flow execution" not in capsys.readouterr().err


def test_a_refusal_is_not_an_exception_so_broad_handlers_let_it_through() -> None:
    assert not issubclass(HolonExitError, Exception)


def test_a_refusal_keeps_the_sys_exit_code_it_replaces() -> None:
    refusal = CliRefusal("Error: x", exit_code=2)
    assert isinstance(refusal, SystemExit)
    assert (refusal.code, str(refusal)) == (2, "Error: x")


def test_a_missing_session_refusal_fails_only_that_reviewer(tmp_path: Path) -> None:
    def refuse(_agent: str) -> None:
        raise MissingAntigravitySessionError(_MISSING_SESSION)

    request = review_ensemble.ReviewRequest(str(tmp_path), "abc1234", "main", "t", "b", "diff", 1)
    result = review_ensemble.run_reviewer(
        request, 1, "antigravity-agent", "m", template_text="Review.", runner_factory=refuse
    )
    assert result.status == review_ensemble.ReviewerStatus.FAILED
    assert "MissingAntigravitySessionError" in (result.reason or "")


def test_the_review_command_lets_a_missing_session_refusal_through_unprefixed(monkeypatch, capsys) -> None:
    def refuse(*_args: object) -> None:
        raise MissingAntigravitySessionError(_MISSING_SESSION)

    monkeypatch.setattr(review_command, "_validate_review_args", lambda _args: True)
    monkeypatch.setattr(review_command, "default_branch_worktree_allowed", lambda *_args: True)
    monkeypatch.setattr(review_command.cli, "detect_holon_coherence", lambda value: value)
    monkeypatch.setattr(review_command.cli, "resolve_runner_and_model", lambda *_args: (_Value("a"), _Value("m")))
    monkeypatch.setattr(review_command, "_should_run_local_review", lambda _args: False)
    monkeypatch.setattr(review_command, "_run_container_review", refuse)
    with pytest.raises(MissingAntigravitySessionError):
        review_command.run(argparse.Namespace(agent="antigravity-agent", model="m"))
    assert capsys.readouterr().err == ""


def test_a_pipeline_stage_lets_a_missing_session_refusal_abort_the_flow(monkeypatch, tmp_path: Path) -> None:
    def refuse(_ctx: FlowContext) -> None:
        raise MissingAntigravitySessionError(_MISSING_SESSION)

    monkeypatch.setattr(pipeline, "run_intent_stage", refuse)
    engine = pipeline.PipelineEngine(FlowContext(repo_dir=str(tmp_path), dry_run=True))
    with pytest.raises(MissingAntigravitySessionError):
        engine.timed_execute_stage(FlowStage.INTENT)


class _Value:
    def __init__(self, value: str) -> None:
        self.value = value


def test_preflight_reports_a_missing_antigravity_session_as_not_logged_in(monkeypatch) -> None:
    def refuse(_agent: str) -> list[str]:
        raise MissingAntigravitySessionError(_MISSING_SESSION)

    monkeypatch.setattr(preflight, "_pre_runner_result", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(mounts, "get_agent_session_mounts", refuse)
    result = preflight.run_preflight_probe("antigravity-agent", "m", runner_fn=lambda *_a, **_k: None)
    assert result.status == PreflightStatus.NOT_LOGGED_IN
    assert "Missing Antigravity sandbox session directory on macOS" in result.output_excerpt


@pytest.mark.parametrize(
    ("refusal", "reason"),
    [
        (MissingAntigravitySessionError(_MISSING_SESSION), "dispatch failed: launcher aborted with exit code 1"),
        (CliRefusal(exit_code=2), "dispatch failed: launcher aborted with exit code 2"),
    ],
)
def test_the_conflict_resolver_reports_a_launcher_refusal_as_agent_failed(
    monkeypatch, tmp_path: Path, refusal: HolonExitError, reason: str
) -> None:
    def refuse(*_args: object, **_kwargs: object) -> int:
        raise refusal

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(conflict_resolver_role, "_dispatch_role", refuse)
    resolver = conflict_resolver_role._ConflictCodeResolver(FlowContext(agent="claude-agent", model="m"))
    probe = TargetProbe(target_ref="origin/main", target_sha="t", head_sha="h", merge_base="b", moved=True)
    before = MergeSnapshot(index="", untracked=frozenset(), head="h", merge_head="t")
    attempt = conflict_resolver_role._Try(str(tmp_path), ["app.py"], probe, "m", 1, before)
    assert resolver._dispatch(attempt) == {"verdict": "agent_failed", "reason": reason}
