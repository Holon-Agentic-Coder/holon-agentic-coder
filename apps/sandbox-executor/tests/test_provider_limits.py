import ast
import gc
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from sandbox_executor import (
    model_tiers,
    provider_limit_mentions,
    provider_limit_times,
    provider_limits,
    provider_reset_time,
)
from sandbox_executor.calibration_rows import is_infrastructure_failure
from sandbox_executor.provider_limits import (
    CLAUDE_MODEL_FAMILIES,
    JUDGED_TAIL_LINES,
    LimitScope,
    LimitVerdict,
    limit_scope,
    limit_scope_in_text,
    limit_scope_of_probe,
    limit_stop_of_turn,
    limit_text_of_probe,
    named_limit,
    parse_reset_time,
)

NOW = datetime(2026, 12, 1, 3, 0, tzinfo=UTC)
MELBOURNE = ZoneInfo("Australia/Melbourne")

FABLE_LIMIT = "You've reached your Fable limit. Run /usage-credits to continue"
SESSION_LIMIT = "You've hit your session limit - resets 5:40pm (Australia/Melbourne)"
DAILY_LIMIT = "You've hit your daily limit - resets 9:05am (Australia/Melbourne)"
WEEKLY_LIMIT = "You've hit your weekly limit - resets 9:05am (Australia/Melbourne)"
MONTHLY_SPEND_LIMIT = "You've hit your monthly spend limit. Switch to another model to continue."
ORG_SPEND_LIMIT = "You've hit your org's monthly spend limit. Resets Dec 7, 7pm (UTC)"

SIX_MESSAGES = [
    pytest.param(FABLE_LIMIT, LimitScope.MODEL, None, id="fable"),
    pytest.param(SESSION_LIMIT, LimitScope.ACCOUNT, datetime(2026, 12, 1, 17, 40, tzinfo=MELBOURNE), id="session"),
    pytest.param(DAILY_LIMIT, LimitScope.ACCOUNT, datetime(2026, 12, 2, 9, 5, tzinfo=MELBOURNE), id="daily"),
    pytest.param(WEEKLY_LIMIT, LimitScope.ACCOUNT, datetime(2026, 12, 2, 9, 5, tzinfo=MELBOURNE), id="weekly"),
    pytest.param(MONTHLY_SPEND_LIMIT, LimitScope.MODEL, None, id="monthly-switch"),
    pytest.param(ORG_SPEND_LIMIT, LimitScope.ACCOUNT, datetime(2026, 12, 7, 19, 0, tzinfo=UTC), id="org"),
]
ADDED_WORDING_MESSAGES = [FABLE_LIMIT, SESSION_LIMIT, DAILY_LIMIT, WEEKLY_LIMIT]
ESTABLISHED_REPLY_LINE = "API Error: 429 rate limit reached; quota resets 2099-01-01T10:30:45Z"
UNRELATED_ERROR = "Error: the agent process exited unexpectedly"
UNRELATED_PROBE_ERROR = "\n".join(f"  at frame {index} of an unrelated trace" for index in range(JUDGED_TAIL_LINES))

ORDINARY_OUTPUT = [
    pytest.param(
        "FAILED tests/test_quota_park.py::test_session_limit_parks_the_stage - AssertionError",
        id="pytest-summary-line",
    ),
    pytest.param(
        '_WINDOW_LIMIT_RE = re.compile(r"\\b(?:session|daily|weekly)[\\s-]limit", re.IGNORECASE)',
        id="source-line-with-a-limit-regex",
    ),
    pytest.param(
        "The change treats the sentence You've hit your session limit as an account limit, which is right.",
        id="review-paragraph",
    ),
    pytest.param(
        f"2026-12-01 03:00:00 WARNING the provider answered: {FABLE_LIMIT}",
        id="log-line-quoting-the-fable-message",
    ),
]


@pytest.mark.parametrize(("message", "scope", "reset_at"), SIX_MESSAGES)
def test_each_real_message_in_the_error_text_of_a_failed_turn_is_a_limit_stop(message, scope, reset_at):
    verdict = limit_stop_of_turn(1, message, "", NOW)

    assert verdict == LimitVerdict(scope, reset_at)
    assert verdict.account_wide is (scope is LimitScope.ACCOUNT)


@pytest.mark.parametrize(("message", "scope", "reset_at"), SIX_MESSAGES)
def test_each_real_message_on_a_failed_probe_names_its_scope(message, scope, reset_at):
    assert limit_scope_of_probe(1, message) is scope
    assert limit_scope_of_probe(None, f"starting the runner\n{message}\n") is scope
    assert parse_reset_time(message, NOW) == reset_at


