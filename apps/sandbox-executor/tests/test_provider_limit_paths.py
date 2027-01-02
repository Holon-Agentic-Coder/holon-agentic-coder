from __future__ import annotations

import json
import re
import subprocess
from datetime import UTC, datetime, tzinfo
from pathlib import Path

import pytest
from sandbox_executor.exit_errors import CliRefusal
from sandbox_executor.flow.calibrate_retry import RetryKind, classify_calibrate_error
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.limit_wait import BEYOND_WINDOW, NO_RESET_TIME, WAITING, decide_limit_wait
from sandbox_executor.flow_limits import DEFAULT_LIMIT_WAIT_MAX_SECONDS, LIMIT_WAIT_MAX_SECONDS_ENV
from sandbox_executor.preflight import PreflightResult, run_preflight_probe
from sandbox_executor.preflight_cooldown import marker_path, model_marker_path, read_active_marker
from sandbox_executor.provider_limits import LimitScope
from sandbox_executor.quota_park import (
    EXECUTE_STAGE,
    RECORD_TIME_FORMAT,
    RESUME_MARGIN,
    ExhaustedRunner,
    QuotaStop,
    build_record,
    read_quota_stop,
    rendered_quota_cause,
)
from sandbox_executor.quota_step_down import step_down_for_quota
from sandbox_executor.review_failure import FailureCause, classify_failure, describe
from sandbox_executor.turns import TurnResult

from tests.cli.conftest import stub_flow_command_host_access
from tests.cli.test_flow_model_step_down import (
    ACCOUNT_WAIT_LINE,
    FABLE,
    OPUS_5_6,
    REFUSAL_LINE,
    STEP_DOWN_MODULE,
    STEP_DOWN_PREFIX,
    _StubbedFlow,
)
from tests.flow.sleep_patch import scoped_sleep_patch
from tests.test_provider_limits import (
    DAILY_LIMIT,
    ESTABLISHED_REPLY_LINE,
    FABLE_LIMIT,
    MELBOURNE,
    MONTHLY_SPEND_LIMIT,
    NOW,
    ORDINARY_OUTPUT,
    ORG_SPEND_LIMIT,
    SESSION_LIMIT,
    SIX_MESSAGES,
    UNRELATED_ERROR,
    WEEKLY_LIMIT,
)
from tests.test_quota_step_down import _Context

__all__ = ["stub_flow_command_host_access"]

pytestmark = pytest.mark.usefixtures("isolated_cooldown_and_discovery")

NamedReset = tuple[tzinfo, str, str]
STEPS_DOWN = None
SIX_MESSAGES_AT_LAUNCH = [
    pytest.param(FABLE_LIMIT, STEPS_DOWN, id="fable"),
    pytest.param(SESSION_LIMIT, (MELBOURNE, "%H:%M", "17:40"), id="session"),
    pytest.param(DAILY_LIMIT, (MELBOURNE, "%H:%M", "09:05"), id="daily"),
    pytest.param(WEEKLY_LIMIT, (MELBOURNE, "%H:%M", "09:05"), id="weekly"),
    pytest.param(MONTHLY_SPEND_LIMIT, STEPS_DOWN, id="monthly-switch"),
    pytest.param(ORG_SPEND_LIMIT, (UTC, "%m-%d %H:%M", "12-07 19:00"), id="org"),
]
ACCOUNT_MESSAGES_AT_LAUNCH = [row for row in SIX_MESSAGES_AT_LAUNCH if row.values[1] is not STEPS_DOWN]
# why: the gate reads the real clock, and a dated reset such as "Dec 7" may lie up to a year ahead of it.
A_WINDOW_HOLDING_EVERY_NAMED_RESET = 400 * 86400
MODEL_LIMITS = [row for row in SIX_MESSAGES if row.values[1] is LimitScope.MODEL]
ACCOUNT_LIMITS = [row for row in SIX_MESSAGES if row.values[1] is LimitScope.ACCOUNT]
RENDERED_CAUSES = {
    FABLE_LIMIT: "quota",
    SESSION_LIMIT: "quota (resets 2026-12-01T06:40Z): account-wide",
    DAILY_LIMIT: "quota (resets 2026-12-01T22:05Z): account-wide",
    WEEKLY_LIMIT: "quota (resets 2026-12-01T22:05Z): account-wide",
    MONTHLY_SPEND_LIMIT: "quota",
    ORG_SPEND_LIMIT: "quota (resets 2026-12-07T19:00Z): account-wide",
}
STAGE_RUNNER = ExhaustedRunner("claude-agent", FABLE)
RECORDED_AT = NOW.strftime(RECORD_TIME_FORMAT)
SIGN_IN_FAILURE_BESIDE_A_LIMIT = f"API Error: 401 Unauthorized\n{SESSION_LIMIT}"
QUOTA_LINE = re.compile(rf"Quota exhausted: agent claude model {FABLE} resets at (\S+); resume after (\S+)\.")


