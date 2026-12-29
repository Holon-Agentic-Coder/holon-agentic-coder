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


@pytest.mark.parametrize(
    "review_text",
    [
        f"review: the message {ACCOUNT_LIMIT_MSG} is not tested",
        f"The reviewer noted that {MODEL_LIMIT_MSG}",
        "FAILED tests/test_github_rate_limit_wait.py::test_wait - assert 429 == 200",
        "the test for HTTP 429 Too Many Requests is missing",
        f"Error: tool execution failed\n{ACCOUNT_LIMIT_MSG}",
        f"Review of the change\n{MODEL_LIMIT_MSG}",
        "AssertionError: You've hit your session limit",
        "- You've hit your session limit",
        "+ You've hit your session limit",
        "> You've hit your session limit",
        "E   You've hit your session limit",
        "error: src/rate_limit.py: patch does not apply",
        "Error: rate_limit_wait failed",
        "Error: the rate limit test fails",
        "Error: rate limit handling is wrong",
        "Error: usage limit parser raises TypeError",
        "Error: this rate limit is not covered by a test",
        "You've hit your session limit is asserted twice",
        "rate limit wait fails",
        "Error: usage limit message missing",
        "You've hit your session limit is what decides here",
        "Error: usage limit text is wrong",
        "There is no rate limit",
        "Error: the parser does not handle the rate limit",
        "error: failed to push fix-the-rate-limit",
        "check_rate_limit failed",
        "Error: separate limit needed",
        "review: HTTP 429 Too Many Requests",
        "The review found an error: HTTP 429",
        "Error: the review says: HTTP 429",
        "Review failed: the test for HTTP 429 is missing",
        "3 tests failed: HTTP 429",
        "Error handling: 429 Too Many Requests",
        "AssertionError: 429 Too Many Requests",
        "the message Server is temporarily limiting requests is not tested",
        "Failure in the review text: You've hit your session limit",
        "Failure in the review: You've hit your session limit",
        "Failure in the docs: You've hit your session limit",
        "Error in the finding: You've hit your session limit",
        "Error in the review comment: You've hit your session limit",
        "Error in the diff: You've hit your session limit",
        "Error in the summary: You've hit your session limit",
        "Error in the message: You've hit your session limit",
        "Error parsing message: You've hit your session limit",
        "Error reading the review: You've hit your session limit",
        "Review comment failed: You've hit your session limit",
        "Unable to find an element with the text: You've hit your session limit",
        "Failed to match finding: HTTP 429 Too Many Requests",
        "Error in finding 3: You've hit your session limit",
        "Failure in the comment on line 3: You've hit your session limit",
        "Error in the summary of the review: You've hit your session limit",
        "Error inside the documentation: You've hit your session limit",
    ],
)
def test_unquoted_review_text_in_the_error_result_or_final_error_line_is_not_a_limit(review_text: str) -> None:
    stdout = _claude_result_json(is_error=True, result=review_text)
    decoded_turn = TurnResult(1, stdout=review_text, stderr=f"warning: cleanup failed\n{review_text}")
    opening_line = review_text.splitlines()[0]

    assert classify_failure(TurnResult(1, stdout=stdout, stderr=""), NOW).cause is FailureCause.OTHER
    assert classify_failure(decoded_turn, NOW).cause is FailureCause.OTHER
    assert classify_probe_output(1, stdout, stdout=stdout) is PreflightStatus.UNKNOWN
    assert limit_stop_of_turn(1, opening_line, "", NOW) is None
    assert limit_scope_of_probe(1, opening_line) is None


