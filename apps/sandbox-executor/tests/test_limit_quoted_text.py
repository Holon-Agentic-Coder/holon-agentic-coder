from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest
from sandbox_executor.calibration_rows import is_infrastructure_failure
from sandbox_executor.cli.commands._flow_model_step_down import LaunchModelStepDown
from sandbox_executor.cli.preflight import _quota_line
from sandbox_executor.preflight import PreflightResult
from sandbox_executor.preflight_cooldown import DEFAULT_COOLDOWN_SECONDS, parse_cooldown_ttl
from sandbox_executor.preflight_output import PreflightStatus, classify_probe_output
from sandbox_executor.provider_limits import (
    LimitScope,
    LimitVerdict,
    ResetTime,
    limit_scope_of_probe,
    limit_stop_of_turn,
    parse_reset_time,
    parse_reset_time_detail,
)
from sandbox_executor.quota_park import read_quota_stop
from sandbox_executor.review_failure import FailureCause, classify_failure, describe
from sandbox_executor.turns import TurnResult

# why: 2026-12-01 is a Tuesday, so "Monday 9am" resolves 6 days ahead to 2026-12-07 09:00 UTC.
NOW = datetime(2026, 12, 1, 3, 0, tzinfo=UTC)
MODEL_LIMIT_MSG = "You've reached your Fable 5 limit. Run /usage-credits to continue"
ACCOUNT_LIMIT_MSG = "You've hit your session limit - resets 5:40pm (Australia/Melbourne)"


def _claude_result_json(*, is_error: bool, result: str = "", error: str | None = None) -> str:
    payload: dict[str, object] = {"type": "result", "is_error": is_error, "result": result}
    if error is not None:
        payload["error"] = error
    return json.dumps(payload)


@pytest.mark.parametrize("quoted_limit", [MODEL_LIMIT_MSG, ACCOUNT_LIMIT_MSG])
def test_quoted_limit_followed_by_another_error_in_turn_is_not_a_limit(quoted_limit: str) -> None:
    stderr = f"FAILED tests/test_limits.py - AssertionError: expected '{quoted_limit}'\nProcess exited with code 1\n"
    stdout = f'diff --git a/x.py b/x.py\n+msg = "{quoted_limit}"\nreview: quoted {quoted_limit}\n'

    assert limit_stop_of_turn(1, stderr, stdout, NOW) is None
    assert classify_failure(TurnResult(1, stdout=stdout, stderr=stderr), NOW).cause is FailureCause.OTHER


@pytest.mark.parametrize("quoted_limit", [MODEL_LIMIT_MSG, ACCOUNT_LIMIT_MSG])
def test_claude_json_error_field_overrides_quoted_limit_in_stderr(quoted_limit: str) -> None:
    stdout = _claude_result_json(is_error=True, result="Tool execution failed with exit code 1")
    stderr = f"test output quoted: {quoted_limit}\n{quoted_limit}\n"

    failure = classify_failure(TurnResult(1, stdout=stdout, stderr=stderr), NOW)
    assert failure.cause is FailureCause.OTHER


@pytest.mark.parametrize(
    ("limit_msg", "expected_scope"),
    [
        (MODEL_LIMIT_MSG, LimitScope.MODEL),
        (ACCOUNT_LIMIT_MSG, LimitScope.ACCOUNT),
    ],
)
def test_claude_json_error_field_recognises_real_limit(limit_msg: str, expected_scope: LimitScope) -> None:
    stdout = _claude_result_json(is_error=True, result=limit_msg)

    failure = classify_failure(TurnResult(1, stdout=stdout, stderr="warning: unrelated stderr"), NOW)
    assert failure.cause is FailureCause.QUOTA
    assert failure.account_wide is (expected_scope is LimitScope.ACCOUNT)


@pytest.mark.parametrize("quoted_limit", [MODEL_LIMIT_MSG, ACCOUNT_LIMIT_MSG, "HTTP 429 Too Many Requests"])
def test_quoted_limit_followed_by_another_error_in_probe_is_not_a_limit(quoted_limit: str) -> None:
    output = f"test output: {quoted_limit}\nAssertionError: probe script failed\n"

    assert limit_scope_of_probe(1, output) is None
    assert classify_probe_output(1, output) is PreflightStatus.UNKNOWN