@pytest.fixture
def launch(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, isolated_cooldown_and_discovery: Path) -> _StubbedFlow:
    monkeypatch.delenv("HOLON_SKIP_PREFLIGHT")
    monkeypatch.setenv(LIMIT_WAIT_MAX_SECONDS_ENV, "0")
    return _StubbedFlow(monkeypatch, tmp_path)


def _assert_continued_on_opus_5_6(launch: _StubbedFlow, stderr: str) -> None:
    [context] = launch.pipeline_contexts
    assert (context.agent, context.model) == ("claude", OPUS_5_6)
    assert launch.probe.probed_models == [FABLE, OPUS_5_6]
    [line] = launch.step_down_lines()
    assert line.endswith(
        f"{STEP_DOWN_PREFIX} claude / {FABLE} is out of quota (no reset time was named); continuing on {OPUS_5_6}."
    )
    assert REFUSAL_LINE not in stderr
    assert read_active_marker(model_marker_path("claude", FABLE)) is not None
    assert read_active_marker(marker_path("claude")) is None


def _assert_refused_naming_the_reset(
    exited: SystemExit, launch: _StubbedFlow, stderr: str, named_reset: NamedReset
) -> None:
    assert isinstance(exited, CliRefusal)
    assert launch.pipeline_contexts == []
    assert launch.probe.probed_models == [FABLE]
    assert STEP_DOWN_PREFIX not in stderr
    assert REFUSAL_LINE in stderr
    printed = QUOTA_LINE.search(stderr)
    assert printed is not None
    reset_at, resume_after = (
        datetime.strptime(stamp, RECORD_TIME_FORMAT).replace(tzinfo=UTC) for stamp in printed.groups()
    )
    zone, wall_clock_format, wall_clock = named_reset
    assert reset_at.astimezone(zone).strftime(wall_clock_format) == wall_clock
    assert resume_after - reset_at == RESUME_MARGIN
    assert read_active_marker(marker_path("claude")) is not None
    assert read_active_marker(model_marker_path("claude", FABLE)) is None


def _assert_launch_outcome(
    exited: SystemExit, launch: _StubbedFlow, stderr: str, named_reset: NamedReset | None
) -> None:
    if named_reset is STEPS_DOWN:
        _assert_continued_on_opus_5_6(launch, stderr)
    else:
        _assert_refused_naming_the_reset(exited, launch, stderr, named_reset)


@pytest.mark.parametrize(("message", "named_reset"), SIX_MESSAGES_AT_LAUNCH)
def test_a_launch_answered_with_a_limit_message_steps_down_or_refuses_naming_the_reset(
    launch: _StubbedFlow, capsys: pytest.CaptureFixture[str], message: str, named_reset: NamedReset | None
) -> None:
    launch.answer_quota(claude_fable_5_2=message)

    exited = launch.run("claude", FABLE)

    _assert_launch_outcome(exited, launch, capsys.readouterr().err, named_reset)


@pytest.mark.parametrize(("message", "named_reset"), SIX_MESSAGES_AT_LAUNCH)
def test_a_resume_answered_with_a_limit_message_steps_down_or_refuses_naming_the_reset(
    launch: _StubbedFlow, capsys: pytest.CaptureFixture[str], message: str, named_reset: NamedReset | None
) -> None:
    launch.answer_quota(claude_fable_5_2=message)
    checkpointed = FlowContext(intent_data={"slug": "step-down-flow"}, agent="claude", model=FABLE)

    exited = launch.run("claude", FABLE, resumed=checkpointed)

    _assert_launch_outcome(exited, launch, capsys.readouterr().err, named_reset)