@pytest.mark.parametrize(
    ("line", "expected_scope"),
    [
        ("API Error: Request was rejected: 429 rate limit", LimitScope.UNNAMED),
        ("stream error: stream disconnected before completion: Rate limit reached for gpt-5", LimitScope.UNNAMED),
        ("2026-11-30T01:00:00Z ERROR codex_core: usage limit reached", LimitScope.UNNAMED),
        ("Error: insufficient_quota: You exceeded your current quota", LimitScope.UNNAMED),
        ("openai.RateLimitError: Error code: 429 - {'error': {'message': 'slow down'}}", LimitScope.UNNAMED),
        ("google.genai.errors.ClientError: 429 RESOURCE_EXHAUSTED. {'error': {'code': 429}}", LimitScope.UNNAMED),
        ("google.api_core.exceptions.ResourceExhausted: 429 Quota exceeded for metric x", LimitScope.UNNAMED),
        ("GaxiosError: Resource has been exhausted (e.g. check quota). RESOURCE_EXHAUSTED", LimitScope.UNNAMED),
        ("Attempt 3 failed with status 429. Max attempts reached", LimitScope.UNNAMED),
        ("Error when talking to Gemini API RESOURCE_EXHAUSTED", LimitScope.UNNAMED),
        ("Warning: usage limit reached", LimitScope.UNNAMED),
        ("Rate limit was exceeded", LimitScope.UNNAMED),
        ("Your organization has reached its monthly usage limit", LimitScope.ACCOUNT),
        ("Error: Your account has hit its weekly limit", LimitScope.ACCOUNT),
        ("Error handling request: HTTP 429", LimitScope.UNNAMED),
        ("Error handling https://api.example.com/v1: HTTP 429", LimitScope.UNNAMED),
        ("Error parsing response: status 429", LimitScope.UNNAMED),
        ("Failed to fetch docs: HTTP 429", LimitScope.UNNAMED),
        ("Review failed: 429 Too Many Requests", LimitScope.UNNAMED),
        ("Review failed: Request failed with status code 429", LimitScope.UNNAMED),
        ("[ERROR] Code review failed: rate limit exceeded", LimitScope.UNNAMED),
        ("Review failed: You've hit your session limit", LimitScope.ACCOUNT),
        ("Review stage failed: You've hit your session limit", LimitScope.ACCOUNT),
        ("Failed to run the review: You've hit your session limit", LimitScope.ACCOUNT),
        ("Error while reviewing: You've hit your session limit", LimitScope.ACCOUNT),
        ("Failed to post review comment: HTTP 429", LimitScope.UNNAMED),
        ("Failed to fetch the diff: HTTP 429", LimitScope.UNNAMED),
        ("Error generating summary: HTTP 429", LimitScope.UNNAMED),
        ("Error sending message: HTTP 429", LimitScope.UNNAMED),
        ("Error message: HTTP 429", LimitScope.UNNAMED),
        ("Reviewer 1 failed: You've hit your session limit", LimitScope.ACCOUNT),
        ("Review iteration failed: You've hit your session limit", LimitScope.ACCOUNT),
        ("Review iteration 3 failed: You've hit your session limit", LimitScope.ACCOUNT),
        ("Failed to load the diff: HTTP 429", LimitScope.UNNAMED),
        ("Summary generation failed: HTTP 429", LimitScope.UNNAMED),
        ("Error handling message: HTTP 429", LimitScope.UNNAMED),
        ("Failed to get diff: HTTP 429", LimitScope.UNNAMED),
        ("Failed to perform code review: You've hit your session limit", LimitScope.ACCOUNT),
        ("Review failed with message: HTTP 429", LimitScope.UNNAMED),
        ("Failed to generate text: HTTP 429", LimitScope.UNNAMED),
    ],
)
def test_a_limit_sentence_behind_a_known_error_prefix_stays_a_limit(line: str, expected_scope: LimitScope) -> None:
    assert limit_stop_of_turn(1, line, "", NOW) == LimitVerdict(expected_scope)
    assert limit_stop_of_turn(1, "", "", NOW, runner_error=line) == LimitVerdict(expected_scope)
    assert limit_scope_of_probe(1, line) is expected_scope


def test_a_payload_field_behind_a_reset_is_not_read_as_its_zone() -> None:
    line = 'API Error: {"error":{"message":"usage limit reached, resets 9am","type":"overloaded"}}'

    assert limit_stop_of_turn(1, line, "", NOW) == LimitVerdict(
        LimitScope.UNNAMED, datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
    )


@pytest.mark.parametrize(
    "line",
    [
        '[API Error: {"error":{"code":429,"message":"Resource has been exhausted","status":"RESOURCE_EXHAUSTED"}}]',
        'API Error: 429 {"type":"error","error":{"type":"rate_limit_error","message":"rate limited"}} (request req_1)',
        'AGY_ERROR: {"short_error":"RESOURCE_EXHAUSTED (code 429)","error_code":429} giving up',
    ],
)
def test_a_json_error_payload_followed_by_trailing_text_is_still_read(line: str) -> None:
    assert limit_stop_of_turn(1, line, "", NOW) == LimitVerdict(LimitScope.UNNAMED)
    assert limit_scope_of_probe(1, line) is LimitScope.UNNAMED