@pytest.mark.parametrize(
    ("limit_msg", "expected_scope"),
    [
        (MODEL_LIMIT_MSG, LimitScope.MODEL),
        (ACCOUNT_LIMIT_MSG, LimitScope.ACCOUNT),
    ],
)
def test_probe_claude_json_error_field_and_final_line_recognise_real_limit(
    limit_msg: str, expected_scope: LimitScope
) -> None:
    json_stdout = _claude_result_json(is_error=True, error=limit_msg)
    assert classify_probe_output(1, f"{json_stdout}\nwarning: cleanup", stdout=json_stdout) is (
        PreflightStatus.QUOTA_EXHAUSTED
    )
    assert limit_scope_of_probe(1, f"starting runner\n{limit_msg}\n") is expected_scope


@pytest.mark.parametrize(
    "summary",
    [
        "3 tests failed in test_github_rate_limit_wait.py",
        "flow/limit_wait.py raises TypeError",
        "review: the message You've hit your session limit is not tested",
    ],
)
def test_free_text_limit_summaries_stay_delivery_failures(summary: str) -> None:
    assert not is_infrastructure_failure({"summary": summary})
    assert not is_infrastructure_failure({"error": summary})
    assert not is_infrastructure_failure({"failure_reason": summary})


@pytest.mark.parametrize(
    "record",
    [
        {"summary": "Plan execution failed with exit code 1 (quota (resets 2026-12-01T06:40Z): account-wide)"},
        {"failure_reason": "the reviewer exited with code 1 (quota)"},
        {"summary": "the planner agent exited with code 1 (quota (unknown timezone: IST): account-wide)"},
        {"status": "parked_quota"},
        {"failure_reason": "parked_quota"},
        {"quota_park": {"status": "parked_quota", "stage": "calibrate"}},
        {"payload": {"limit_wait": {"status": "beyond_window", "resume_after": "2026-12-01T08:01:00Z"}}},
        {"summary": "Stage calibrate parked_quota: claude-agent / claude-fable-5-2 is out of quota; no reset time."},
    ],
)
def test_recorded_limit_stops_count_as_infrastructure_failures(record: dict[str, object]) -> None:
    assert is_infrastructure_failure(record)


@pytest.mark.parametrize(
    "message",
    [
        "You've reached your Fable 5 limit. Run /usage-credits to continue",
        "You've hit your Opus 4.6 limit",
        "Opus 4.6 limit",
        "Fable 5.2 limit",
    ],
)
def test_versioned_model_limits_are_model_scope(message: str) -> None:
    verdict = limit_stop_of_turn(1, message, "", NOW)
    assert verdict == LimitVerdict(LimitScope.MODEL)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("You've hit your weekly limit - resets Monday 9am", datetime(2026, 12, 7, 9, 0, tzinfo=UTC)),
        ("You've hit your weekly limit - resets on Mon, 9:30am UTC", datetime(2026, 12, 7, 9, 30, tzinfo=UTC)),
        ("resets Tuesday 5pm UTC", datetime(2026, 12, 1, 17, 0, tzinfo=UTC)),
        ("resets Tuesday 2am UTC", datetime(2026, 12, 8, 2, 0, tzinfo=UTC)),
        ("resets 5:40pm AEDT", datetime(2026, 12, 1, 6, 40, tzinfo=UTC)),
        ("resets 5:40pm (AEDT)", datetime(2026, 12, 1, 6, 40, tzinfo=UTC)),
        ("resets 5:40pm AEST", datetime(2026, 12, 1, 7, 40, tzinfo=UTC)),
        ("resets 5:40pm UTC", datetime(2026, 12, 1, 17, 40, tzinfo=UTC)),
    ],
)
def test_weekday_resets_and_unambiguous_zone_abbreviations(text: str, expected: datetime) -> None:
    assert parse_reset_time(text, NOW) == expected


@pytest.mark.parametrize("zone", ["Mars/Olympus_Mons", "IST", "CST", "BST", "AST"])
def test_unknown_or_ambiguous_zones_report_unknown_and_never_utc(zone: str) -> None:
    msg = f"You've hit your session limit - resets 5:40pm ({zone})"
    detail = parse_reset_time_detail(msg, NOW)
    assert detail == ResetTime(reset_at=None, unknown_zone=zone)
    assert parse_reset_time(msg, NOW) is None
    assert parse_cooldown_ttl(msg, now=NOW.timestamp()) == DEFAULT_COOLDOWN_SECONDS

    failure = classify_failure(TurnResult(1, stderr=msg), NOW)
    assert failure.cause is FailureCause.QUOTA
    assert failure.reset_at is None
    assert failure.unknown_zone == zone
    assert describe(failure) == f"quota (unknown timezone: {zone}): account-wide"

    quota_line = _quota_line("claude", "claude-fable-5-2", detail)
    assert f"unknown timezone '{zone}'" in quota_line