@pytest.mark.parametrize(
    ("message", "scope"),
    [
        ("You've hit your Opus weekly limit", LimitScope.ACCOUNT),
        ("Selected model is at rate limit", LimitScope.UNNAMED),
        ("You have reached your specified API usage limits", LimitScope.UNNAMED),
        ("You have hit your Claude Pro usage limit", LimitScope.UNNAMED),
        ("rpc error: code = ResourceExhausted desc = Quota exceeded", LimitScope.UNNAMED),
        ("[claude] Error: rate limit reached", LimitScope.UNNAMED),
        ("2026-12-01 03:00:00,123 ERROR sandbox.runner: usage limit reached", LimitScope.UNNAMED),
        ("runner.py:123: rate limit reached", LimitScope.UNNAMED),
        (
            "This request would exceed your organization's rate limit of 80,000 input tokens per minute",
            LimitScope.ACCOUNT,
        ),
        ("Number of request tokens has exceeded your per-minute rate limit", LimitScope.UNNAMED),
        ("Request to https://test.example.com/v1/messages failed: HTTP 429", LimitScope.UNNAMED),
        ("Error message: usage limit reached", LimitScope.UNNAMED),
        ("RuntimeError: rate limit exceeded", LimitScope.UNNAMED),
        ("Rate limit error: slow down", LimitScope.UNNAMED),
        ("rate limit exceeded, waiting for reset", LimitScope.UNNAMED),
    ],
)
def test_a_freely_worded_provider_message_is_a_limit_in_every_place_the_runner_states_it(message, scope):
    assert limit_stop_of_turn(1, message, "", NOW) == LimitVerdict(scope)
    assert limit_stop_of_turn(1, "", "", NOW, runner_error=message) == LimitVerdict(scope)
    assert limit_scope_of_probe(1, message) is scope
    assert limit_scope_of_probe(1, "", runner_error=message) is scope


@pytest.mark.parametrize(
    "prose",
    [
        "The stage now waits until the provider lifts its rate limit",
        "I changed the retry so that it respects the usage limit",
    ],
)
def test_prose_of_the_model_on_the_last_reply_line_is_not_a_limit_stop(prose):
    assert limit_stop_of_turn(1, UNRELATED_ERROR, f"working\n{prose}", NOW) is None


def test_a_reset_is_converted_through_its_named_zone():
    reset_at = parse_reset_time(SESSION_LIMIT, NOW)

    assert reset_at == datetime(2026, 12, 1, 6, 40, tzinfo=UTC)
    assert reset_at.utcoffset() == timedelta(0)


def test_an_unreadable_zone_reports_unknown_and_no_reset_time():
    detail = provider_limits.parse_reset_time_detail(
        "You've hit your session limit - resets 5:40pm (Mars/Olympus_Mons)", NOW
    )

    assert detail.reset_at is None
    assert detail.unknown_zone == "Mars/Olympus_Mons"
    assert parse_reset_time("You've hit your session limit - resets 5:40pm (Mars/Olympus_Mons)", NOW) is None


def test_a_dated_reset_already_past_this_year_is_next_year():
    reset_at = parse_reset_time("You've hit your org's monthly spend limit. Resets Nov 7, 7pm (UTC)", NOW)

    assert reset_at == datetime(2027, 11, 7, 19, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("retry-after=45s", NOW + timedelta(seconds=45)),
        ("Retry-After: 120", NOW + timedelta(seconds=120)),
        ("retry-after: 2m", NOW + timedelta(minutes=2)),
        ("Resets in 1h45m23s.", NOW + timedelta(hours=1, minutes=45, seconds=23)),
        ("retry after 30", NOW + timedelta(seconds=30)),
        ("retryAfter: 30", NOW + timedelta(seconds=30)),
        ("Retry-After: 0", NOW),
        ("retry after 30 minutes: slow down", NOW + timedelta(minutes=30)),
        ("Retry-After: 2 hours: slow down", NOW + timedelta(hours=2)),
        ("Retry-After: 30s: slow down", NOW + timedelta(seconds=30)),
        ("Retry-After: 30: slow down", NOW + timedelta(seconds=30)),
        ("retry after 3:10", None),
        ("try again in 20.5s", NOW + timedelta(seconds=20.5)),
        ("resets in 2.5 minutes", NOW + timedelta(seconds=150)),
        ("available in 0.5 hours", NOW + timedelta(minutes=30)),
        ("try again after 2h 5m", NOW + timedelta(hours=2, minutes=5)),
        ("quota resets after 2h", NOW + timedelta(hours=2)),
        ("available again after 15 minutes", NOW + timedelta(minutes=15)),
        ("request failed after 30s: 429 rate limit", None),
        ("completed in 12s; rate limit reached", None),
        ("Spend limit resets at 2026-12-01T03:10:00Z", NOW + timedelta(minutes=10)),
        ("Spend limit resets at 2026-12-01T02:55:00Z", None),
        ("resets 2026-12-01T13:10:00.250+10:00", NOW + timedelta(minutes=10, milliseconds=250)),
        ("retry after 2026-12-01T03:10:00Z", NOW + timedelta(minutes=10)),
        ("resets Feb 30, 7pm (UTC)", None),
        (FABLE_LIMIT, None),
        ("", None),
    ],
)
def test_reset_reader_forms(text, expected):
    assert parse_reset_time(text, NOW) == expected