def _assert_waited_for_the_reset_and_launched_on_fable(
    launch: _StubbedFlow, stderr: str, sleeps: list[float], named_reset: NamedReset
) -> None:
    [context] = launch.pipeline_contexts
    assert (context.agent, context.model) == ("claude", FABLE)
    assert launch.probe.probed_models == [FABLE, FABLE]
    assert launch.step_down_lines() == []
    assert REFUSAL_LINE not in stderr
    # why: standard error may carry the line twice, once printed by the launch and once by a log handler.
    [(waited_model, logged_seconds, resume_stamp, logged_window)] = set(ACCOUNT_WAIT_LINE.findall(stderr))
    assert (waited_model, int(logged_window)) == (FABLE, A_WINDOW_HOLDING_EVERY_NAMED_RESET)
    assert len([line for line in context.logs if ACCOUNT_WAIT_LINE.search(line)]) == 1
    [slept_seconds] = sleeps
    assert slept_seconds > 0
    assert int(logged_seconds) == round(slept_seconds)
    zone, wall_clock_format, wall_clock = named_reset
    reset_at = datetime.strptime(resume_stamp, RECORD_TIME_FORMAT).replace(tzinfo=UTC) - RESUME_MARGIN
    assert reset_at.astimezone(zone).strftime(wall_clock_format) == wall_clock
    assert read_active_marker(marker_path("claude")) is None


def test_a_launch_step_down_names_a_time_zone_that_cannot_be_read(launch: _StubbedFlow) -> None:
    launch.answer_quota(claude_fable_5_2=f"{FABLE_LIMIT} - resets 5:40pm (IST)")

    launch.run("claude", FABLE)

    [line] = launch.step_down_lines()
    assert line.endswith(
        f"{STEP_DOWN_PREFIX} claude / {FABLE} is out of quota "
        f"(unknown timezone 'IST' (no reset time could be read)); continuing on {OPUS_5_6}."
    )


def test_a_relaunch_during_the_cooldown_still_names_the_time_zone_that_cannot_be_read(
    launch: _StubbedFlow, capsys: pytest.CaptureFixture[str]
) -> None:
    launch.answer_quota(claude_fable_5_2=f"{FABLE_LIMIT} - resets 5:40pm (IST)")
    launch.run("claude", FABLE)
    first_launch_output = capsys.readouterr().err

    launch.run("claude", FABLE)

    expected_line = (
        f"{STEP_DOWN_PREFIX} claude / {FABLE} is out of quota "
        f"(unknown timezone 'IST' (no reset time could be read)); continuing on {OPUS_5_6}."
    )
    assert expected_line in first_launch_output
    assert expected_line in capsys.readouterr().err


def _run_while_the_limit_resets_during_the_wait(
    launch: _StubbedFlow, monkeypatch: pytest.MonkeyPatch, resumed: FlowContext | None = None
) -> list[float]:
    monkeypatch.setenv(LIMIT_WAIT_MAX_SECONDS_ENV, str(A_WINDOW_HOLDING_EVERY_NAMED_RESET))
    sleeps: list[float] = []

    def the_limit_resets_during_the_wait(seconds: float) -> None:
        sleeps.append(seconds)
        launch.answer_quota()

    with scoped_sleep_patch(STEP_DOWN_MODULE, sleep=the_limit_resets_during_the_wait):
        launch.run("claude", FABLE, resumed=resumed)
    return sleeps


@pytest.mark.parametrize(("message", "named_reset"), ACCOUNT_MESSAGES_AT_LAUNCH)
def test_a_launch_answered_with_an_account_limit_waits_for_a_reset_inside_the_window(
    launch: _StubbedFlow,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    message: str,
    named_reset: NamedReset,
) -> None:
    launch.answer_quota(claude_fable_5_2=message)

    sleeps = _run_while_the_limit_resets_during_the_wait(launch, monkeypatch)

    _assert_waited_for_the_reset_and_launched_on_fable(launch, capsys.readouterr().err, sleeps, named_reset)


@pytest.mark.parametrize(("message", "named_reset"), ACCOUNT_MESSAGES_AT_LAUNCH)
def test_a_resume_answered_with_an_account_limit_waits_for_a_reset_inside_the_window(
    launch: _StubbedFlow,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    message: str,
    named_reset: NamedReset,
) -> None:
    launch.answer_quota(claude_fable_5_2=message)
    checkpointed = FlowContext(intent_data={"slug": "step-down-flow"}, agent="claude", model=FABLE)

    sleeps = _run_while_the_limit_resets_during_the_wait(launch, monkeypatch, resumed=checkpointed)

    _assert_waited_for_the_reset_and_launched_on_fable(launch, capsys.readouterr().err, sleeps, named_reset)
    assert launch.pipeline_contexts == [checkpointed]