@pytest.mark.parametrize(
    "line",
    [
        'print({"error": "RESOURCE_EXHAUSTED"}) failed',
        'assert {"error": "RESOURCE_EXHAUSTED"} == {}',
        'payload = {"error": "RESOURCE_EXHAUSTED"}',
        '+ {"error": "RESOURCE_EXHAUSTED"}',
        '[API Error: {"error":{"code":500,"message":"the test quotes \\"usage limit\\" twice","status":"INTERNAL"}}]',
    ],
)
def test_a_json_payload_that_is_test_data_or_quotes_a_limit_is_not_a_limit(line: str) -> None:
    assert limit_stop_of_turn(1, line, "", NOW) is None
    assert limit_scope_of_probe(1, line) is None


def test_each_stream_is_judged_by_its_own_final_line() -> None:
    unrelated_stderr = "warning: cleanup failed"
    reply = "Working on it\nHTTP 429 Too Many Requests"

    assert limit_stop_of_turn(1, unrelated_stderr, reply, NOW) == LimitVerdict(LimitScope.UNNAMED)
    assert classify_failure(TurnResult(1, stdout=reply, stderr=unrelated_stderr), NOW).cause is FailureCause.QUOTA
    assert limit_stop_of_turn(1, unrelated_stderr, f"Working on it\n{ACCOUNT_LIMIT_MSG}", NOW) is None
    assert limit_stop_of_turn(1, f"{ACCOUNT_LIMIT_MSG}\n{unrelated_stderr}", "done", NOW) is None
    assert classify_probe_output(1, "", stdout=f"{reply}\n", stderr=f"{unrelated_stderr}\n") is (
        PreflightStatus.QUOTA_EXHAUSTED
    )
    assert classify_probe_output(1, "", stdout="starting\n", stderr=f"{ACCOUNT_LIMIT_MSG}\n") is (
        PreflightStatus.QUOTA_EXHAUSTED
    )
    assert classify_probe_output(1, "", stdout="starting\n", stderr=f"{ACCOUNT_LIMIT_MSG}\nTraceback: boom\n") is (
        PreflightStatus.UNKNOWN
    )


def test_an_error_result_that_states_only_a_subtype_does_not_hide_the_final_error_line() -> None:
    subtype_only = json.dumps({"type": "result", "subtype": "error_max_turns", "is_error": True})

    assert classify_failure(TurnResult(1, stdout=subtype_only, stderr=ACCOUNT_LIMIT_MSG), NOW).cause is (
        FailureCause.QUOTA
    )
    assert classify_failure(TurnResult(1, stdout="", stderr=f"{ACCOUNT_LIMIT_MSG}\nerror_max_turns"), NOW).cause is (
        FailureCause.QUOTA
    )
    assert classify_failure(TurnResult(1, stdout=subtype_only, stderr="warning: cleanup failed"), NOW).cause is (
        FailureCause.OTHER
    )
    assert classify_probe_output(1, "", stdout=subtype_only, stderr=ACCOUNT_LIMIT_MSG) is (
        PreflightStatus.QUOTA_EXHAUSTED
    )
    assert classify_probe_output(1, "", stdout=subtype_only, stderr="warning: cleanup failed") is (
        PreflightStatus.UNKNOWN
    )