@pytest.mark.parametrize(
    "quoted_error",
    [
        f'review: the message "{ACCOUNT_LIMIT_MSG}" is not tested',
        f"Reviewer wrote: '{MODEL_LIMIT_MSG}'",
        f"diff line: `{ACCOUNT_LIMIT_MSG}`",
        f"review text:\n{ACCOUNT_LIMIT_MSG}\nError: tool execution failed",
    ],
)
def test_claude_json_is_error_quoting_review_text_decides_neither_failure_nor_scope(quoted_error: str) -> None:
    stdout = _claude_result_json(is_error=True, result=quoted_error)

    failure = classify_failure(TurnResult(1, stdout=stdout, stderr=""), NOW)
    assert failure.cause is FailureCause.OTHER
    assert classify_probe_output(1, stdout, stdout=stdout) is PreflightStatus.UNKNOWN
    assert limit_scope_of_probe(1, quoted_error) is None


def test_claude_json_structured_error_overrides_quoted_result_text() -> None:
    stdout = _claude_result_json(is_error=True, error="tool_execution_error", result=ACCOUNT_LIMIT_MSG)

    failure = classify_failure(TurnResult(1, stdout=stdout, stderr=""), NOW)
    assert failure.cause is FailureCause.OTHER
    assert classify_probe_output(1, stdout, stdout=stdout) is PreflightStatus.UNKNOWN


@pytest.mark.parametrize(
    "text",
    [
        "assertion: expected 'code 1 (quota)' got None",
        'test failed: "exit code 1 (quota (resets 2026-12-01T06:40Z): account-wide)"',
        "doc mentions `code 1 (quota)` as an example",
    ],
)
def test_quoted_engine_cause_is_not_read_as_quota_stop(text: str) -> None:
    assert read_quota_stop(text) is None
    assert not is_infrastructure_failure({"summary": text})


def test_launch_step_down_ignores_quoted_account_limit_in_output_excerpt() -> None:
    step_down = LaunchModelStepDown("claude", "claude-fable-5-2", sleep=lambda _: None)
    quoted_excerpt = f"review: '{ACCOUNT_LIMIT_MSG}'\nProcess exited with code 1"
    result = PreflightResult(
        status=PreflightStatus.QUOTA_EXHAUSTED,
        agent="claude",
        model="claude-fable-5-2",
        image="holon/agent-claude",
        exit_code=1,
        output_excerpt=quoted_excerpt,
        hint="",
    )
    assert not step_down._waited_out_an_account_limit(
        exhausted=type("E", (), {"agent": "claude", "model": "claude-fable-5-2"})(),
        limit_text=quoted_excerpt,
        named_reset=datetime(2026, 12, 1, 3, 5, tzinfo=UTC),
    )
    assert limit_scope_of_probe(result.exit_code, result.output_excerpt) is None


def test_json_error_lines_and_agy_json_errors_remain_recognised() -> None:
    agy_json = (
        'AGY_ERROR: {"short_error":"RESOURCE_EXHAUSTED (code 429): Individual quota reached. '
        'Resets in 28m42s.","status":"RESOURCE_EXHAUSTED","error_code":429}'
    )
    verdict = limit_stop_of_turn(1, agy_json, "", NOW)
    assert verdict == LimitVerdict(LimitScope.ACCOUNT, NOW + timedelta(minutes=28, seconds=42))
    assert limit_scope_of_probe(1, agy_json) is LimitScope.ACCOUNT

    raw_json = '{"error":"RESOURCE_EXHAUSTED","error_code":429}'
    assert limit_stop_of_turn(1, raw_json, "", NOW) == LimitVerdict(LimitScope.UNNAMED)
    assert limit_scope_of_probe(1, raw_json) is LimitScope.UNNAMED

    api_json = (
        'API Error: 429 {"type":"error","error":{"type":"rate_limit_error",'
        '"message":"Your credit balance is too low to access the Anthropic API"}}'
    )
    assert limit_stop_of_turn(1, api_json, "", NOW) == LimitVerdict(LimitScope.ACCOUNT)
    assert limit_scope_of_probe(1, api_json) is LimitScope.ACCOUNT


def test_quoted_json_error_in_assertion_output_is_not_a_limit() -> None:
    quoted = 'AssertionError: expected \'{"error":"RESOURCE_EXHAUSTED","error_code":429}\' got None'
    assert limit_stop_of_turn(1, quoted, "", NOW) is None
    assert limit_scope_of_probe(1, quoted) is None