@pytest.mark.parametrize(("message", "scope", "reset_at"), SIX_MESSAGES)
def test_a_turn_that_exited_zero_is_never_a_limit_stop(message, scope, reset_at):
    assert limit_stop_of_turn(0, message, message, NOW) is None
    assert limit_stop_of_turn(0, ESTABLISHED_REPLY_LINE, ESTABLISHED_REPLY_LINE, NOW) is None


@pytest.mark.parametrize("message", ADDED_WORDING_MESSAGES)
def test_added_wording_on_the_reply_of_a_failed_turn_is_not_a_limit_stop(message):
    assert limit_stop_of_turn(1, "", message, NOW) is None
    assert limit_stop_of_turn(1, UNRELATED_ERROR, f"working\n{message}\n\n", NOW) is None


def test_established_wording_on_the_last_reply_line_of_a_failed_turn_is_a_limit_stop():
    verdict = limit_stop_of_turn(1, "", f"working on it\n{ESTABLISHED_REPLY_LINE}\n\n", NOW)

    assert verdict == LimitVerdict(LimitScope.UNNAMED, datetime(2099, 1, 1, 10, 30, 45, tzinfo=UTC))


def test_established_wording_above_the_last_reply_line_is_not_a_limit_stop():
    assert limit_stop_of_turn(1, UNRELATED_ERROR, f"{ESTABLISHED_REPLY_LINE}\nthen the work went on", NOW) is None


@pytest.mark.parametrize("message", ADDED_WORDING_MESSAGES)
def test_added_wording_in_the_last_lines_of_the_error_text_is_a_limit_stop(message):
    error_text = f"warning: a retry was scheduled\nwarning: the retry failed\n{message}\n"

    assert limit_stop_of_turn(1, error_text, "partial reply", NOW) is not None
    assert limit_stop_of_turn(-15, error_text, "", NOW) is not None


@pytest.mark.parametrize("message", ADDED_WORDING_MESSAGES)
def test_wording_above_the_judged_lines_of_the_error_text_is_not_a_limit_stop(message):
    assert limit_stop_of_turn(1, f"{message}\n{UNRELATED_PROBE_ERROR}", "", NOW) is None


@pytest.mark.parametrize("ordinary_line", ORDINARY_OUTPUT)
def test_ordinary_reply_text_that_mentions_a_limit_is_not_a_limit_stop(ordinary_line):
    assert limit_stop_of_turn(1, UNRELATED_ERROR, ordinary_line, NOW) is None
    assert limit_stop_of_turn(1, UNRELATED_ERROR, f"first line\n{ordinary_line}\n", NOW) is None


@pytest.mark.parametrize("ordinary_line", ORDINARY_OUTPUT)
def test_early_probe_lines_that_mention_a_limit_are_not_a_limit_answer(ordinary_line):
    assert limit_scope_of_probe(1, f"{ordinary_line}\n{UNRELATED_PROBE_ERROR}\n") is None


@pytest.mark.parametrize("exit_code", [1, None, 0])
def test_established_wording_above_the_last_probe_lines_is_not_a_limit_answer(exit_code):
    assert limit_scope_of_probe(exit_code, f"HTTP 429 Too Many Requests\n{UNRELATED_PROBE_ERROR}\n") is None
    assert limit_scope_of_probe(exit_code, f"{ORG_SPEND_LIMIT}\n{UNRELATED_PROBE_ERROR}\n") is None


@pytest.mark.parametrize("message", ADDED_WORDING_MESSAGES)
def test_added_wording_above_the_last_lines_of_a_failed_probe_is_not_a_limit_answer(message):
    assert limit_scope_of_probe(1, f"{message}\n{UNRELATED_PROBE_ERROR}\n") is None


