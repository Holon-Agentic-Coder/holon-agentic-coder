from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.budgets import StageTimer, active_stage_timer
from sandbox_executor.flow import FlowContext, StageStatus, run_calibrate_stage
from sandbox_executor.flow.limit_wait import (
    BEYOND_WINDOW,
    LIMIT_WAIT_KEY,
    NO_RESET_TIME,
    REPEATED_RESET,
    WAITING,
    LimitClock,
    limit_parked_exit_code,
)
from sandbox_executor.flow.stages import calibrate_limit_wait
from sandbox_executor.flow_limits import FlowLimits, flow_limits_scope
from sandbox_executor.ledger import read_merged_text
from sandbox_executor.quota_park import CALIBRATE_STAGE, PARKED_QUOTA
from sandbox_executor.quota_park import PAYLOAD_KEY as QUOTA_PARK_KEY

from tests.calibrate_scenarios import patch_stage5_calibration
from tests.flow.stages.test_calibrate import TestStage5PromotedArtifactsCommit as _Stage5RepoSetup
from tests.flow.stages.test_calibrate import _FakeReport
from tests.process_helpers import checked_git

EXECUTION_BRANCH = "I-100-intent/P-200-plan/E-300-exec/_"
CALIBRATED_BRANCH = "I-100-intent/P-200-plan/E-300-exec/calibrated"
PLAN_BRANCH = "I-100-intent/P-200-plan/_"
NOW = datetime(2026, 12, 1, 6, 0, tzinfo=UTC)


def _setup_context(tmp_path: Path, model: str = "claude-fable-5-2") -> FlowContext:
    _Stage5RepoSetup._setup_repo(tmp_path, EXECUTION_BRANCH)
    return FlowContext(
        repo_dir=str(tmp_path),
        agent="claude-agent",
        model=model,
        execution_branch=EXECUTION_BRANCH,
        plan_branch=PLAN_BRANCH,
        dry_run=False,
        skip_push=True,
    )


def _write_calibration_report(tmp_path: Path) -> _FakeReport:
    checked_git(tmp_path, "checkout", "-q", "-B", CALIBRATED_BRANCH)
    (tmp_path / "plans").mkdir(exist_ok=True)
    (tmp_path / "plans" / "P-200-plan_calibration.md").write_text("# Calibration\n", encoding="utf-8")
    checked_git(tmp_path, "add", "plans")
    checked_git(tmp_path, "commit", "-q", "-m", "calibration report")
    return _FakeReport(CALIBRATED_BRANCH)


def _ledger_rows(tmp_path: Path) -> list[str]:
    ledger = tmp_path / "holon-knowledge" / "ledger" / "executions.jsonl"
    return [line for line in (read_merged_text(str(ledger)) or "").splitlines() if line.strip()]


def test_account_limit_inside_window_waits_and_resumes_without_duplicates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx = _setup_context(tmp_path)
    checkpoint = tmp_path / "flow_checkpoint.json"
    ctx.checkpoint_path = str(checkpoint)
    # why: 20 minutes exceeds the 900s reviewer ceiling, proving HOLON_LIMIT_WAIT_MAX_SECONDS governs calibration.
    monkeypatch.setenv("HOLON_REVIEW_QUOTA_WAIT_SECONDS", "60")
    sleeps: list[float] = []
    checkpoints_during_sleep: list[dict[str, Any]] = []

    def record_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        checkpoints_during_sleep.append(json.loads(checkpoint.read_text(encoding="utf-8")))

    monkeypatch.setattr(calibrate_limit_wait, "_DEFAULT_LIMIT_CLOCK", LimitClock(now=lambda: NOW, sleep=record_sleep))
    calls: list[dict[str, Any]] = []

    def fake_run_calibrate(**kwargs: Any) -> _FakeReport:
        calls.append(dict(kwargs))
        if len(calls) == 1:
            raise RuntimeError("You've hit your session limit - resets in 20 minutes")
        return _write_calibration_report(tmp_path)

    patch_stage5_calibration(monkeypatch, fake_run_calibrate, lambda *a, **k: [])
    with flow_limits_scope(FlowLimits(limit_wait_max_seconds=3600)):
        result = run_calibrate_stage(ctx)

    assert result.status == StageStatus.SUCCESS
    assert len(calls) == 2
    assert len(sleeps) == 1
    assert sleeps[0] == pytest.approx(1260.0)
    assert len(checkpoints_during_sleep) == 1
    waiting_stage = checkpoints_during_sleep[0]["context"]["stage_results"]["calibrate"]
    assert waiting_stage["status"] == StageStatus.WAITING_FOR_LIMIT.value
    assert waiting_stage["payload"][QUOTA_PARK_KEY]["status"] == PARKED_QUOTA
    assert waiting_stage["payload"][LIMIT_WAIT_KEY]["status"] == WAITING
    assert waiting_stage["payload"][LIMIT_WAIT_KEY]["resume_after"] == "2026-12-01T06:21:00Z"
    assert any("Stage calibrate parked_quota:" in line for line in ctx.logs)
    assert any("Usage limit:" in line and "HOLON_LIMIT_WAIT_MAX_SECONDS=3600" in line for line in ctx.logs)
    assert any("Usage limit reset passed; resuming stage calibrate" in line for line in ctx.logs)
    commits = checked_git(tmp_path, "log", "--format=%s", CALIBRATED_BRANCH).splitlines()
    assert commits.count("calibration report") == 1
    rows = _ledger_rows(tmp_path)
    assert len(rows) == 1
    assert "ACT-RECON-1" in rows[0]