@pytest.mark.parametrize(
    ("runner_error", "expected"),
    [
        (f"You've reached your Fable 5 limit.\nreview: {ACCOUNT_LIMIT_MSG}", LimitVerdict(LimitScope.MODEL)),
        (f"{ACCOUNT_LIMIT_MSG}\nreview: {MODEL_LIMIT_MSG} for this model, resets 9am UTC", None),
        (f"usage limit reached\n{ACCOUNT_LIMIT_MSG}", LimitVerdict(LimitScope.UNNAMED)),
        (
            f"usage limit reached\nresets 9am UTC\n{ACCOUNT_LIMIT_MSG}",
            LimitVerdict(LimitScope.UNNAMED, datetime(2026, 12, 1, 9, 0, tzinfo=UTC)),
        ),
        (
            "usage limit reached\nYour limit will reset at 5pm (America/New_York).",
            LimitVerdict(LimitScope.UNNAMED, datetime(2026, 12, 1, 22, 0, tzinfo=UTC)),
        ),
        ("usage limit reached\nthe test expects resets 9am UTC", LimitVerdict(LimitScope.UNNAMED)),
    ],
)
def test_a_quoted_later_line_of_the_error_field_changes_neither_scope_nor_reset(
    runner_error: str, expected: LimitVerdict | None
) -> None:
    expected = expected or LimitVerdict(LimitScope.ACCOUNT, datetime(2026, 12, 1, 6, 40, tzinfo=UTC))
    payload = f"API Error: 429 {json.dumps({'error': {'message': runner_error}})}"

    assert limit_stop_of_turn(1, "", "", NOW, runner_error=runner_error) == expected
    assert limit_stop_of_turn(1, payload, "", NOW) == expected
    assert limit_scope_of_probe(1, "", runner_error=runner_error) is expected.scope


def test_a_payload_detail_about_plan_options_keeps_its_reset() -> None:
    error = {"message": "usage limit reached", "detail": "See your plan options. Resets 9am UTC"}

    assert limit_stop_of_turn(1, json.dumps({"error": error}), "", NOW) == LimitVerdict(
        LimitScope.UNNAMED, datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
    )


def test_a_payload_field_that_mentions_another_limit_decides_neither_scope_nor_reset() -> None:
    error = {"message": "usage limit reached", "detail": f"the test asserts {ACCOUNT_LIMIT_MSG}"}

    assert limit_stop_of_turn(1, json.dumps({"error": error}), "", NOW) == LimitVerdict(LimitScope.UNNAMED)


@pytest.mark.parametrize(
    "message",
    [
        "API Error: Server is temporarily limiting requests (not your usage limit) \u00b7 Rate limited",
        "API Error: Server is temporarily limiting requests (not your usage limit)",
        "Server is temporarily limiting requests",
    ],
)
def test_the_temporary_server_limit_of_claude_code_is_a_limit_that_names_no_scope(message: str) -> None:
    error_result = _claude_result_json(is_error=True, result=message)

    assert limit_stop_of_turn(1, "", "", NOW, runner_error=message) == LimitVerdict(LimitScope.UNNAMED)
    assert limit_stop_of_turn(1, f"starting runner\n{message}", "", NOW) == LimitVerdict(LimitScope.UNNAMED)
    assert classify_failure(TurnResult(1, stdout=error_result), NOW).cause is FailureCause.QUOTA
    assert classify_probe_output(1, error_result, stdout=error_result) is PreflightStatus.QUOTA_EXHAUSTED
    assert classify_probe_output(1, message) is PreflightStatus.QUOTA_EXHAUSTED


def test_your_groups_usage_limit_set_to_zero_is_recognised_in_error_field_and_final_line() -> None:
    message = "Your group's usage limit is set to $0"
    error_result = _claude_result_json(is_error=True, result=message)

    assert limit_stop_of_turn(1, "", "", NOW, runner_error=message) == LimitVerdict(LimitScope.UNNAMED)
    assert limit_stop_of_turn(1, f"starting runner\n{message}\n", "", NOW) == LimitVerdict(LimitScope.UNNAMED)
    assert classify_failure(TurnResult(1, stdout=error_result), NOW).cause is FailureCause.QUOTA
    assert classify_failure(TurnResult(1, stderr=f"starting runner\n{message}\n"), NOW).cause is FailureCause.QUOTA
    assert classify_probe_output(1, error_result, stdout=error_result) is PreflightStatus.QUOTA_EXHAUSTED
    assert classify_probe_output(1, f"starting runner\n{message}\n") is PreflightStatus.QUOTA_EXHAUSTED