@pytest.mark.parametrize(
    "line",
    [
        "Rate limit fallback was removed last week",
        "Rate limit retries have been broken for three days",
        "Rate limit events are emitted within 5 seconds",
        "Rate limit block will crash soon",
        "Rate limit block is executed every minute",
        "Rate limit errors are kept for 30 days",
        "Rate limit errors are displayed for 5 seconds in the UI",
        "Rate limit errors are suppressed for 10 minutes",
        "Rate limit errors are suppressed for 30 seconds",
        "HTTP 429 errors have been flaky for two weeks",
        "Rate limit backoff is off by one hour",
        "Rate limit errors have occurred in our nightly pipeline",
        "Rate limit block was refactored on Monday",
        "Rate limit block was removed last week",
        "Rate limit retries were disabled last week",
        "Rate limit retries are cancelled when the context ends",
        "Rate limit counter is documented for three days",
        "Rate limit events are raised within 5 seconds",
        "Rate limit block is evaluated every minute",
        "Rate limit block is parsed every hour",
        "Rate limit block is hardcoded for 30s",
        "HTTP 429 responses are received but not retried",
        "HTTP 429 response was received and the parser crashed",
        "Rate limit error has occurred and the agent crashed",
        "HTTP 429 response is received twice",
        "HTTP 429 response is received as a string",
        "HTTP 429 response is received too late",
        "HTTP 429 responses are received without a retry header",
        "Rate limit event was received out of order",
        "Rate limit errors have occurred in CI",
        "Rate limit error has occurred twice",
        "HTTP 429 response was received from the API and parsed as text",
        "HTTP 429 response was received from the API and the worker hangs",
        "Quota exceeded code is set to None",
        "Quota exceeded code is returned twice",
        "Quota exceeded code occurs twice in the file",
        "Quota exceeded code is reported as success",
        "Quota exceeded code appears twice",
        "Quota exceeded code is set twice",
        "Quota exceeded code comes last",
        "Quota exceeded code means nothing",
        "Quota exceeded code remains untested",
        "Quota exceeded code is half-finished",
        "Rate limit block will reset the counter at 9am",
        "Rate limit fallback will be removed next week",
        "HTTP 429 error code is swallowed in client.py",
        "Rate limit block was lifted last week",
    ],
)
def test_a_sentence_about_what_our_code_does_with_a_limit_is_not_a_limit(line):
    assert limit_stop_of_turn(1, line, "", NOW) is None
    assert limit_stop_of_turn(1, "", line, NOW) is None
    assert limit_scope_of_probe(1, line) is None


@pytest.mark.parametrize("message", ADDED_WORDING_MESSAGES)
def test_a_probe_that_exited_zero_trusts_established_wording_only(message):
    assert limit_scope_of_probe(0, message) is None
    assert limit_scope_of_probe(0, "rate limit reached") is LimitScope.UNNAMED


@pytest.mark.parametrize(
    ("text", "any_wording", "established_wording"),
    [
        ("API Error: 429 rate limit reached", LimitScope.UNNAMED, LimitScope.UNNAMED),
        ("Your credit balance is too low to access the Anthropic API", LimitScope.ACCOUNT, LimitScope.ACCOUNT),
        (MONTHLY_SPEND_LIMIT, LimitScope.MODEL, LimitScope.MODEL),
        (ORG_SPEND_LIMIT, LimitScope.ACCOUNT, LimitScope.ACCOUNT),
        ("session limit", LimitScope.ACCOUNT, None),
        ("session-limit", LimitScope.ACCOUNT, None),
        ("usage-limit", LimitScope.UNNAMED, None),
        (FABLE_LIMIT, LimitScope.MODEL, None),
        ("the fable of the tortoise has no limit", None, None),
        ("request id req-429-abc failed", None, None),
        ("", None, None),
    ],
)
def test_text_level_answer_separates_established_from_added_wording(text, any_wording, established_wording):
    assert limit_scope_in_text(text) is any_wording
    assert limit_scope_in_text(text, established_only=True) is established_wording


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Rate limit for this model exceeded", LimitScope.MODEL),
        ("Your account has reached the spend limit for this model", LimitScope.MODEL),
        ("org's monthly spend limit. Switch to another model to continue.", LimitScope.ACCOUNT),
        ("Organization spending limit reached", LimitScope.ACCOUNT),
        ("workspace usage limit reached", LimitScope.ACCOUNT),
        ("billing hard limit reached", LimitScope.ACCOUNT),
        ("error: Individual quota reached", LimitScope.ACCOUNT),
        ("You've hit your weekly limit. Switch to another model to continue.", LimitScope.ACCOUNT),
        ("HTTP 429 Too Many Requests", LimitScope.UNNAMED),
        ("", LimitScope.UNNAMED),
    ],
)
def test_scope_rule(text, expected):
    assert limit_scope(text) is expected


def test_stored_failure_text_is_read_without_a_wording_gate():
    stored = "error: Individual quota reached\nResets in 30m"

    assert limit_stop_of_turn(1, stored, "", NOW) is None
    assert named_limit(stored, NOW) == LimitVerdict(LimitScope.ACCOUNT, NOW + timedelta(minutes=30))
    assert limit_stop_of_turn(1, SESSION_LIMIT, "", NOW) == named_limit(SESSION_LIMIT, NOW)


