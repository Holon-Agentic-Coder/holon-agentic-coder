from __future__ import annotations

import subprocess
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.flow.calibrate_retry import (
    CALIBRATE_MAX_ATTEMPTS,
    CalibrateFailure,
    CalibrationRetriesExhausted,
    RetryKind,
    call_with_retries,
    classify_calibrate_error,
)
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.stages.calibrate_step_down import (
    _STEP_DOWNS_KEY,
    _step_down_calibration_model,
    _step_down_payload,
)
from sandbox_executor.flow_limits import FlowLimits, flow_limits_scope
from sandbox_executor.model_tiers import fallback_ladder
from sandbox_executor.preflight_cooldown import model_marker_path

from tests.flow.sleep_patch import scoped_sleep_patch
from tests.test_provider_limits import FABLE_LIMIT, SESSION_LIMIT, SIX_MESSAGES

NOW = datetime(2026, 11, 23, 8, 0, tzinfo=UTC)
CEILING = 900.0
QUOTA_WITH_RESET = "usage limit reached, resets in 2 minutes"
QUOTA_WITHOUT_RESET = "usage limit reached"
ACCOUNT_WIDE_QUOTA = "Your credit balance is too low to access the Anthropic API"
EXECUTION_BRANCH = "I-100-intent/P-200-plan/E-300-exec/_"
NEXT_RUNG = "claude-sonnet-4-6"
SENTINEL = object()


@contextmanager
def _scoped_sleep() -> Iterator[list[float]]:
    sleeps: list[float] = []
    with scoped_sleep_patch("sandbox_executor.flow.calibrate_retry", sleep=sleeps.append):
        yield sleeps


@pytest.fixture
def sleeps() -> Iterator[list[float]]:
    with _scoped_sleep() as recorded:
        yield recorded


class _QuotaThenSuccess:
    def __init__(self, failures: int, text: str = QUOTA_WITH_RESET) -> None:
        self.failures = failures
        self.text = text
        self.calls: list[dict[str, Any]] = []

    def __call__(self, **kwargs: Any) -> Any:
        self.calls.append(dict(kwargs))
        if len(self.calls) <= self.failures:
            raise RuntimeError(self.text)
        return SENTINEL


class _Hook:
    def __init__(self, replacement: str | None) -> None:
        self.replacement = replacement
        self.failures: list[CalibrateFailure] = []

    def __call__(self, failure: CalibrateFailure) -> str | None:
        self.failures.append(failure)
        return self.replacement


def _run_with_retries(
    calibrate: _QuotaThenSuccess,
    hook: Callable[[CalibrateFailure], str | None] | None,
    *,
    retry_safe: Callable[[], bool] = lambda: True,
) -> tuple[Any, list[str]]:
    logs: list[str] = []
    wrapped = call_with_retries(calibrate, log_fn=logs.append, retry_safe=retry_safe, on_quota_exhausted=hook)
    return wrapped(evaluating_model="claude-opus-5-5", execution_branch=EXECUTION_BRANCH), logs


def _step_down_after_quota(
    text: str = QUOTA_WITH_RESET, model: str = "claude-opus-5-5"
) -> tuple[FlowContext, str | None]:
    context = FlowContext(repo_dir=".", agent="claude-agent", model=model, execution_branch=EXECUTION_BRANCH)
    failure = CalibrateFailure(RetryKind.PERMANENT, text, quota_exhausted=True)
    return context, _step_down_calibration_model(context, failure)


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("HOME", str(tmp_path))
    return tmp_path


def test_a_quota_with_a_reset_inside_the_ceiling_is_a_quota_exhaustion():
    failure = classify_calibrate_error(RuntimeError(QUOTA_WITH_RESET), NOW, CEILING)
    assert (failure.kind, failure.quota_exhausted) == (RetryKind.QUOTA, True)


def test_a_quota_with_a_reset_beyond_the_ceiling_is_a_permanent_quota_exhaustion():
    failure = classify_calibrate_error(RuntimeError(QUOTA_WITH_RESET), NOW, 60.0)
    assert (failure.kind, failure.quota_exhausted) == (RetryKind.PERMANENT, True)


@pytest.mark.parametrize(
    "exc",
    [subprocess.TimeoutExpired(["git", "fetch"], 30), RuntimeError("Not logged in. Please run /login")],
)
def test_timeouts_and_auth_failures_are_not_quota_exhaustions(exc):
    assert classify_calibrate_error(exc, NOW, CEILING).quota_exhausted is False