@pytest.mark.parametrize(
    ("line", "expected_reset"),
    [
        (
            "Error code: 429 - {'error': {'message': \"Your account's rate limit exceeded. Resets in 30s\", "
            "'type': 'rate_limit_error'}}",
            NOW + timedelta(seconds=30),
        ),
        (
            "API Error: 429 {'type': 'error', 'error': {'type': 'rate_limit_error', "
            "'message': \"You've hit your session limit. Resets 5:40pm (Australia/Melbourne)\"}}",
            datetime(2026, 12, 1, 6, 40, tzinfo=UTC),
        ),
    ],
)
def test_a_429_python_dict_body_with_single_quotes_keeps_account_scope_and_reset(
    line: str, expected_reset: datetime
) -> None:
    expected = LimitVerdict(LimitScope.ACCOUNT, expected_reset)

    assert limit_stop_of_turn(1, f"starting runner\n{line}\n", "", NOW) == expected
    assert limit_stop_of_turn(1, "", "", NOW, runner_error=line) == expected
    assert classify_failure(TurnResult(1, stderr=line), NOW).cause is FailureCause.QUOTA
    assert limit_scope_of_probe(1, line) is LimitScope.ACCOUNT


@pytest.mark.parametrize(
    "line",
    [
        "AssertionError: expected {'error': {'message': \"Your account's rate limit exceeded. Resets in 30s\"}}",
        "review: {'error': {'message': 'You hit your session limit. Resets 9am UTC'}}",
        "payload = {'error': {'message': \"Your account's rate limit exceeded. Resets in 30s\"}}",
        "+ {'error': {'message': \"Your account's rate limit exceeded. Resets in 30s\"}}",
    ],
)
def test_a_single_quoted_dict_behind_a_mention_or_code_prefix_is_not_a_limit(line: str) -> None:
    assert limit_stop_of_turn(1, line, "", NOW) is None
    assert limit_scope_of_probe(1, line) is None


