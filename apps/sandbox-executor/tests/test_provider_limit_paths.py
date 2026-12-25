from __future__ import annotations

import re
from datetime import UTC, datetime, tzinfo
from pathlib import Path

import pytest
from sandbox_executor.exit_errors import CliRefusal
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow_limits import LIMIT_WAIT_MAX_SECONDS_ENV
from sandbox_executor.preflight_cooldown import marker_path, model_marker_path, read_active_marker
from sandbox_executor.quota_park import RECORD_TIME_FORMAT, RESUME_MARGIN

from tests.cli.conftest import stub_flow_command_host_access
from tests.cli.test_flow_model_step_down import FABLE, OPUS_5_6, REFUSAL_LINE, STEP_DOWN_PREFIX, _StubbedFlow
from tests.test_provider_limits import (
    DAILY_LIMIT,
    FABLE_LIMIT,
    MELBOURNE,
    MONTHLY_SPEND_LIMIT,
    ORG_SPEND_LIMIT,
    SESSION_LIMIT,
    WEEKLY_LIMIT,
)

__all__ = ["stub_flow_command_host_access"]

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
