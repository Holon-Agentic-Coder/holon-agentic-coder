from __future__ import annotations

import json
import os
import subprocess
from collections.abc import Callable, Mapping
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.base_ci_capacity import CapacityRerun
from sandbox_executor.base_ci_gate import BaseCiSeams
from sandbox_executor.base_ci_red_wait import (
    DEFAULT_RED_WAIT_SECONDS,
    RED_WAIT_ENV,
    polling_seams,
    red_wait_seconds_from_env,
)
from sandbox_executor.base_ci_wait_record import WaitingRecord
from sandbox_executor.cli.commands._flow_terminal import state_file_path
from sandbox_executor.cli.commands.flow import _flow_exit_code
from sandbox_executor.flow import FlowStage, PipelineEngine, StageStatus, pipeline, pipeline_base_ci
from sandbox_executor.flow.child_progress import HELD, mark_held_if_base_ci_blocked
from sandbox_executor.flow.github import ci_head_checks
from sandbox_executor.github_rate_limit_wait import GitHubRateLimitWait, RateLimitClock
from sandbox_executor.orchestration.slot_idle_causes import BASE_CI_WAIT, refusal_cause

from tests.flow.test_pipeline_base_ci_gate import HANDLER_STAGES, WAIT_KEY, StageRecorder, _engine, _seamed_gate
from tests.test_base_ci_gate import CANCELLED_CHECKS, GREEN_CHECKS, HEAD, PENDING_CHECKS, PLAN_BRANCH, FakeBase

RED_CHECKS = [
    {"name": "unit", "status": "completed", "conclusion": "failure", "suite_status": "completed", "run_id": "519"}
]
SLUG = "waits.for_main"


@pytest.fixture
def stages(monkeypatch: pytest.MonkeyPatch) -> StageRecorder:
    recorder = StageRecorder()
    for stage in HANDLER_STAGES:
        monkeypatch.setitem(PipelineEngine.STAGE_HANDLERS, stage, recorder.handler(stage, StageStatus.SUCCESS))
    monkeypatch.setattr(pipeline, "run_plan_stage", recorder.dispatcher(FlowStage.PLAN))
    monkeypatch.setattr(pipeline, "_dispatch_execute_stage", recorder.dispatcher(FlowStage.EXECUTE))
    monkeypatch.setattr(pipeline, "_back_up_uncommitted_worktree_edits", lambda *_a: None)
    monkeypatch.setattr(pipeline, "pre_run_guard_error", lambda *_a: None)
    monkeypatch.setattr(pipeline, "_resume_context_error", lambda *_a: None)
    monkeypatch.setattr(pipeline, "at_stage_boundary", lambda *_a: None)
    monkeypatch.setattr(pipeline, "hold_halted_pr", lambda *_a: None)
    monkeypatch.setattr(pipeline, "restore_starting_branch", lambda *_a: None)
    monkeypatch.setattr(pipeline, "finish_flow", lambda *_a: None)
    monkeypatch.setattr(pipeline, "approval_stands", lambda *_a: False)
    monkeypatch.setattr(pipeline, "save_checkpoint", lambda *_a: "")
    monkeypatch.setattr(pipeline, "validate_stage_ledger", lambda *_a: None)
    return recorder