@pytest.mark.parametrize(
    "line",
    [
        "HTTP 429 Too many requests are sent by the poller",
        "429 insufficient_quota branch is untested",
        "Rate limit retry callback never fires",
        "Too many requests have recently been issued by our nightly job",
        "Too many requests can be sent by the poller",
        "Too many requests could be sent to the server in one minute by the poller",
        "Rate limit failures are swallowed in client.py",
        "Quota exceeded errors in client.py are swallowed",
        "Quota exceeded error in client.py is swallowed",
        "Quota exceeded errors propagate to the caller",
        "Quota exceeded errors get swallowed in client.py",
        "Rate limit errors use the wrong exit code",
        "Quota exceeded branch in the client ignores the reset time",
        "Quota exceeded branch sets the wrong flag",
        "Quota exceeded loop is untested",
        "Quota exceeded helper kills the worker",
        "Rate limit state is lost",
        "Rate limit error handles the wrong status",
        "Quota exceeded function returns 0 instead of raising",
        "Quota exceeded branch returns 1 instead of 2",
        "Quota exceeded branch returns 0",
        "Quota exceeded branch has 2 bugs",
        "Quota exceeded branch has 0 tests",
        "Quota exceeded branch is 3 levels deep",
        "Quota exceeded branch resets the counter",
        "Quota exceeded path exits with code 1",
        "Quota exceeded code path is untested",
        "Quota exceeded errors return 500",
        "Quota exceeded errors return 500 to the caller",
        "Rate limit errors return 500 instead of 429",
        "Quota exceeded error aborts the run",
        "Quota exceeded error in the client is swallowed",
        "Quota exceeded error in this run is lost",
        "Quota exceeded errors in the client propagate to the caller",
        "HTTP 429 response from the server is ignored",
        "Quota exceeded error should reach the caller",
        "Rate limit error has reached the caller",
        "Rate limit state leaks into the next run",
        "Rate limit failures hide the real cause",
        "Too many requests are sent by polling clients",
        "Too many requests are sent by existing clients",
        "Too many requests are sent by 3 workers",
        "Too many requests are sent by the next worker",
        "Too many requests are sent by the next build step",
        "Too many requests are sent by the end user",
        "Too many requests are sent by the end-to-end suite",
        "Too many requests are sent by a third party",
        "Too many requests are sent by a second worker",
        "Too many requests are sent by the monitor",
        "Quota exceeded code is untested",
        "Session limit code is untested",
        "Quota exceeded code swallows the error",
        "Quota exceeded line is untested",
        "Quota exceeded statement is untested",
        "Quota exceeded step is untested",
        "Quota exceeded variable is untested",
        "Quota exceeded implementation is untested",
        "Quota exceeded feature is untested",
        "Rate limit constant is unused",
        "Rate limit middleware drops the header",
        "Rate limit decorator hides the cause",
        "Rate limit flag is never set",
        "Quota exceeded event is swallowed in client.py",
        "Rate limit counter leaks between tests",
        "Rate limit counter is reset on each call",
        "Rate limit block will reset the counter",
        "Rate limit errors are swallowed for 30s in client.py",
        "Rate limit errors are counted after 3 requests",
        "Rate limit errors crash the worker after 30 seconds",
        "HTTP 429 response was never received",
        "HTTP 429 response is received by the wrong handler",
        "Rate limit fallback is active in client.py",
        "Rate limit errors are retried after 30s in client.py",
        "HTTP 429 responses are cached for 10 minutes by the proxy",
        "HTTP 429 responses are cached for 5 minutes in client.py",
        "HTTP 429 responses are retried after 30 seconds in client.py",
        "Rate limit backoff is capped at 30s",
        "Rate limit backoff is capped at 30s in client.py",
        "Quota exceeded errors have occurred in the test client",
        "HTTP 429 responses are received on the wrong channel",
        "HTTP 429 responses are received from the server but ignored",
        "HTTP 429 response was received from the API in client.py",
        "Rate limit retries stop after 30s in client.py",
        "Rate limit block will reset the counter after 30s",
        "Rate limit block will reset the window",
        "Rate limit counter will reset on each call",
        "Rate limit counter will reset after 30s in client.py",
        "Quota exceeded code raises TypeError",
        "Quota exceeded code has no tests",
        "Quota exceeded code lacks tests",
        "Quota exceeded code needs a test",
        "Quota exceeded code never runs",
        "Quota exceeded code does not run",
        "Quota exceeded code is broken",
        "Quota exceeded code is unreachable",
        "Quota exceeded code in client.py raises TypeError",
        "Rate limit errors are cleared in the second step",
        "Rate limit counter is reset in the second branch",
        "Rate limit retries are allowed on the second attempt",
        "Rate limit errors are cleared by the night build",
        "Rate limit fallback is available in the month view",
        "Rate limit fallback is available in the settings window",
        "Rate limit counter will reset in the constructor",
        "Rate limit counter will expire in the cache",
        "Rate limit error will expire in the cache",
        "Rate limit backoff is supposed to reset after success",
        "Rate limit counter is reset every minute",
        "Rate limit counter is reset every hour",
        "Rate limit backoff is reset every minute",
        "Quota exceeded code sets the wrong flag",
        "Quota exceeded code contains a bug",
        "Quota exceeded code contains a typo",
        "Quota exceeded code blocks the worker",
        "Quota exceeded code should be refactored",
        "Quota exceeded code returns None",
        "Quota exceeded code is too complex",
        "Quota exceeded code is never called",
        "Quota exceeded code is not reached",
        "Quota exceeded code runs after 30s",
    ],
)
def test_limit_wording_that_goes_on_as_a_sentence_about_code_or_a_sender_is_not_a_limit(line: str) -> None:
    assert limit_stop_of_turn(1, line, "", NOW) is None
    assert limit_stop_of_turn(1, "", line, NOW) is None
    assert limit_scope_of_probe(1, line) is None


