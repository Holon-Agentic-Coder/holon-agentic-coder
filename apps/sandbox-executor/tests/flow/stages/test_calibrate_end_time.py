from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.flow.context import FlowContext, StageStatus
from sandbox_executor.flow.github.ci_reverify import GREEN, RED
from sandbox_executor.flow.stage5 import Stage5Outcome
from sandbox_executor.flow.stages import calibrate

TIMESTAMP_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
START_TIME = "2026-12-20T15:00:00Z"


class _FakeUtcClock:
    def __init__(self, initial: datetime) -> None:
        self._current = initial

    def now(self, tz: Any = None) -> datetime:
        return self._current if tz is None else self._current.astimezone(tz)

    def advance(self, seconds: int) -> str:
        self._current += timedelta(seconds=seconds)
        return self._current.strftime(TIMESTAMP_FORMAT)


def _make_fake_datetime(clock: _FakeUtcClock) -> type:
    class _FakeDatetime:
        @classmethod
        def now(cls, tz: Any = None) -> datetime:
            return clock.now(tz)

    return _FakeDatetime


def _build_context(tmp_path: Path) -> FlowContext:
    return FlowContext(
        repo_dir=str(tmp_path),
        execution_branch="I-100-intent/P-200-plan/E-300-exec/_",
        plan_branch="I-100-intent/P-200-plan/_",
        calibrated_branch="I-100-intent/P-200-plan/E-300-exec/calibrated",
        dry_run=False,
    )


def _build_outcome() -> Stage5Outcome:
    return Stage5Outcome(
        report_dict={"evaluated_commit_sha": "abc1234"},
        promoted_candidates=[],
    )


def _run_finish_with_advancing_clock(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    verdict: str,
) -> tuple[FlowContext, Any, dict[str, str]]:
    clock = _FakeUtcClock(datetime(2026, 12, 20, 15, 0, 10, tzinfo=UTC))
    timestamps: dict[str, str] = {}

    def fake_publish(_context: FlowContext) -> bool:
        timestamps["publish"] = clock.advance(15)
        return True

    def fake_settle(_context: FlowContext, **_kwargs: Any) -> tuple[None, None]:
        timestamps["settle"] = clock.advance(10)
        return None, None

    def fake_final_head_ci(
        _context: FlowContext,
        _pushed: bool,
        _follow_up: dict[str, Any] | None,
    ) -> dict[str, Any]:
        timestamps["final_head_ci"] = clock.advance(20)
        return {"state": "success" if verdict == GREEN else "failed"}

    def fake_reverify(
        _context: FlowContext,
        _repo_dir: str,
        _record: dict[str, Any],
        _pushed: bool,
    ) -> dict[str, Any]:
        timestamps["reverify"] = clock.advance(5)
        return {"verdict": verdict, "report": f"CI is {verdict} on final head abc1234."}

    monkeypatch.setattr(calibrate, "datetime", _make_fake_datetime(clock))
    monkeypatch.setattr(calibrate, "publish_calibration", fake_publish)
    monkeypatch.setattr(calibrate, "_supersede_stale_warning", lambda *_args, **_kwargs: {})
    monkeypatch.setattr(calibrate, "_settle_deferred_head", fake_settle)
    monkeypatch.setattr(calibrate, "_final_head_ci", fake_final_head_ci)
    monkeypatch.setattr(calibrate, "format_final_head_ci", lambda _record: "final head ci")
    monkeypatch.setattr(calibrate, "reverify_and_report", fake_reverify)

    context = _build_context(tmp_path)
    result = calibrate._finish_calibration(context, START_TIME, _build_outcome(), "abc1234", None)
    return context, result, timestamps


def test_finish_calibration_end_time_not_earlier_than_publish_or_ci_on_success(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    context, result, timestamps = _run_finish_with_advancing_clock(monkeypatch, tmp_path, GREEN)

    assert result.status == StageStatus.SUCCESS
    assert result.end_time is not None
    assert result.end_time >= timestamps["publish"]
    assert result.end_time >= timestamps["settle"]
    assert result.end_time >= timestamps["final_head_ci"]
    assert result.end_time >= timestamps["reverify"]
    assert context.stage_results["calibrate"].end_time == result.end_time


def test_finish_calibration_end_time_not_earlier_than_publish_or_ci_on_red_verdict(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    context, result, timestamps = _run_finish_with_advancing_clock(monkeypatch, tmp_path, RED)

    assert result.status == StageStatus.FAILED
    assert result.end_time is not None
    assert result.end_time >= timestamps["publish"]
    assert result.end_time >= timestamps["settle"]
    assert result.end_time >= timestamps["final_head_ci"]
    assert result.end_time >= timestamps["reverify"]
    assert context.stage_results["calibrate"].end_time == result.end_time