@pytest.fixture
def engine_on(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[..., PipelineEngine]:
    def build(base: FakeBase, from_stage: FlowStage = FlowStage.PLAN, **intent: Any) -> PipelineEngine:

        def readings_of(repo_dir: str, head_checks: Any) -> BaseCiSeams:
            real_readings = polling_seams(repo_dir, head_checks)
            return replace(base.seams(), pending_seconds=real_readings.pending_seconds)

        monkeypatch.setattr(pipeline_base_ci, "polling_seams", readings_of)
        return _engine(tmp_path, monkeypatch, _seamed_gate(base), from_stage=from_stage, slug=SLUG, **intent)

    return build


def _waiting_record_of(engine: PipelineEngine) -> WaitingRecord:
    state_file = Path(state_file_path(engine.context.target_worktree, SLUG))
    return WaitingRecord(state_file)


def _gate_lines(engine: PipelineEngine) -> list[str]:
    return [line.partition("Base CI gate: ")[2] for line in engine.context.logs if "Base CI gate: " in line]


@pytest.mark.parametrize("from_stage", [FlowStage.PLAN, FlowStage.EXECUTE], ids=["started", "resumed"])
@pytest.mark.parametrize(
    ("first", "between"),
    [
        (RED_CHECKS, RED_CHECKS),
        (RED_CHECKS, PENDING_CHECKS),
        (RED_CHECKS, None),
        (CANCELLED_CHECKS, CANCELLED_CHECKS),
    ],
    ids=["stays-red", "ci-runs-again", "one-unreadable-answer", "cancelled"],
)
def test_a_flow_on_a_red_base_waits_and_goes_on_by_itself_once_the_base_is_green(
    stages: StageRecorder,
    engine_on: Callable[..., PipelineEngine],
    from_stage: FlowStage,
    first: list[dict[str, Any]],
    between: list[dict[str, Any]] | None,
) -> None:
    base = FakeBase([first, between, GREEN_CHECKS])
    engine = engine_on(base, from_stage)
    results = engine.run()
    planned = [FlowStage.PLAN] if from_stage == FlowStage.PLAN else []
    assert stages.ran[: len(planned) + 1] == [*planned, FlowStage.EXECUTE]
    assert stages.ran.count(FlowStage.PLAN) == len(planned)
    assert results["execute"].status == StageStatus.SUCCESS
    assert results["execute"].payload[WAIT_KEY] == 240.0
    assert base.sleeps == [120, 120]
    assert not _waiting_record_of(engine).path.exists()


def test_a_waiting_flow_logs_the_failing_check_and_its_run_at_each_reading(
    stages: StageRecorder, engine_on: Callable[..., PipelineEngine]
) -> None:
    engine = engine_on(FakeBase([RED_CHECKS, RED_CHECKS, GREEN_CHECKS]))
    engine.run()
    waiting_lines = [line for line in engine.context.logs if "waiting for the base to turn green" in line]
    assert len(waiting_lines) == 2
    assert all("base main a1b2c3d is failed: unit (run 519); " in line for line in waiting_lines)
    assert "at most 3600 s more" in waiting_lines[0]
    assert "at most 3480 s more" in waiting_lines[1]


@pytest.mark.parametrize(("configured", "limit"), [("300", 300), (None, DEFAULT_RED_WAIT_SECONDS)])
def test_a_base_that_stays_red_ends_the_flow_at_the_limit_with_the_reason_and_a_non_zero_code(
    stages: StageRecorder,
    engine_on: Callable[..., PipelineEngine],
    monkeypatch: pytest.MonkeyPatch,
    configured: str | None,
    limit: int,
) -> None:
    if configured is not None:
        monkeypatch.setenv(RED_WAIT_ENV, configured)
    base = FakeBase([RED_CHECKS])
    engine = engine_on(base)
    results = engine.run()
    assert stages.ran == [FlowStage.PLAN]
    assert sum(base.sleeps) == limit
    assert results["execute"].error == (
        f"base main a1b2c3d is failed after waiting {limit} s for it to turn green: unit"
    )
    assert _flow_exit_code(engine.context) == 1
    assert not _waiting_record_of(engine).path.exists()


def test_a_base_that_is_pending_at_the_limit_is_refused_with_the_whole_wait_in_the_reason(
    stages: StageRecorder, engine_on: Callable[..., PipelineEngine], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(RED_WAIT_ENV, "300")
    results = engine_on(FakeBase([RED_CHECKS, PENDING_CHECKS])).run()
    assert results["execute"].error == ("base main a1b2c3d is pending after waiting 300 s for it to turn green: unit")


def test_the_wait_is_recorded_with_its_reason_and_start_beside_the_state_file_of_the_flow(
    stages: StageRecorder, engine_on: Callable[..., PipelineEngine], monkeypatch: pytest.MonkeyPatch
) -> None:
    base = FakeBase([RED_CHECKS, RED_CHECKS, GREEN_CHECKS])
    recorded: list[dict[str, Any]] = []
    sleep = base.sleep

    def read_record_then_sleep(seconds: float) -> None:
        recorded.append(json.loads(_waiting_record_of(engine).path.read_text(encoding="utf-8")))
        sleep(seconds)

    monkeypatch.setattr(base, "sleep", read_record_then_sleep)
    engine = engine_on(base)
    engine.run()
    assert [row["reason"] for row in recorded] == ["base main a1b2c3d is failed: unit (run 519)"] * 2
    assert {row["pid"] for row in recorded} == {os.getpid()}
    assert len({row["waiting_since"] for row in recorded}) == 1
    assert datetime.strptime(recorded[0]["waiting_since"], "%Y-%m-%dT%H:%M:%SZ")


def test_a_record_that_cannot_be_written_does_not_end_the_wait(
    stages: StageRecorder, engine_on: Callable[..., PipelineEngine], tmp_path: Path
) -> None:
    (tmp_path / ".holon").write_text("no directory", encoding="utf-8")
    engine = engine_on(FakeBase([RED_CHECKS, GREEN_CHECKS]))
    engine.run()
    assert FlowStage.EXECUTE in stages.ran
    assert any("the wait could not be recorded in" in line for line in engine.context.logs)


def test_a_flow_that_repairs_the_base_starts_at_once(
    stages: StageRecorder, engine_on: Callable[..., PipelineEngine]
) -> None:
    base = FakeBase([RED_CHECKS])
    engine_on(base, repairs_base=True).run()
    assert stages.ran[:2] == [FlowStage.PLAN, FlowStage.EXECUTE]
    assert (base.sleeps, len(base.probed)) == ([], 1)


def test_a_child_on_a_red_plan_branch_is_held_at_once_without_a_wait(
    stages: StageRecorder, engine_on: Callable[..., PipelineEngine]
) -> None:
    base = FakeBase([RED_CHECKS])
    engine = engine_on(base, target_branch=PLAN_BRANCH, parent_intent_id="I-1-parent")
    results = engine.run()
    entry: dict[str, Any] = {}
    mark_held_if_base_ci_blocked(entry, results)
    assert (entry["status"], base.sleeps) == (HELD, [])
    assert [line.rpartition("; ")[2] for line in _gate_lines(engine)] == ["refusing"]


def test_a_limit_of_zero_refuses_a_red_base_at_once(
    stages: StageRecorder, engine_on: Callable[..., PipelineEngine], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(RED_WAIT_ENV, "0")
    base = FakeBase([RED_CHECKS])
    engine = engine_on(base)
    results = engine.run()
    assert (stages.ran, base.sleeps, len(base.probed)) == ([FlowStage.PLAN], [], 1)
    assert results["execute"].error == "base main a1b2c3d is failed: unit"
    assert _gate_lines(engine) == ["base main a1b2c3d is failed: unit; refusing"]


def test_the_log_of_a_wait_says_refusing_only_once_the_flow_is_refused(
    stages: StageRecorder, engine_on: Callable[..., PipelineEngine], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(RED_WAIT_ENV, "120")
    engine = engine_on(FakeBase([RED_CHECKS]))
    engine.run()
    first, *_, last = _gate_lines(engine)
    assert first == "base main a1b2c3d is failed: unit; waiting"
    assert [line for line in _gate_lines(engine) if "refusing" in line] == [last]
    assert refusal_cause(f"Base CI gate: {last}", "") == BASE_CI_WAIT


def test_a_used_up_github_quota_does_not_stretch_the_wait_past_its_limit(
    stages: StageRecorder, engine_on: Callable[..., PipelineEngine], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(RED_WAIT_ENV, "300")
    base = FakeBase([RED_CHECKS])
    asked: list[list[str]] = []
    refusal = "API rate limit exceeded\nx-ratelimit-remaining: 0\nx-ratelimit-reset: 900\nx-ratelimit-resource: core"

    def refused(argv: list[str], **_options: Any) -> subprocess.CompletedProcess[str]:
        asked.append(argv)
        return subprocess.CompletedProcess(argv, 1, "", refusal)

    gh = GitHubRateLimitWait(refused, RateLimitClock(now=lambda: base.now, sleep=base.sleep))
    first_reading = base.probe

    def probe(sha: str) -> list[dict[str, Any]] | None:
        return None if base.probed and gh(["gh", "api"]).returncode else first_reading(sha)

    monkeypatch.setattr(base, "probe", probe)
    results = engine_on(base).run()
    assert asked and sum(base.sleeps) == 300
    assert results["execute"].error == "base main a1b2c3d is unreadable after waiting 300 s for it to turn green"


@pytest.mark.parametrize("raw", ["-1", "abc", ""])
def test_an_invalid_limit_keeps_the_default(raw: str) -> None:
    assert red_wait_seconds_from_env({RED_WAIT_ENV: raw}) == DEFAULT_RED_WAIT_SECONDS


def test_the_readings_of_one_wait_rerun_a_capacity_cancelled_run_only_once(monkeypatch: pytest.MonkeyPatch) -> None:
    cancelled = {**CANCELLED_CHECKS[0], "run_id": "900", "check_run_id": 1}
    cancelled_again = {**cancelled, "check_run_id": 2}
    answers = [[cancelled], [cancelled_again], [cancelled_again]]
    reruns: list[str] = []

    def no_step_ran(_check: Mapping[str, Any]) -> bool:
        return True

    def rerun(run_id: str) -> bool:
        reruns.append(run_id)
        return True

    monkeypatch.setattr(ci_head_checks, "gh_head_checks_probe", lambda _repo_dir: lambda _sha: answers.pop(0))
    monkeypatch.setattr(ci_head_checks, "capacity_rerun", lambda _repo_dir: CapacityRerun(no_step_ran, rerun))
    probe = polling_seams("/repo", ci_head_checks).probe
    assert probe is not None
    for _reading in range(3):
        probe(HEAD)
    assert reruns == ["900"]