@pytest.mark.parametrize(
    "line",
    [
        "Rate limit error occurred",
        "HTTP 429 response received",
        "Rate limit window is exhausted",
        "Too many requests are sent, slow down by half",
        "Too many requests have been sent please slow down by half",
        "Too many requests were made please retry by 9am UTC",
        "Too many requests were made by 9am UTC",
        "Rate limit error cause: quota exhausted",
        "Rate limit errors cause: quota exhausted",
        "HTTP 429 error Do not retry",
        "HTTP 429 error return code 22",
        "Rate limit errors Use another model",
        "Rate limit error will retry soon",
        "Rate limit error code is 1302",
        "Rate limit state is exceeded",
        "Rate limit block ends at 9am UTC",
        "Rate limit block resets at 9am UTC",
        "Rate limit block expires in 30s",
        "Rate limit block has been reached",
        "Rate limit state remains until 9am UTC",
        "Rate limit failure was returned by the API",
        "Rate limit failures were returned by the API",
        "HTTP 429 code is rate_limit_exceeded",
        "HTTP 429 error code is insufficient_quota",
        "Rate limit errors in this run",
        "Rate limit errors on the last call",
        "Rate limit errors in the get call",
        "HTTP 429 responses from the API call",
        "Rate limit class for batch jobs",
        "Too many requests were made by 9:30",
        "Too many requests were made by Monday",
        "Too many requests were made by the next hour",
        "Too many requests were made by the end of the day",
        "Too many requests were sent by about 50 percent",
        "Too many requests were sent by polling too fast",
        "Too many requests were made by Dec 30",
        "Too many requests were made by 2026-12-30",
        "Rate limit block resets 2026-12-30T09:00:00Z",
        "Rate limit block resets Dec 30, 9am UTC",
        "Rate limit block resets Mon 9am UTC",
        "Rate limit block ends tomorrow",
        "Rate limit block will reset at 9am UTC",
        "Rate limit block will reset Dec 30, 9am UTC",
        "Rate limit blocks will reset in a few minutes",
        "Rate limit counter will reset at 9am UTC",
        "Rate limit block will be lifted at 9am UTC",
        "Rate limit block will not be lifted until 9am UTC",
        "Rate limit block is active",
        "Rate limit block is active until 9am UTC",
        "Rate limit block remains in place for another 30s",
        "Rate limit error has occurred. Please retry in 30s",
        "Rate limit errors have occurred",
        "HTTP 429 response was received",
        "HTTP 429 response was received from the API",
        "Rate limit error code was returned by the API",
        "Rate limit block is scheduled to reset at 9am UTC",
        "Rate limit block is expected to reset at 9am UTC",
        "Rate limit block is due to reset at 9am UTC",
        "Rate limit block is expected to be lifted at 9am UTC",
        "Rate limit block will remain active until 9am UTC",
        "Rate limit block is active and resets at 9am UTC",
        "Rate limit block will reset at the end of the day",
        "Rate limit block will reset every hour",
        "Rate limit block will reset at 9 (UTC)",
        "Rate limit block will reset at 17",
        "Rate limit block will reset in five minutes",
        "Rate limit block will reset shortly",
        "Rate limit block will be lifted at the end of the billing period",
        "Rate limit block will be lifted in five minutes",
        "Rate limit block will be lifted at 17",
        "Rate limit block will last for at least 30 minutes",
        "Rate limit block has been extended until 9am UTC",
        "Rate limit error has occurred while calling the API",
        "Rate limit errors have occurred in the last hour",
        "HTTP 429 code was returned",
        "HTTP 429 response was received from https://api.anthropic.com/v1/messages",
        "HTTP 429 response was received from chatgpt.com",
        "Rate limit error has occurred for gpt-5",
        "Rate limit error has occurred due to high traffic",
        "Rate limit error has occurred because of high demand",
        "Rate limit errors have occurred because you sent too many requests",
        "Rate limit error has occurred with status 429",
        "Rate limit error has occurred in this session",
        "Rate limit error has occurred 3 times",
        "Rate limit error has occurred repeatedly",
        "Rate limit error has occurred: too many requests from this client",
        "Rate limit block will be removed at 9am UTC",
        "Rate limit block will clear at 9am UTC",
        "Rate limit block will lift at 9am UTC",
        "Rate limit block will finish at 9am UTC",
        "Rate limit block is over at 9am UTC",
        "Rate limit block is over in 30s",
        "Rate limit block is set until 9am UTC",
        "Rate limit block is applied until 9am UTC",
        "Rate limit block has been applied until 9am UTC",
        "Rate limit block was triggered at 9am UTC",
        "Rate limit error can be retried after 30s",
        "Rate limit error is retryable after 30s",
        "Rate limit retry is scheduled in 30s",
        "Rate limit fallback is active",
        "Rate limit fallback is active. Resets 9am UTC",
        "Rate limit backoff is active. Resets 9am UTC",
        "Rate limit condition is active. Resets 9am UTC",
        "Quota exceeded code is 1302",
        "Quota exceeded code was returned",
        "Quota exceeded code was received from the API",
        "Rate limit block resets in 28m42s",
        "Rate limit error resets in 1h45m23s",
        "Rate limit error resets in 1h5m",
        "Rate limit block resets in less than a minute",
        "Rate limit block will reset in approximately 5 minutes",
        "Rate limit block will reset in under 5 minutes",
        "Rate limit block will be lifted in 28m42s",
        "Rate limit block will be removed in less than an hour",
        "Rate limit block will reset in 300",
        "Rate limit block resets in 300",
        "Rate limit block resets every Monday",
        "Rate limit block resets in ~30 minutes",
        "Rate limit block resets in approx. 30 minutes",
        "Rate limit block resets in approximately 30 minutes",
        "Rate limit block resets on the 1st",
        "Rate limit block resets on the 1st of the month",
        "Rate limit block resets at UTC midnight",
        "Rate limit block resets every 24h",
        "Rate limit block will reset on your next billing date",
        "Rate limit block will reset on the billing date",
        "Rate limit block will reset after the cooldown",
        "Rate limit block will reset when the cooldown ends",
        "Rate limit block will be lifted when the window resets",
        "Rate limit block will be lifted when your quota renews",
        "Rate limit block resets in January",
        'Rate limit block resets at "9am UTC"',
        'Rate limit error code is "rate_limit_exceeded"',
        'Rate limit error code is "1302"',
        "Rate limit error code is rate-limit-exceeded",
        "Rate limit error code is TooManyRequests",
        "HTTP 429 error code is E1302",
        "HTTP 429 error code is E429",
        "HTTP 429 code was returned by the proxy",
        "HTTP 429 error code was returned on every retry",
        "HTTP 429 error code stands for too many requests",
        'Quota exceeded code is "1302"',
        "Quota exceeded code is rate-limit-exceeded",
        "Quota exceeded code is TooManyRequests",
        "Quota exceeded code is E1302",
        "Quota exceeded code stands for too many requests",
        "Quota exceeded code was returned by the proxy",
        "Quota exceeded code was detected",
        "HTTP 429 code was encountered",
        "HTTP 429 code was detected",
        "HTTP 429 code was raised by the API",
        "HTTP 429 code is retryable",
        "HTTP 429 error code has been detected",
        "HTTP 429 error code shows that the rate limit is exceeded",
        "HTTP 429 error code tells you to slow down",
        "HTTP 429 error code was raised by the API",
        "Rate limit block for your organization will be removed at 9am UTC",
        "Rate limit block will remain until 9am UTC",
        "Rate limit block remains active until you upgrade",
        "Rate limit error has occurred and you must wait 30s",
        "Rate limit error has occurred on https://api.example.com/v1",
        "Rate limit error has occurred due to high traffic and limited capacity",
        "Rate limit error has occurred and the request was rejected",
        "Rate limit retry will start in 30s",
        "Rate limit errors persist for 10 minutes",
        "Rate limit block will clear in 1h5m",
    ],
)
def test_limit_wording_without_a_verb_behind_a_code_noun_or_a_named_sender_stays_a_limit(line: str) -> None:
    reset_at = parse_reset_time(line, NOW)

    assert limit_stop_of_turn(1, line, "", NOW) == LimitVerdict(LimitScope.UNNAMED, reset_at)
    assert limit_stop_of_turn(1, "", line, NOW) == LimitVerdict(LimitScope.UNNAMED, reset_at)
    assert limit_scope_of_probe(1, line) is LimitScope.UNNAMED


@pytest.mark.parametrize(
    ("line", "reset_at"),
    [
        ("Rate limit block will reset at 9:30am UTC", (9, 30)),
        ("Rate limit block will reset at 9 (UTC)", (9, 0)),
        ("Rate limit block is scheduled to reset at 9am UTC", (9, 0)),
        ("Rate limit block is active and resets at 9am UTC", (9, 0)),
        ("Rate limit block resets 2027-03-04T09:30:00Z", (9, 30)),
        ("Rate limit block resets Mar 4, 9am UTC", (9, 0)),
        ("Rate limit block resets Mon 9am UTC", (9, 0)),
    ],
)
def test_a_reset_stated_behind_a_message_noun_is_read_from_the_limit(line: str, reset_at: tuple[int, int]) -> None:
    for verdict in (limit_stop_of_turn(1, line, "", NOW), limit_stop_of_turn(1, "", line, NOW)):
        assert verdict is not None
        assert verdict.reset_at is not None
        assert (verdict.reset_at.hour, verdict.reset_at.minute) == reset_at