def test_the_wait_for_an_account_reset_leaves_the_stage_budget_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx = _setup_context(tmp_path)
    monotonic_seconds = 0.0
    remaining_before_the_wait: list[float | None] = []

    def advance_the_clock(seconds: float) -> None:
        nonlocal monotonic_seconds
        remaining_before_the_wait.append(timer.remaining())
        monotonic_seconds += seconds

    timer = StageTimer("calibrate", 600, clock=lambda: monotonic_seconds)
    monkeypatch.setattr(
        calibrate_limit_wait, "_DEFAULT_LIMIT_CLOCK", LimitClock(now=lambda: NOW, sleep=advance_the_clock)
    )
    calls = 0

    def fake_run_calibrate(**_kwargs: Any) -> _FakeReport:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("You've hit your session limit - resets in 20 minutes")
        return _write_calibration_report(tmp_path)

    patch_stage5_calibration(monkeypatch, fake_run_calibrate, lambda *a, **k: [])
    with flow_limits_scope(FlowLimits(limit_wait_max_seconds=3600)), active_stage_timer(timer):
        result = run_calibrate_stage(ctx)

    assert result.status == StageStatus.SUCCESS
    assert monotonic_seconds == pytest.approx(1260.0)
    assert remaining_before_the_wait == [600]
    assert timer.remaining() == 600
    assert not timer.breached()


@pytest.mark.parametrize(
    "error_message",
    [
        "review: the message You've hit your session limit - resets in 20 minutes is not tested",
        'assertion failed: expected "You\'ve hit your session limit - resets in 20 minutes"',
        "You've hit your session limit - resets in 20 minutes\nTypeError: report is None",
        "git push failed for 'I-9-hac-usage-limit-rule/P-9-weekly-limit/E-9/_': remote rejected",
        "fatal: couldn't find remote ref I-9-hac-usage-limit-rule",
    ],
)
def test_a_calibration_error_that_only_mentions_a_limit_neither_waits_nor_parks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error_message: str
) -> None:
    ctx = _setup_context(tmp_path)
    sleeps: list[float] = []
    monkeypatch.setattr(calibrate_limit_wait, "_DEFAULT_LIMIT_CLOCK", LimitClock(now=lambda: NOW, sleep=sleeps.append))
    calls = 0

    def fake_run_calibrate(**_kwargs: Any) -> _FakeReport:
        nonlocal calls
        calls += 1
        raise RuntimeError(error_message)

    patch_stage5_calibration(monkeypatch, fake_run_calibrate, lambda *a, **k: [])
    with flow_limits_scope(FlowLimits(limit_wait_max_seconds=3600)):
        failed = run_calibrate_stage(ctx)

    assert failed.status == StageStatus.FAILED
    assert calls == 1
    assert sleeps == []
    assert QUOTA_PARK_KEY not in failed.payload
    assert LIMIT_WAIT_KEY not in failed.payload