def test_a_stepped_down_hook_reruns_on_the_next_rung_without_waiting(sleeps):
    calibrate = _QuotaThenSuccess(failures=1)
    result, logs = _run_with_retries(calibrate, _Hook(NEXT_RUNG))

    assert result is SENTINEL
    first, second = calibrate.calls
    assert second["evaluating_model"] == NEXT_RUNG
    assert second["execution_branch"] == first["execution_branch"] == EXECUTION_BRANCH
    assert sleeps == [0.0]
    assert any(f"stepping down to {NEXT_RUNG}" in line for line in logs)


def test_a_hook_without_a_replacement_keeps_the_quota_wait(sleeps):
    calibrate = _QuotaThenSuccess(failures=1)
    result, _logs = _run_with_retries(calibrate, _Hook(None))

    assert result is SENTINEL
    assert [call["evaluating_model"] for call in calibrate.calls] == ["claude-opus-5-5", "claude-opus-5-5"]
    assert len(sleeps) == 1
    assert sleeps[0] > 0


def test_a_hook_without_a_replacement_keeps_the_permanent_raise(sleeps, monkeypatch):
    monkeypatch.setenv("HOLON_REVIEW_QUOTA_WAIT_SECONDS", "60")
    calibrate = _QuotaThenSuccess(failures=1)

    with pytest.raises(RuntimeError, match="usage limit reached"):
        _run_with_retries(calibrate, _Hook(None))
    assert len(calibrate.calls) == 1
    assert sleeps == []


def test_the_attempt_cap_still_applies_when_every_rung_hits_quota(sleeps):
    calibrate = _QuotaThenSuccess(failures=CALIBRATE_MAX_ATTEMPTS)
    hook = _Hook(NEXT_RUNG)

    with pytest.raises(CalibrationRetriesExhausted):
        _run_with_retries(calibrate, hook)
    assert len(calibrate.calls) == CALIBRATE_MAX_ATTEMPTS
    assert len(hook.failures) == CALIBRATE_MAX_ATTEMPTS - 1


def _exhausted_run(hook: Callable[[CalibrateFailure], str | None] | None) -> tuple[int, list[float], list[str]]:
    calibrate, logs = _QuotaThenSuccess(failures=CALIBRATE_MAX_ATTEMPTS), []
    wrapped = call_with_retries(calibrate, log_fn=logs.append, retry_safe=lambda: True, on_quota_exhausted=hook)
    with _scoped_sleep() as sleeps, pytest.raises(CalibrationRetriesExhausted):
        wrapped(evaluating_model="claude-opus-5-5", execution_branch=EXECUTION_BRANCH)
    return len(calibrate.calls), sleeps, [line.rsplit("; ", 1)[1].split(" in ")[0] for line in logs]


def test_without_a_hook_the_quota_is_waited_once_then_raised():
    plain_calls, plain_sleeps, plain_logs = _exhausted_run(None)
    declined_calls, declined_sleeps, declined_logs = _exhausted_run(_Hook(None))

    assert plain_calls == declined_calls == 2
    assert len(plain_sleeps) == len(declined_sleeps) == 1
    assert plain_logs == declined_logs == ["retrying", "not retrying."]


def test_an_unsafe_retry_never_calls_the_hook(sleeps):
    hook = _Hook(NEXT_RUNG)

    with pytest.raises(RuntimeError, match="usage limit reached"):
        _run_with_retries(_QuotaThenSuccess(failures=1), hook, retry_safe=lambda: False)
    assert hook.failures == []


def test_the_adapter_steps_down_the_ladder_and_records_it(home):
    context, replacement = _step_down_after_quota()

    assert replacement == NEXT_RUNG
    assert context.model == NEXT_RUNG
    [record] = vars(context)[_STEP_DOWNS_KEY]
    assert (record["exhausted_model"], record["replacement_model"]) == ("claude-opus-5-5", NEXT_RUNG)
    marker = Path(model_marker_path("claude-agent", "claude-opus-5-5"))
    assert marker.is_relative_to(home)
    assert marker.exists()


def test_calibration_on_fable_steps_down_to_opus_5_6_and_logs_it(home):
    context, replacement = _step_down_after_quota(model="claude-fable-5-2")

    assert replacement == "claude-opus-5-6"
    assert context.model == "claude-opus-5-6"
    [record] = vars(context)[_STEP_DOWNS_KEY]
    assert (record["exhausted_model"], record["replacement_model"]) == ("claude-fable-5-2", "claude-opus-5-6")
    step_down_lines = [line for line in context.logs if "Quota step-down:" in line]
    assert len(step_down_lines) == 1
    assert "claude-fable-5-2" in step_down_lines[0]
    assert "continuing on claude-opus-5-6" in step_down_lines[0]