@pytest.mark.parametrize(
    "record",
    [
        {"summary": "Plan execution failed with exit code 1 (quota (resets 2026-12-01T06:40Z): account-wide)"},
        {"failure_reason": "the reviewer exited with code 1 (quota)"},
        {"status": "parked_quota"},
        {"quota_park": {"status": "parked_quota", "stage": "execute"}},
    ],
)
def test_a_recorded_limit_stop_is_an_infrastructure_failure(record):
    assert is_infrastructure_failure(record)


@pytest.mark.parametrize(
    "summary",
    [
        "Plan execution failed with exit code 1: 3 tests failed",
        "Lint failed: the module is over its line limit of 350",
        "The executor stopped at the turn limit before the plan was finished",
        "the fable of the tortoise has no limit",
        "2 tests failed: test_rate_limit_backoff, test_retry",
    ],
)
def test_a_stored_summary_without_recorded_limit_stop_is_the_delivery_own_failure(summary):
    assert not is_infrastructure_failure({"summary": summary})


def test_every_family_on_the_claude_ladder_is_a_known_model_family():
    ladder = model_tiers.fallback_ladder("claude-agent")

    assert ladder
    for model in ladder:
        family = model.split("-")[1]
        assert family in CLAUDE_MODEL_FAMILIES
        assert limit_stop_of_turn(1, f"You've hit your {family.capitalize()} limit", "", NOW) == LimitVerdict(
            LimitScope.MODEL
        )


def test_the_classifier_imports_only_the_standard_library():
    for module, allowed in (
        (
            provider_limits,
            {
                "__future__",
                "ast",
                "enum",
                "json",
                "re",
                "dataclasses",
                "datetime",
                "sandbox_executor.provider_limit_mentions",
                "sandbox_executor.provider_reset_time",
            },
        ),
        (provider_limit_mentions, {"__future__", "re", "sandbox_executor.provider_limit_times"}),
        (provider_limit_times, {"__future__"}),
        (provider_reset_time, {"__future__", "re", "dataclasses", "datetime", "zoneinfo"}),
    ):
        tree = ast.parse(Path(module.__file__).read_text(encoding="utf-8"))
        imported = {
            node.module if isinstance(node, ast.ImportFrom) else alias.name
            for node in ast.walk(tree)
            if isinstance(node, (ast.Import, ast.ImportFrom))
            for alias in node.names
        }
        assert imported == allowed


REPEATED_FORMS = [
    *(("", form, "") for form in ("a", "9", "{", "{a}", '{"a":', "{'a':")),
    pytest.param(("{", "'''{'a''' ", "}"), id="braces-in-triple-quoted-strings"),
    pytest.param(("{", "'''{'a'", ""), id="braces-in-strings-that-never-close"),
    pytest.param(("{", "'''{'a':1,''' ", "}"), id="opened-dicts-in-triple-quoted-strings"),
    pytest.param(("x error in", " ", "]:"), id="blanks-in-an-error-label"),
    pytest.param(("rate limit error has occurred", " and", ""), id="clauses-behind-an-arrived-limit"),
    pytest.param(("rate limit block will reset", " at least", ""), id="leads-of-a-stated-time"),
    pytest.param(("quota exceeded code is ", "limit-", ""), id="parts-of-a-code-value"),
    pytest.param(("rate limit", " and quota", " errors are"), id="limits-named-together"),
    pytest.param(("rate limit session", "_session", ""), id="windows-in-one-long-name"),
    pytest.param(("rate limit and quota", "_quota", ""), id="quotas-in-one-long-name-behind-and"),
    pytest.param(("rate limit quota", "_quota", ""), id="quotas-in-one-long-name"),
    pytest.param(("rate limit", " and usage limit", " errors are"), id="complete-limits-named-together"),
    pytest.param(("http 429", "/503", " errors are"), id="status-numbers-behind-slashes"),
    pytest.param(("rate limit", " and insufficient_quota", " errors are"), id="missing-quotas-named-together"),
    pytest.param(("rate limit", " and insufficient_quota", ""), id="missing-quotas-without-a-noun"),
    pytest.param(("rate limit", ": 503", " errors are"), id="status-numbers-behind-colons"),
    pytest.param(("rate limit retry", " of", " is active"), id="places-behind-a-retry"),
    pytest.param(("rate limit errors", " (a)", ""), id="parentheses-behind-a-noun"),
    pytest.param(("rate limit errors", " in", ""), id="places-behind-a-noun"),
    pytest.param(("too many requests", " to the api per minute", ""), id="places-and-rates-behind-requests"),
]
ANSWERS_ABOUT_ONE_LINE = [
    pytest.param(lambda line: limit_stop_of_turn(1, line, line, NOW), id="turn"),
    pytest.param(lambda line: limit_text_of_probe(1, line) is not None, id="probe"),
]