def test_account_limit_beyond_window_halts_with_exit_code_3_and_can_resume(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx = _setup_context(tmp_path)
    sleeps: list[float] = []
    monkeypatch.setattr(calibrate_limit_wait, "_DEFAULT_LIMIT_CLOCK", LimitClock(now=lambda: NOW, sleep=sleeps.append))
    attempts = 0

    def fake_run_calibrate(**_kwargs: Any) -> _FakeReport:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("You've hit your session limit - resets in 2 hours")
        return _write_calibration_report(tmp_path)

    patch_stage5_calibration(monkeypatch, fake_run_calibrate, lambda *a, **k: [])
    with flow_limits_scope(FlowLimits(limit_wait_max_seconds=1800)):
        halted = run_calibrate_stage(ctx)

    assert halted.status == StageStatus.FAILED
    assert sleeps == []
    assert halted.payload[QUOTA_PARK_KEY]["status"] == PARKED_QUOTA
    assert halted.payload[QUOTA_PARK_KEY]["stage"] == CALIBRATE_STAGE
    assert halted.payload[LIMIT_WAIT_KEY]["status"] == BEYOND_WINDOW
    assert limit_parked_exit_code([halted]) == 3
    assert "2026-12-01T08:01:00Z" in (halted.error or "")
    assert "--from-stage calibrate" in (halted.error or "")
    assert _ledger_rows(tmp_path) == []

    resumed_ctx = FlowContext.from_dict(ctx.to_dict())
    with flow_limits_scope(FlowLimits(limit_wait_max_seconds=1800)):
        resumed = run_calibrate_stage(resumed_ctx)

    assert resumed.status == StageStatus.SUCCESS
    assert attempts == 2


@pytest.mark.parametrize(
    ("error_message", "expected_fragment"),
    [
        ("You've hit your weekly limit", "named no reset time"),
        ("You've hit your session limit - resets 5:40pm (IST)", "unknown timezone 'IST'"),
        ("You've hit your session limit - resets 2026-12-28T09:00 IST", "unknown timezone 'IST'"),
    ],
)
def test_account_limit_without_readable_reset_halts_and_can_resume(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error_message: str, expected_fragment: str
) -> None:
    ctx = _setup_context(tmp_path)
    sleeps: list[float] = []
    monkeypatch.setattr(calibrate_limit_wait, "_DEFAULT_LIMIT_CLOCK", LimitClock(now=lambda: NOW, sleep=sleeps.append))
    attempts = 0

    def fake_run_calibrate(**_kwargs: Any) -> _FakeReport:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError(error_message)
        return _write_calibration_report(tmp_path)

    patch_stage5_calibration(monkeypatch, fake_run_calibrate, lambda *a, **k: [])
    with flow_limits_scope(FlowLimits(limit_wait_max_seconds=3600)):
        halted = run_calibrate_stage(ctx)

    assert halted.status == StageStatus.FAILED
    assert sleeps == []
    assert halted.payload[QUOTA_PARK_KEY]["status"] == PARKED_QUOTA
    assert halted.payload[LIMIT_WAIT_KEY]["status"] == NO_RESET_TIME
    assert limit_parked_exit_code([halted]) is None
    assert expected_fragment in (halted.error or "")
    assert "--from-stage calibrate" in (halted.error or "")
    assert _ledger_rows(tmp_path) == []

    resumed_ctx = FlowContext.from_dict(ctx.to_dict())
    with flow_limits_scope(FlowLimits(limit_wait_max_seconds=3600)):
        resumed = run_calibrate_stage(resumed_ctx)

    assert resumed.status == StageStatus.SUCCESS
    assert attempts == 2


def test_model_limit_in_calibration_still_steps_down_without_waiting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    ctx = _setup_context(tmp_path, model="claude-fable-5-2")
    sleeps: list[float] = []
    monkeypatch.setattr(calibrate_limit_wait, "_DEFAULT_LIMIT_CLOCK", LimitClock(now=lambda: NOW, sleep=sleeps.append))
    seen_models: list[str] = []

    def fake_run_calibrate(**kwargs: Any) -> _FakeReport:
        seen_models.append(str(kwargs.get("evaluating_model")))
        if len(seen_models) == 1:
            raise RuntimeError("You've reached your Fable 5 limit. Run /usage-credits to continue")
        return _write_calibration_report(tmp_path)

    patch_stage5_calibration(monkeypatch, fake_run_calibrate, lambda *a, **k: [])
    with flow_limits_scope(FlowLimits(limit_wait_max_seconds=3600)):
        result = run_calibrate_stage(ctx)

    assert result.status == StageStatus.SUCCESS
    assert sleeps == []
    assert seen_models == ["claude-fable-5-2", "claude-opus-5-6"]
    assert ctx.model == "claude-opus-5-6"


def test_account_limit_unsafe_retry_halts_without_waiting_status_or_no_reset_claim(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx = _setup_context(tmp_path)
    sleeps: list[float] = []
    monkeypatch.setattr(calibrate_limit_wait, "_DEFAULT_LIMIT_CLOCK", LimitClock(now=lambda: NOW, sleep=sleeps.append))

    def fake_run_calibrate(**_kwargs: Any) -> _FakeReport:
        _write_calibration_report(tmp_path)
        raise RuntimeError("You've hit your session limit - resets in 20 minutes")

    patch_stage5_calibration(monkeypatch, fake_run_calibrate, lambda *a, **k: [])
    with flow_limits_scope(FlowLimits(limit_wait_max_seconds=3600)):
        halted = run_calibrate_stage(ctx)

    assert halted.status == StageStatus.FAILED
    assert sleeps == []
    assert halted.payload[QUOTA_PARK_KEY]["status"] == PARKED_QUOTA
    assert halted.payload[LIMIT_WAIT_KEY]["status"] == calibrate_limit_wait._UNSAFE_RETRY
    assert halted.payload[LIMIT_WAIT_KEY]["resume_after"] == "2026-12-01T06:21:00Z"
    assert limit_parked_exit_code([halted]) is None
    assert "named no reset time" not in (halted.error or "")
    assert "2026-12-01T06:21:00Z" in (halted.error or "")
    assert "not safe to wait" in (halted.error or "")
    assert "--from-stage calibrate" in (halted.error or "")


def test_account_limit_after_model_step_down_resumes_on_stepped_down_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    ctx = _setup_context(tmp_path, model="claude-fable-5-2")
    sleeps: list[float] = []
    monkeypatch.setattr(calibrate_limit_wait, "_DEFAULT_LIMIT_CLOCK", LimitClock(now=lambda: NOW, sleep=sleeps.append))
    seen_models: list[str] = []

    def fake_run_calibrate(**kwargs: Any) -> _FakeReport:
        seen_models.append(str(kwargs.get("evaluating_model")))
        if len(seen_models) == 1:
            raise RuntimeError("You've reached your Fable 5 limit. Run /usage-credits to continue")
        if len(seen_models) == 2:
            raise RuntimeError("You've hit your session limit - resets in 20 minutes")
        return _write_calibration_report(tmp_path)

    patch_stage5_calibration(monkeypatch, fake_run_calibrate, lambda *a, **k: [])
    with flow_limits_scope(FlowLimits(limit_wait_max_seconds=3600)):
        result = run_calibrate_stage(ctx)

    assert result.status == StageStatus.SUCCESS
    assert len(sleeps) == 1
    assert seen_models == ["claude-fable-5-2", "claude-opus-5-6", "claude-opus-5-6"]
    assert ctx.model == "claude-opus-5-6"


def test_account_limit_with_repeated_relative_resets_waits_once_and_halts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx = _setup_context(tmp_path)
    clock_now = [NOW]
    sleeps: list[float] = []

    def advance_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        clock_now[0] = clock_now[0] + timedelta(seconds=seconds)

    monkeypatch.setattr(
        calibrate_limit_wait, "_DEFAULT_LIMIT_CLOCK", LimitClock(now=lambda: clock_now[0], sleep=advance_sleep)
    )
    attempts = 0

    def fake_run_calibrate(**_kwargs: Any) -> _FakeReport:
        nonlocal attempts
        attempts += 1
        raise RuntimeError("You've hit your session limit. Try again in 30s")

    patch_stage5_calibration(monkeypatch, fake_run_calibrate, lambda *a, **k: [])
    with flow_limits_scope(FlowLimits(limit_wait_max_seconds=3600)):
        halted = run_calibrate_stage(ctx)

    assert halted.status == StageStatus.FAILED
    assert attempts == 2
    assert len(sleeps) == 1
    assert sleeps[0] == pytest.approx(90.0)
    assert halted.payload[QUOTA_PARK_KEY]["status"] == PARKED_QUOTA
    assert halted.payload[QUOTA_PARK_KEY]["resume_after"] == "2026-12-01T06:03:00Z"
    assert halted.payload[LIMIT_WAIT_KEY]["status"] == REPEATED_RESET
    assert "2026-12-01T06:03:00Z" in (halted.error or "")
    assert "--from-stage calibrate" in (halted.error or "")
    assert _ledger_rows(tmp_path) == []
    assert CALIBRATED_BRANCH not in checked_git(tmp_path, "branch", "--list")