def test_the_adapter_stops_at_the_last_rung(home):
    last_rung = fallback_ladder("claude-agent")[-1]
    context, replacement = _step_down_after_quota(model=last_rung)

    assert replacement is None
    assert context.model == last_rung


def test_the_adapter_honours_no_fallback(home):
    with flow_limits_scope(FlowLimits(no_fallback=True)):
        context, replacement = _step_down_after_quota()

    assert replacement is None
    assert context.model == "claude-opus-5-5"


def test_the_adapter_does_not_step_down_an_account_wide_quota(home):
    context, replacement = _step_down_after_quota(ACCOUNT_WIDE_QUOTA)

    assert replacement is None
    assert context.model == "claude-opus-5-5"


def test_a_quota_without_a_reset_still_steps_down(home):
    context, replacement = _step_down_after_quota(QUOTA_WITHOUT_RESET)

    assert replacement == NEXT_RUNG
    assert vars(context)[_STEP_DOWNS_KEY][0]["reset_at"] is None


def test_the_payload_holds_the_step_downs_only_after_one(home):
    assert _step_down_payload(FlowContext(repo_dir=".", agent="claude-agent", model="claude-opus-5-5")) == {}

    context, _replacement = _step_down_after_quota()
    assert _step_down_payload(context) == {"model_step_downs": vars(context)[_STEP_DOWNS_KEY]}
    assert len(_step_down_payload(context)["model_step_downs"]) == 1


def test_a_context_without_a_model_is_not_stepped_down(home):
    _context, replacement = _step_down_after_quota(model="")

    assert replacement is None
    assert not Path(model_marker_path("claude-agent", "claude-opus-5-5")).parent.exists()


@pytest.mark.parametrize(("message", "_scope", "_reset_at"), SIX_MESSAGES)
def test_each_real_limit_message_is_a_calibration_quota_exhaustion(message, _scope, _reset_at):
    assert classify_calibrate_error(RuntimeError(message), NOW, CEILING).quota_exhausted is True


def test_a_session_limit_whose_reset_is_inside_the_ceiling_is_waited_for():
    ten_minutes_before_the_reset = datetime(2026, 12, 1, 6, 30, tzinfo=UTC)

    failure = classify_calibrate_error(RuntimeError(SESSION_LIMIT), ten_minutes_before_the_reset, CEILING)

    assert (failure.kind, failure.quota_exhausted, failure.wait_seconds) == (RetryKind.QUOTA, True, 605.0)


def test_a_fable_limit_steps_calibration_down_to_opus_5_6_without_waiting(sleeps, home):
    context = FlowContext(
        repo_dir=".", agent="claude-agent", model="claude-fable-5-2", execution_branch=EXECUTION_BRANCH
    )
    calibrate = _QuotaThenSuccess(failures=1, text=FABLE_LIMIT)

    result, logs = _run_with_retries(calibrate, partial(_step_down_calibration_model, context))

    assert result is SENTINEL
    assert calibrate.calls[1]["evaluating_model"] == "claude-opus-5-6"
    assert context.model == "claude-opus-5-6"
    assert sleeps == [0.0]
    assert any("stepping down to claude-opus-5-6" in line for line in logs)
    [record] = vars(context)[_STEP_DOWNS_KEY]
    assert (record["exhausted_model"], record["replacement_model"]) == ("claude-fable-5-2", "claude-opus-5-6")


def test_a_session_limit_keeps_the_calibration_model_and_the_wait(sleeps, home, monkeypatch):
    a_day_and_a_bit = 25 * 3600
    # why: the retry reads the real clock, and the next 5:40pm in Melbourne is at most a day away.
    monkeypatch.setenv("HOLON_REVIEW_QUOTA_WAIT_SECONDS", str(a_day_and_a_bit))
    context = FlowContext(
        repo_dir=".", agent="claude-agent", model="claude-fable-5-2", execution_branch=EXECUTION_BRANCH
    )
    calibrate = _QuotaThenSuccess(failures=1, text=SESSION_LIMIT)

    result, _logs = _run_with_retries(calibrate, partial(_step_down_calibration_model, context))

    assert result is SENTINEL
    assert [call["evaluating_model"] for call in calibrate.calls] == ["claude-opus-5-5", "claude-opus-5-5"]
    assert context.model == "claude-fable-5-2"
    assert _STEP_DOWNS_KEY not in vars(context)
    [waited] = sleeps
    assert 0 < waited <= a_day_and_a_bit
    [account_line] = [line for line in context.logs if "Account limit:" in line]
    assert "covers the whole account" in account_line
    assert "no other model is tried" in account_line
    assert not Path(model_marker_path("claude-agent", "claude-fable-5-2")).exists()