class _ProbeReadingBothStreams:
    def __init__(self, stdout: str, stderr: str) -> None:
        self.quota_answers = {FABLE: (stdout, stderr)}
        self.probed_models: list[str] = []

    def __call__(self, agent: str, model: str, *, timeout: float | None = None) -> PreflightResult:
        self.probed_models.append(model)
        answer = self.quota_answers.get(model)
        completed = (
            subprocess.CompletedProcess([], 0, "OK", "")
            if answer is None
            else subprocess.CompletedProcess([], 1, *answer)
        )
        return run_preflight_probe(agent, model, runner_fn=lambda *_args, **_kwargs: completed)


@pytest.mark.parametrize(
    ("stdout", "stderr"),
    [
        pytest.param(SESSION_LIMIT, "warning: the cleanup failed\n", id="warning-on-stderr"),
        pytest.param(SESSION_LIMIT, "HTTP 429 Too Many Requests\n", id="unnamed-limit-on-stderr"),
        pytest.param(
            json.dumps({"type": "result", "usage": "x" * 2000, "is_error": True, "result": SESSION_LIMIT}),
            "warning: the cleanup failed\n",
            id="limit-past-the-cut-of-the-excerpt",
        ),
    ],
)
def test_a_launch_waits_for_an_account_limit_whichever_stream_of_the_probe_states_it(
    launch: _StubbedFlow,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    stdout: str,
    stderr: str,
) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-api-test-value")
    launch.probe = _ProbeReadingBothStreams(stdout, stderr)

    sleeps = _run_while_the_limit_resets_during_the_wait(launch, monkeypatch)

    _assert_waited_for_the_reset_and_launched_on_fable(
        launch, capsys.readouterr().err, sleeps, (MELBOURNE, "%H:%M", "17:40")
    )


def _claude_turn_stopped_by(message: str) -> TurnResult:
    # why: the runner appends the error of the last claude result event to the error text of the turn.
    error_text = f"warning: reconnecting\n{message}\n"
    return TurnResult(1, stdout="a partial reply written before the stop\n", stderr=error_text)


def _stop_read_back_from_the_stage_summary(message: str) -> QuotaStop | None:
    cause = rendered_quota_cause(_claude_turn_stopped_by(message), NOW)
    return read_quota_stop(f"Plan execution failed with exit code 1 ({cause})")


@pytest.mark.parametrize(("message", "_scope", "_reset_at"), MODEL_LIMITS)
def test_a_stage_turn_stopped_by_a_model_limit_continues_on_opus_5_6_and_logs_it(
    message: str, _scope: LimitScope, _reset_at: None
) -> None:
    stop = _stop_read_back_from_the_stage_summary(message)
    stage = _Context("claude-agent", FABLE)

    assert stop == QuotaStop()
    record = step_down_for_quota(stage, STAGE_RUNNER, stop, now=NOW)

    assert record is not None
    assert (record["exhausted_model"], record["replacement_model"]) == (FABLE, OPUS_5_6)
    assert stage.model == OPUS_5_6
    assert stage.lines == [
        f"{STEP_DOWN_PREFIX} claude-agent / {FABLE} is out of quota (no reset time was named); "
        f"continuing on {OPUS_5_6}."
    ]


@pytest.mark.parametrize(("message", "_scope", "reset_at"), ACCOUNT_LIMITS)
def test_a_stage_turn_stopped_by_an_account_limit_tries_no_other_model_and_parks_until_the_reset(
    message: str, _scope: LimitScope, reset_at: datetime
) -> None:
    stop = _stop_read_back_from_the_stage_summary(message)
    stage = _Context("claude-agent", FABLE)
    resume_after = reset_at.astimezone(UTC) + RESUME_MARGIN
    resume_stamp = resume_after.strftime(RECORD_TIME_FORMAT)
    seconds_to_resume = int((resume_after - NOW).total_seconds())

    assert stop == QuotaStop(reset_at, account_wide=True)
    assert step_down_for_quota(stage, STAGE_RUNNER, stop, now=NOW) is None

    assert stage.model == FABLE
    assert stage.lines == [
        f"Account limit: claude-agent / {FABLE} is stopped by a limit that covers the whole account "
        f"(resume after {resume_stamp}); no other model is tried."
    ]
    assert read_active_marker(model_marker_path("claude-agent", FABLE), now=NOW.timestamp()) is None
    parked = build_record(EXECUTE_STAGE, STAGE_RUNNER, stop, RECORDED_AT)
    assert parked["resume_after"] == resume_stamp
    inside_the_window = decide_limit_wait(parked, NOW, seconds_to_resume)
    assert (inside_the_window.kind, inside_the_window.seconds) == (WAITING, seconds_to_resume)
    assert decide_limit_wait(parked, NOW, seconds_to_resume - 1).kind == BEYOND_WINDOW