def _line_of(form: tuple[str, str, str], repeats: int) -> str:
    opening, repeated, closing = form
    return f"{opening}{repeated * repeats}{closing} quota exceeded"


def _best_cpu_seconds_of_three(answer: Callable[[str], object], line: str) -> float:
    seconds = []
    # why: a full garbage collection also walks the objects of all tests before, and only the long line sets one off.
    gc.disable()
    try:
        for _ in range(3):
            started = time.process_time()
            answer(line)
            seconds.append(time.process_time() - started)
    finally:
        gc.enable()
    return min(seconds)


@pytest.mark.parametrize("answer", ANSWERS_ABOUT_ONE_LINE)
@pytest.mark.parametrize("form", REPEATED_FORMS)
def test_the_run_time_grows_linearly_with_the_length_of_one_line_and_the_answer_stays_the_same(form, answer):
    quarter, whole = (_line_of(form, length // len(form[1])) for length in (250_000, 1_000_000))

    assert _best_cpu_seconds_of_three(answer, whole) <= 8 * _best_cpu_seconds_of_three(answer, quarter)
    assert answer(whole) == answer(quarter) == answer(_line_of(form, 100))


@pytest.mark.parametrize("repeats", [1, 30, 40, 1_000])
@pytest.mark.parametrize(
    "hidden_braces",
    [
        pytest.param(("{", "'''{'a''' ", "}"), id="closed"),
        pytest.param(("{", "'''{'a'", ""), id="never-closed"),
        pytest.param(("", "'''{'a''' ", "'"), id="behind-an-open-quote"),
        pytest.param(("API Error: {", "'''{'a''' ", "don't"), id="behind-an-apostrophe"),
    ],
)
def test_a_payload_behind_braces_hidden_in_strings_is_read_however_many_they_are(hidden_braces, repeats):
    opening, repeated, closing = hidden_braces
    line = f'{opening}{repeated * repeats}{closing} {{"error": "usage limit reached"}}'

    assert limit_stop_of_turn(1, line, "", NOW) == LimitVerdict(LimitScope.UNNAMED)


@pytest.mark.parametrize(
    "payload",
    [
        pytest.param('{"a":' * 100_000 + "1" + "}" * 100_000, id="closed-objects"),
        pytest.param('{"a":' * 100_000, id="unclosed-objects"),
        pytest.param('{"a":' + "[" * 100_000 + "]" * 100_000 + "}", id="lists"),
        pytest.param('{"error":' * 2_000 + "1" + "}" * 2_000, id="error-fields"),
        pytest.param("{'a':" * 5_000 + "1" + "}" * 5_000, id="python-dicts"),
        pytest.param("{{}}", id="unhashable-set-member"),
        pytest.param('{"a":' + "9" * 5_000 + "}", id="number-past-the-digit-limit"),
    ],
)
def test_a_payload_that_is_nested_too_deeply_or_cannot_be_decoded_hides_no_limit_beside_it(payload):
    line = f"{payload} quota exceeded"

    assert limit_stop_of_turn(1, line, "", NOW) == LimitVerdict(LimitScope.UNNAMED)
    assert limit_scope_of_probe(1, line) is LimitScope.UNNAMED


def test_the_part_of_a_python_payload_that_can_be_decoded_is_read_however_deep_the_whole_is():
    line = "{'error': " * 250 + "'usage limit reached'" + "}" * 250

    assert limit_stop_of_turn(1, line, "", NOW) == LimitVerdict(LimitScope.UNNAMED)


@pytest.mark.parametrize(
    "line",
    [
        "Quota exceeded code can't be reached",
        "Rate limit metrics in client.py are wrong",
        "Rate limit error crashed the worker",
        "Rate limit errors never reached the caller",
        "Rate limit errors got swallowed",
        "Quota exceeded errors in client.py crashed the worker",
        "Quota exceeded code raised the wrong error",
        "Quota exceeded function returned 0 instead of raising",
        "Rate limit failures killed the worker",
        "Quota exceeded `branch` is untested",
        'Too many requests are sent by "the poller"',
        "Rate limit errors are retried after 30s in `client.py`",
        "quota exceeded errors (HTTP 429) are swallowed in client.py",
        "Too many requests to the API are sent by the poller",
        "Quota exceeded branch (client.py:12) is untested",
        "Rate limit worker crashes on startup",
        "Rate limit job never runs",
        "Rate limit script is untested",
        "Rate limit and usage limit errors are swallowed in client.py",
        "Quota exceeded or rate limit errors are swallowed in client.py",
        "Quota exceeded and/or rate limit branch is untested",
        "Rate limit / quota exceeded errors are swallowed in client.py",
        "Quota exceeded and session limit errors are swallowed in client.py",
        "Quota exceeded and HTTP 429 responses are swallowed in client.py",
        "HTTP 429 and 503 responses are swallowed in client.py",
        "Too many requests per minute are sent by the poller",
        "Too many requests a minute are sent by the poller",
        "Too many requests (HTTP 429) are sent by the poller",
        "Too many requests per minute to the API are sent by the poller",
        "Too many requests to the API per minute are sent by the poller",
        "Too many requests to the messages endpoint of the API are sent by the poller",
        "Too many requests are never sent by the poller",
        "Quota exceeded errors in the retry loop of the client are swallowed",
        "Quota exceeded errors from the API in client.py are swallowed",
        "Quota exceeded errors (client.py) propagate to the caller",
        "Quota exceeded errors (client.py) crash the worker",
        "Quota exceeded branch (client.py:12) in the worker is untested",
        "Quota exceeded branch in the worker (client.py:12) is untested",
        "Quota exceeded errors raised by the client are swallowed",
        "Quota exceeded errors with status 429 are swallowed",
        "Quota exceeded code (client.py:12) is untested",
        "Rate limit failures (HTTP 429) are swallowed in client.py",
        "Quota exceeded telemetry (client.py) is not covered",
        "Rate limit (HTTP 429) errors are swallowed in client.py",
        "Quota exceeded errors (`client.py`) are swallowed",
        "Quota exceeded errors (see handle() in client.py) are swallowed",
        "Rate limit and billing limit errors are swallowed in client.py",
        "Rate limit and billing hard limit errors are swallowed in client.py",
        "Rate limit and spend limit errors are swallowed in client.py",
        "Rate limit and quota errors are swallowed in client.py",
        "Rate limit and 5xx errors are swallowed in client.py",
        "Rate limit 429 errors are swallowed in client.py",
        "HTTP 429/503 responses are swallowed in client.py",
        "HTTP 429 or HTTP 503 warnings are swallowed in client.py",
        "Quota exceeded HTTP 429 branch is untested",
        "Too many requests via the proxy are sent by the poller",
        "Too many requests through the proxy are sent by the poller",
        "Rate limit fallback in client.py is active",
        "Rate limit block (HTTP 429) in client.py is active",
        "Rate limit and quota paths are untested",
        "Rate limit 429 branches are untested",
        "Rate limit and 503 failures are swallowed in client.py",
        "Rate limit HTTP responses are swallowed in client.py",
        "Rate limit and HTTP errors are swallowed in client.py",
        "Quota exceeded and rate limiting branch is untested",
        "Quota exceeded or insufficient_quota errors are swallowed in client.py",
        "Quota exceeded or insufficient quota errors are swallowed in client.py",
        "Rate limit and quota warnings are swallowed in client.py",
        "Rate limit 503 errors are swallowed in client.py",
        "Rate limit: 429 errors are swallowed in client.py",
        "Rate limit fallback of the client is active",
        "Rate limit fallback for our client is active",
        "Rate limit backoff for the client is active",
        "Rate limit retry of the client is active",
        "HTTP 429 and insufficient_quota errors are swallowed in client.py",
        "Quota exceeded or insufficient_quota branch is untested",
        "Rate limit and request limit errors are swallowed in client.py",
        "Rate limit and quota failures are swallowed in client.py",
        "Rate limit and 503 warnings are swallowed in client.py",
        "Rate limit and quota metrics are wrong",
        "Rate limit and quota state is lost",
        "HTTP 429 response is valid",
        "Rate limit counter is valid",
        "Rate limit retry is in place",
        "Rate limit exception is active",
        "Rate limit retries are active",
        "Rate limit event is active",
        "Quota exceeded or exhausted errors are swallowed in client.py",
        "Rate limit reached or exceeded branch is untested",
        "Quota exceeded and daily errors are swallowed in client.py",
        "Rate limit and session branch is untested",
        "Rate limit and quota_errors are swallowed in client.py",
        "Rate limit and 503 cases are untested",
        "Rate limit 5xx responses are swallowed in client.py",
        "Rate limit and quota telemetry is not covered",
        "Rate limit and quota headers are ignored",
        "Rate limit error in client.py is active",
    ],
)
def test_a_limit_followed_by_what_our_code_did_or_by_a_quoted_name_is_only_a_mention(line):
    assert limit_stop_of_turn(1, line, "", NOW) is None
    assert limit_stop_of_turn(1, "", line, NOW) is None
    assert limit_scope_of_probe(1, line) is None


@pytest.mark.parametrize(
    "line",
    [
        "Rate limit reached while the function runs",
        "Usage limit credits are used until 9am UTC",
        "Rate limit credits were lost",
        "HTTP 429 connection was dropped",
        "HTTP 429 payment method is missing",
        "Rate limit feature disabled until 9am UTC",
        "Rate limit step reached",
        "Rate limit fallback has been reached",
        "Rate limit error triggered by the API",
        "Rate limit error blocked the request",
        "HTTP 429 response returned",
        "Quota exceeded code returned",
        "Rate limit block resets at `9am UTC`",
        'Too many requests were made by "9am UTC"',
        'Rate limit exceeded "the branch of the poller is untested"',
        "Rate limit exceeded further traffic will be dropped",
        "Rate limit exceeded all packets will be dropped",
        "Rate limit exceeded traffic from this client will be dropped",
        "Rate limit error (429) will reset at 9am UTC",
        "Rate limit block (HTTP 429) is active",
        "Rate limit error (HTTP 429) has occurred",
        "Rate limit error (code 1302) occurred",
        "Rate limit error (HTTP 429) resets in 30s",
        "Rate limit error (attempt 3 of 5) will be retried in 30s",
        "Rate limit block for your account will be lifted at 9am UTC",
        "Rate limit block on your account is active until 9am UTC",
        "Rate limit error returned by the API is 429",
        "Rate limit error on requests per minute has been reached",
        "HTTP 429 (Too Many Requests) response was received",
        "Rate limit or quota exceeded",
        "Rate limit and quota exceeded for this key",
        "Rate limit reached and requests are blocked until 9am UTC",
        "Quota exceeded or rate limit reached. Please retry in 30s",
        "Too many requests to the API, please slow down",
        "Too many requests to the API were made by 9am UTC",
        "Too many requests per minute are being sent, slow down by half",
        "Usage limit reached and daily jobs are paused until 9am UTC",
        "Usage limit reached and weekly jobs are paused until 9am UTC",
        "Usage limit reached and session data was lost",
        "Usage limit reached and requests were made by the client",
        "Usage limit reached and 450 jobs were paused",
        "Usage limit reached and too many requests were sent by the client",
        "Too many requests via the proxy, please slow down",
        "Rate limit block (HTTP 429) on your account is in effect",
        "Rate limit block on your account is active",
        "Rate limit block for this client is active",
        "Rate limit conditions are active",
        "Rate limit error (HTTP 429) is active",
        "Rate limit block on this client is active",
        "Rate limit condition on this client is active",
        "Rate limit fallback for your account is active",
        "Rate limit error is active",
        "Rate limit retry is active and resets at 9am UTC",
        "Rate limit retry is active. Resets 9am UTC",
        "Rate limit retry is active until 9am UTC",
        "Rate limit counter is valid until 9am UTC",
        "Usage limit reached and session state was lost",
        "Usage limit reached and daily scripts are paused until 9am UTC",
        "Usage limit reached and daily workers were stopped",
        "Usage limit reached and 450 steps were skipped",
        "Usage limit reached and 500 cases were skipped",
        "Usage limit reached and 500 workers were stopped",
        "Usage limit reached: 450 lines were written",
        "Usage limit reached and quota jobs were paused",
        "Usage limit reached and insufficient quota remains until 9am UTC",
        "Usage limit reached and request limit will reset at 9am UTC",
        "Rate limit exceeded: 429 error was received",
        "Rate limit exceeded: 429 error has occurred",
        "Rate limit exceeded: 429 status code was returned",
        "Rate limit exceeded: 429 status code (no body)",
        "Rate limit exceeded: 429 code tells you to slow down",
        "Rate limit exceeded: 503 code tells you to slow down",
        "Rate limit exceeded: 503 status code tells you to slow down",
        "Rate limit exceeded: 429 error will reset at 9am UTC",
        "Rate limit and quota blocks are active until 9am UTC",
        "Usage limit reached and quota block will be lifted at 9am UTC",
        "Usage limit reached and HTTP requests are blocked until 9am UTC",
    ],
)
def test_a_limit_followed_by_its_own_state_or_a_quoted_reset_or_text_stays_a_limit(line):
    stated = LimitVerdict(LimitScope.UNNAMED, parse_reset_time(line, NOW))

    assert limit_stop_of_turn(1, line, "", NOW) == stated
    assert limit_stop_of_turn(1, "", line, NOW) == stated
    assert limit_scope_of_probe(1, line) is LimitScope.UNNAMED


@pytest.mark.parametrize(
    "requests", ["300 requests", "450 requests", "500 requests", "1000 requests", "daily requests"]
)
def test_requests_counted_behind_a_stated_limit_are_no_part_of_a_mention(requests):
    line = f"Rate limit exceeded: {requests} were made by your organization in the last minute"

    assert limit_stop_of_turn(1, line, "", NOW) is not None
    assert limit_stop_of_turn(1, "", line, NOW) is not None
    assert limit_scope_of_probe(1, line) is not None