def test_a_stage_turn_stopped_by_an_account_limit_that_names_no_reset_halts_with_no_reset_time() -> None:
    stop = _stop_read_back_from_the_stage_summary("You've hit your weekly limit")

    assert stop == QuotaStop(account_wide=True)
    parked = build_record(EXECUTE_STAGE, STAGE_RUNNER, stop, RECORDED_AT)
    assert decide_limit_wait(parked, NOW, DEFAULT_LIMIT_WAIT_MAX_SECONDS).kind == NO_RESET_TIME


@pytest.mark.parametrize(("message", "scope", "reset_at"), SIX_MESSAGES)
def test_a_reviewer_turn_stopped_by_a_limit_message_is_a_quota_failure_with_its_scope_and_reset(
    message: str, scope: LimitScope, reset_at: datetime | None
) -> None:
    failure = classify_failure(_claude_turn_stopped_by(message), NOW)

    assert (failure.cause, failure.reset_at) == (FailureCause.QUOTA, reset_at)
    assert failure.account_wide is (scope is LimitScope.ACCOUNT)
    assert describe(failure) == RENDERED_CAUSES[message]


@pytest.mark.parametrize(
    ("last_error_line", "cause"),
    [
        ("Error: 429 insufficient_quota", FailureCause.QUOTA),
        ("Quota exceeded branch is untested", FailureCause.OTHER),
    ],
)
def test_a_reviewer_turn_is_a_quota_failure_only_when_its_last_error_line_states_the_limit(
    last_error_line: str, cause: FailureCause
) -> None:
    assert classify_failure(_claude_turn_stopped_by(last_error_line), NOW).cause is cause


@pytest.mark.parametrize("ordinary_line", ORDINARY_OUTPUT)
def test_a_failed_turn_whose_reply_only_mentions_a_limit_has_no_quota_cause(ordinary_line: str) -> None:
    turn = TurnResult(1, stdout=f"running the checks\n{ordinary_line}\n", stderr=UNRELATED_ERROR)

    assert rendered_quota_cause(turn, NOW) is None
    assert classify_failure(turn, NOW).cause is FailureCause.OTHER


@pytest.mark.parametrize("limit_text", [*RENDERED_CAUSES, ESTABLISHED_REPLY_LINE])
def test_a_turn_that_exited_zero_is_never_a_quota_stop(limit_text: str) -> None:
    turn = TurnResult(0, stdout=limit_text, stderr=limit_text)

    assert rendered_quota_cause(turn, NOW) is None


def test_a_sign_in_failure_beside_a_limit_in_the_error_text_is_a_sign_in_failure_on_every_path() -> None:
    turn = TurnResult(1, stdout="a partial reply\n", stderr=SIGN_IN_FAILURE_BESIDE_A_LIMIT)
    calibration = classify_calibrate_error(RuntimeError(SIGN_IN_FAILURE_BESIDE_A_LIMIT), NOW, 900.0)

    assert classify_failure(turn, NOW).cause is FailureCause.AUTHENTICATION
    assert rendered_quota_cause(turn, NOW) is None
    assert (calibration.kind, calibration.quota_exhausted) == (RetryKind.PERMANENT, False)


def test_a_reply_that_only_mentions_a_sign_in_does_not_hide_a_limit_stop() -> None:
    turn = TurnResult(1, stdout="the test for the 401 Unauthorized answer passes now\n", stderr=SESSION_LIMIT)

    assert classify_failure(turn, NOW).cause is FailureCause.QUOTA
    assert classify_failure(TurnResult(1, stdout=turn.stdout, stderr=""), NOW).cause is FailureCause.AUTHENTICATION
