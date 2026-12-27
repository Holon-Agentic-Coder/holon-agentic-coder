from datetime import UTC, datetime

import pytest
from sandbox_executor.provider_reset_time import ResetTime, parse_reset_time, parse_reset_time_detail

NOW = datetime(2026, 12, 26, 2, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    ("text", "expected_reset"),
    [
        ("resets 9am (India Standard Time)", datetime(2026, 12, 26, 3, 30, tzinfo=UTC)),
        ("resets 9am India Standard Time", datetime(2026, 12, 26, 3, 30, tzinfo=UTC)),
        ("resets 9am (Australian Eastern Daylight Time)", datetime(2026, 12, 26, 22, 0, tzinfo=UTC)),
        ("resets 9am Australian Eastern Daylight Time", datetime(2026, 12, 26, 22, 0, tzinfo=UTC)),
        ("resets 9am, AEDT", datetime(2026, 12, 26, 22, 0, tzinfo=UTC)),
        ("resets 9am aedt", datetime(2026, 12, 26, 22, 0, tzinfo=UTC)),
        ("resets 9am utc", datetime(2026, 12, 26, 9, 0, tzinfo=UTC)),
        ("resets 9am +10:00", datetime(2026, 12, 26, 23, 0, tzinfo=UTC)),
        ("resets 9am (+1000)", datetime(2026, 12, 26, 23, 0, tzinfo=UTC)),
        ("resets 9am (+10:00)", datetime(2026, 12, 26, 23, 0, tzinfo=UTC)),
        ("resets 9am -05:00", datetime(2026, 12, 26, 14, 0, tzinfo=UTC)),
        ("resets 9am -0500", datetime(2026, 12, 26, 14, 0, tzinfo=UTC)),
        ("resets 9am UTC+10:00", datetime(2026, 12, 26, 23, 0, tzinfo=UTC)),
        ("resets 9am GMT-05:00", datetime(2026, 12, 26, 14, 0, tzinfo=UTC)),
        ("resets 9am GMT-0500", datetime(2026, 12, 26, 14, 0, tzinfo=UTC)),
        ("resets 9am UTC+10", datetime(2026, 12, 26, 23, 0, tzinfo=UTC)),
        ("resets 9am +10", datetime(2026, 12, 26, 23, 0, tzinfo=UTC)),
        ("resets 9am -5", datetime(2026, 12, 26, 14, 0, tzinfo=UTC)),
        ("resets 9am (+10)", datetime(2026, 12, 26, 23, 0, tzinfo=UTC)),
        ("resets 9am (UTC+10)", datetime(2026, 12, 26, 23, 0, tzinfo=UTC)),
        ("resets 2026-12-28T09:00 AEDT", datetime(2026, 12, 27, 22, 0, tzinfo=UTC)),
        ("resets 2026-12-28T09:00 +1000", datetime(2026, 12, 27, 23, 0, tzinfo=UTC)),
        ("resets 2026-12-28T09:00 (India Standard Time)", datetime(2026, 12, 28, 3, 30, tzinfo=UTC)),
        ("resets 09:00 on Monday AEDT", datetime(2026, 12, 27, 22, 0, tzinfo=UTC)),
        ("resets 9am Monday (AEDT)", datetime(2026, 12, 27, 22, 0, tzinfo=UTC)),
        ("resets 9am on Mon +10:00", datetime(2026, 12, 27, 23, 0, tzinfo=UTC)),
        ("resets 9am UTC +10", datetime(2026, 12, 26, 23, 0, tzinfo=UTC)),
        ("resets 9am GMT + 5:30", datetime(2026, 12, 26, 3, 30, tzinfo=UTC)),
        ("resets 9am UTC+5.5", datetime(2026, 12, 26, 3, 30, tzinfo=UTC)),
        ("resets 9am india standard time", datetime(2026, 12, 26, 3, 30, tzinfo=UTC)),
        ("resets 9am (india standard time)", datetime(2026, 12, 26, 3, 30, tzinfo=UTC)),
        ("resets 9am Australian eastern daylight time", datetime(2026, 12, 26, 22, 0, tzinfo=UTC)),
        ("resets 9am europe/berlin", datetime(2026, 12, 26, 8, 0, tzinfo=UTC)),
        ("resets 9am (europe/berlin)", datetime(2026, 12, 26, 8, 0, tzinfo=UTC)),
        ("resets 9am (Etc/GMT+5)", datetime(2026, 12, 26, 14, 0, tzinfo=UTC)),
        ("resets 9am Pst", datetime(2026, 12, 26, 17, 0, tzinfo=UTC)),
        ("resets 9amPST", datetime(2026, 12, 26, 17, 0, tzinfo=UTC)),
        ("resets 9 a.m. AEDT", datetime(2026, 12, 26, 22, 0, tzinfo=UTC)),
        ("resets 9 p.m. UTC", datetime(2026, 12, 26, 21, 0, tzinfo=UTC)),
        ("resets 9am - 05:00", datetime(2026, 12, 26, 14, 0, tzinfo=UTC)),
        ("resets 9am \u221205:00", datetime(2026, 12, 26, 14, 0, tzinfo=UTC)),
        ("resets 9am daily AEDT", datetime(2026, 12, 26, 22, 0, tzinfo=UTC)),
        ("resets 9am on Dec 28 AEDT", datetime(2026, 12, 27, 22, 0, tzinfo=UTC)),
        ("resets 9am next Monday AEDT", datetime(2026, 12, 27, 22, 0, tzinfo=UTC)),
        ("resets 9am A.E.D.T.", datetime(2026, 12, 26, 22, 0, tzinfo=UTC)),
        ("resets 9 a.m. (A.E.D.T.)", datetime(2026, 12, 26, 22, 0, tzinfo=UTC)),
        ("resets 9am U.T.C.", datetime(2026, 12, 26, 9, 0, tzinfo=UTC)),
        ("resets 9am in the AEDT timezone", datetime(2026, 12, 26, 22, 0, tzinfo=UTC)),
        ("resets 9am in the Australia/Sydney timezone", datetime(2026, 12, 26, 22, 0, tzinfo=UTC)),
        ("resets 9am Timezone: AEDT", datetime(2026, 12, 26, 22, 0, tzinfo=UTC)),
        ("resets 9am in your time zone (AEDT)", datetime(2026, 12, 26, 22, 0, tzinfo=UTC)),
        ("resets 9\u00a0PM (UTC)", datetime(2026, 12, 26, 21, 0, tzinfo=UTC)),
        ("resets 9:30\u202fPM AEDT", datetime(2026, 12, 26, 10, 30, tzinfo=UTC)),
        ("resets 9\u00a0am (UTC)", datetime(2026, 12, 26, 9, 0, tzinfo=UTC)),
        ("resets 12\u00a0AM (UTC)", datetime(2026, 12, 27, 0, 0, tzinfo=UTC)),
    ],
)
def test_written_zone_offset_iso_and_post_clock_weekday_forms(text, expected_reset):
    assert parse_reset_time_detail(text, NOW) == ResetTime(reset_at=expected_reset)
    assert parse_reset_time(text, NOW) == expected_reset


@pytest.mark.parametrize(
    ("text", "expected_unknown"),
    [
        ("resets 9am, IST", "IST"),
        ("resets 9am ist", "ist"),
        ("resets 9am, cst", "cst"),
        ("resets 9am (Unknown Zone)", "Unknown Zone"),
        ("resets 9am Unknown Standard Time", "Unknown Standard Time"),
        ("resets 9am Central Standard Time", "Central Standard Time"),
        ("resets 9am +25:00", "+25:00"),
        ("resets 9am (+2500)", "+2500"),
        ("resets 9am UTC+25:00", "UTC+25:00"),
        ("resets 9am (UTC+25:00)", "UTC+25:00"),
        ("resets 9am +25", "+25"),
        ("resets 9am +123", "+123"),
        ("resets 2026-12-28T09:00 IST", "IST"),
        ("resets 2026-12-28T09:00 (Unknown Zone)", "Unknown Zone"),
        ("resets 09:00 on Monday IST", "IST"),
        ("resets 9am Ist", "Ist"),
        ("resets 9am Cst", "Cst"),
        ("resets 9amIST", "IST"),
        ("resets 9am - IST", "IST"),
        ("resets 9am \u2013 IST", "IST"),
        ("resets 9am [IST]", "IST"),
        ("resets 9am in IST", "IST"),
        ("resets 9am tomorrow IST", "IST"),
        ("resets Dec 28, 9am IST", "IST"),
        ("resets 9am MSK", "MSK"),
        ("resets 9am local time", "local time"),
        ("resets 9am (mars/olympus)", "mars/olympus"),
        ("resets 9am msk", "msk"),
        ("resets 9am, Msk", "Msk"),
        ("resets 9am - brt", "brt"),
        ("resets 9am et", "et"),
        ("resets 9am pt.", "pt"),
        ("resets 9am Pacific", "Pacific"),
        ("resets 9am in Kolkata", "Kolkata"),
        ("resets 9am US Eastern", "US Eastern"),
        ("resets 2026-12-28T09:00 msk", "msk"),
        ("resets 9am in the Sydney timezone", "Sydney timezone"),
        ("resets 9am in the sydney time zone", "sydney time zone"),
        ("resets 9am in the sydney time", "sydney time"),
        ("resets 9am in your timezone", "your timezone"),
        ("resets 9am your time", "your time"),
        ("resets 9am in your time zone", "your time zone"),
        ("resets 9am Timezone: Sydney", "Timezone: Sydney"),
        ("resets 9am. Timezone: Sydney", "Timezone: Sydney"),
        ("resets 9am (Timezone: Sydney)", "Timezone: Sydney"),
        ("resets 9am I.S.T.", "IST"),
        ("resets 9am E.T.", "ET"),
        ("resets 9am New_York", "New_York"),
        ("resets 9am Sao_Paulo", "Sao_Paulo"),
        ("resets 9am, new_york", "new_york"),
        ("resets 9am in Port_of_Spain", "Port_of_Spain"),
        ("resets 9am (New_York)", "New_York"),
        ("resets 9am on Monday New_York", "New_York"),
        ("resets 9am for all users in Sao_Paulo", "Sao_Paulo"),
        ("resets 9am. All times are in New_York.", "New_York"),
        ("resets 2026-12-28T09:00 New_York", "New_York"),
    ],
)
def test_unknown_or_ambiguous_zone_forms_never_default_to_utc(text, expected_unknown):
    detail = parse_reset_time_detail(text, NOW)

    assert detail == ResetTime(reset_at=None, unknown_zone=expected_unknown)
    assert parse_reset_time(text, NOW) is None


@pytest.mark.parametrize(
    "text",
    [
        "resets 9am please retry later",
        "resets 9am, try again later",
        "resets 9am HTTP 429",
        "resets 9am POST /v1/messages",
        "resets 9am ALERT",
        "resets 9am OK",
        "resets 9am THEN retry",
        "resets 9am every time",
        "resets 9am next time you login",
        "resets 9am - retrying",
        "resets 9am daily",
        "resets 9am RESOURCE_EXHAUSTED",
        "resets 9am rate_limit_error",
        "resets 9am too_many_requests",
        "resets 9am invalid_request",
        "resets 9am error_type",
    ],
)
def test_trailing_lowercase_prose_words_are_not_misread_as_unknown_zones(text):
    detail = parse_reset_time_detail(text, NOW)

    assert detail == ResetTime(reset_at=datetime(2026, 12, 26, 9, 0, tzinfo=UTC), unknown_zone=None)


@pytest.mark.parametrize("text", ["resets 9am tomorrow", "resets 9am tomorrow (UTC)"])
def test_a_clock_time_tomorrow_names_no_reset_rather_than_one_a_day_early(text):
    assert parse_reset_time_detail(text, NOW) == ResetTime(reset_at=None, unknown_zone=None)


def test_tomorrow_in_a_later_sentence_leaves_the_reset_today():
    detail = parse_reset_time_detail("resets 9am (UTC). Try again tomorrow", NOW)

    assert detail == ResetTime(reset_at=datetime(2026, 12, 26, 9, 0, tzinfo=UTC), unknown_zone=None)


@pytest.mark.parametrize(
    ("text", "expected_reset"),
    [
        (
            "2026-12-26T01:00:00 ERROR: You've hit your session limit - resets 5:40pm (Australia/Melbourne)",
            datetime(2026, 12, 26, 6, 40, tzinfo=UTC),
        ),
        (
            "2026-12-26T01:00:00 ALERT: You've hit your session limit - resets 5:40pm (Australia/Melbourne)",
            datetime(2026, 12, 26, 6, 40, tzinfo=UTC),
        ),
        (
            "2026-12-26T01:00:00 ERROR: resets 2026-12-28T09:00:00Z",
            datetime(2026, 12, 28, 9, 0, tzinfo=UTC),
        ),
    ],
)
def test_leading_log_iso_timestamp_does_not_block_later_reset(text, expected_reset):
    assert parse_reset_time_detail(text, NOW) == ResetTime(reset_at=expected_reset)


def test_leading_log_iso_timestamp_with_log_level_and_no_reset_is_not_unknown_zone():
    detail = parse_reset_time_detail("2026-12-26T01:00:00 ERROR: You've hit your monthly spend limit", NOW)

    assert detail == ResetTime(reset_at=None, unknown_zone=None)


def test_a_zone_this_machine_may_not_know_is_resolved_or_reported_but_never_read_as_utc():
    detail = parse_reset_time_detail("resets 9am EST5EDT", NOW)

    assert detail in (
        ResetTime(reset_at=datetime(2026, 12, 26, 14, 0, tzinfo=UTC)),
        ResetTime(reset_at=None, unknown_zone="EST5EDT"),
    )


@pytest.mark.parametrize(
    "text",
    [
        "2026-12-26T01:00:00 HTTP 500 from upstream",
        "2026-12-26T01:00:00 POST /v1/messages failed",
        "2026-12-26T01:00:00 ALERT disk is full",
        "2026-12-26T01:00:00 OK",
        "2026-12-26 01:00:00 [ERROR] request failed",
        "12:30 HTTP 429 Too Many Requests",
        "at 12:30 POST /v1/messages returned 429",
    ],
)
def test_an_upper_case_word_after_a_stamp_that_names_no_reset_is_not_an_unknown_zone(text):
    assert parse_reset_time_detail(text, NOW) == ResetTime(reset_at=None, unknown_zone=None)


@pytest.mark.parametrize(
    "text",
    [
        "You've hit your session limit - resets 5:40pm\nERROR: request failed",
        "You've hit your session limit - resets 5:40pm\n(INFO) retrying",
    ],
)
def test_uppercase_token_on_following_line_is_not_parsed_as_timezone(text):
    detail = parse_reset_time_detail(text, NOW)

    assert detail == ResetTime(reset_at=datetime(2026, 12, 26, 17, 40, tzinfo=UTC), unknown_zone=None)


@pytest.mark.parametrize(
    ("text", "expected_reset"),
    [
        ("resets 09:00:00 AEDT", datetime(2026, 12, 26, 22, 0, tzinfo=UTC)),
        ("resets 9:00:30 AEDT", datetime(2026, 12, 26, 22, 0, 30, tzinfo=UTC)),
        ("resets 9:00:00 am (AEDT)", datetime(2026, 12, 26, 22, 0, tzinfo=UTC)),
        ("resets 9am sharp AEDT", datetime(2026, 12, 26, 22, 0, tzinfo=UTC)),
        ("resets 9am (AEDT, UTC+11)", datetime(2026, 12, 26, 22, 0, tzinfo=UTC)),
        ("resets 9am (AEDT, Melbourne)", datetime(2026, 12, 26, 22, 0, tzinfo=UTC)),
        ("resets 9am (Australia/Melbourne, AEDT)", datetime(2026, 12, 26, 22, 0, tzinfo=UTC)),
        ("resets 9am (IST, UTC+5:30)", datetime(2026, 12, 26, 3, 30, tzinfo=UTC)),
        ("resets 9am Beijing Time", datetime(2026, 12, 27, 1, 0, tzinfo=UTC)),
        ("resets 9am AEDT time", datetime(2026, 12, 26, 22, 0, tzinfo=UTC)),
        ("resets 9am. AEDT", datetime(2026, 12, 26, 22, 0, tzinfo=UTC)),
        ("resets 9am/AEDT", datetime(2026, 12, 26, 22, 0, tzinfo=UTC)),
        ("resets 9am for all users in AEDT", datetime(2026, 12, 26, 22, 0, tzinfo=UTC)),
        ("resets 9.30am AEDT", datetime(2026, 12, 26, 22, 30, tzinfo=UTC)),
        ("resets 28 Dec at 9am AEDT", datetime(2026, 12, 27, 22, 0, tzinfo=UTC)),
        ("resets 28 December 2026, 9am AEDT", datetime(2026, 12, 27, 22, 0, tzinfo=UTC)),
        ("resets Dec 28th, 2026 at 9:00:00 AEDT", datetime(2026, 12, 27, 22, 0, tzinfo=UTC)),
        ("resets Monday, 28 December, 9am AEDT", datetime(2026, 12, 27, 22, 0, tzinfo=UTC)),
        ("resets 9am on 28 Dec AEDT", datetime(2026, 12, 27, 22, 0, tzinfo=UTC)),
        ("resets 9am 28 December 2026 (AEDT)", datetime(2026, 12, 27, 22, 0, tzinfo=UTC)),
        ("resets 9am 1 Jan 2027 UTC", datetime(2027, 1, 1, 9, 0, tzinfo=UTC)),
        ("resets 2026-12-28 09:00 AEDT", datetime(2026, 12, 27, 22, 0, tzinfo=UTC)),
        ("resets 2026-12-28T09:00 sharp AEDT", datetime(2026, 12, 27, 22, 0, tzinfo=UTC)),
    ],
)
def test_seconds_dates_and_separators_before_a_known_zone_keep_that_zone(text, expected_reset):
    assert parse_reset_time_detail(text, NOW) == ResetTime(reset_at=expected_reset)


@pytest.mark.parametrize(
    ("text", "expected_unknown"),
    [
        ("resets 9am by MSK time", "MSK time"),
        ("resets 9am beijing", "beijing"),
        ("resets 09:00:00 MSK", "MSK"),
        ("resets 9am 28 Dec MSK", "MSK"),
        ("resets 9am. MSK", "MSK"),
        ("resets 9am: MSK", "MSK"),
        ("resets 9am for all users in MSK", "MSK"),
        ("resets 9am your local time", "local time"),
        ("resets 9am (Melbourne, Australia)", "Melbourne, Australia"),
        ("resets 9am (10pm AEDT)", "10pm AEDT"),
        ("resets 9am (AEDT, UTC+3)", "AEDT, UTC+3"),
        ("resets 9am. All times are in AEDT.", "AEDT"),
        ("resets 9am. All times are in MSK.", "MSK"),
    ],
)
def test_a_zone_token_that_was_not_used_is_reported_and_never_read_as_utc(text, expected_unknown):
    assert parse_reset_time_detail(text, NOW) == ResetTime(unknown_zone=expected_unknown)


@pytest.mark.parametrize(
    "text",
    [
        "resets 9am sharp",
        "resets 9am (in 7 hours)",
        "resets 9am. All times are in UTC.",
        "resets 9am. Run /usage-credits to continue",
        "resets 9am. Contact SALES or read the FAQ",
        "resets 9am; RESOURCE_EXHAUSTED; HTTP 429",
        "resets 9am and usage/billing shows the rest",
    ],
)
def test_a_later_sentence_without_a_zone_leaves_the_reset_in_utc(text):
    assert parse_reset_time_detail(text, NOW) == ResetTime(reset_at=datetime(2026, 12, 26, 9, 0, tzinfo=UTC))


def test_a_dated_reset_with_a_past_year_names_no_reset_time():
    assert parse_reset_time("resets 28 Dec 2025, 9am UTC", NOW) is None


@pytest.mark.parametrize(
    "text",
    [
        "resets 9am AEDT on Monday",
        "resets 9am on Monday AEDT",
        "resets 9am (AEDT) Monday",
        "resets 9am (Australia/Melbourne) on Mon",
        "resets 9am (Monday AEDT)",
        "resets 9am AEDT on 28 Dec",
        "resets 9am AEDT, Mon, Dec 28",
        "resets 9am AEDT 2026-12-28",
        "resets 9am AEDT on Dec. 28",
        "resets 9am on Dec. 28 AEDT",
        "resets 9am AEDT on the 28th of December",
        "resets 9am (AEDT, Melbourne) on Monday",
        "resets 9am AEDT (UTC+11) on Monday",
        "resets 9am AEDT this coming Monday",
        "resets 9am in the AEDT timezone on Monday",
        "resets 9am AEDT every Monday",
        "resets 9am AEDT each Monday",
        "resets 9am AEDT from Monday",
        "resets 9am AEDT starting Monday",
        "resets 9am AEDT by Monday",
        "resets 9am AEDT on Mondays",
        "resets 9am AEDT, at the latest on Monday",
        "resets 9am AEDT for your org on Monday",
        "resets 9am AEDT for all users from 28 Dec",
        "resets 9am AEDT \u00b7 Monday",
        "resets 9am AEDT | Monday",
        "resets 9am AEDT: Monday",
        "resets 9am AEDT \u2014 Monday",
        "resets 9am (Australia/Melbourne) every Monday",
        "resets 9am (Australia/Melbourne) \u2014 Monday",
        "resets 9am every Monday AEDT",
    ],
)
def test_a_day_before_or_behind_the_zone_is_kept(text):
    assert parse_reset_time_detail(text, NOW) == ResetTime(reset_at=datetime(2026, 12, 27, 22, 0, tzinfo=UTC))


@pytest.mark.parametrize(
    "text",
    [
        "resets 9am AEDT on the 28th",
        "resets 9am on the 28th AEDT",
        "resets 9am AEDT on 12/28",
        "resets 9am AEDT in 2 days",
        "resets 9am AEDT next week",
        "resets 9am AEDT next month",
        "resets 9am AEDT on 28.12.2026",
        "resets 9am on 28.12.2026 AEDT",
        "resets 28.12.2026 9am AEDT",
        "resets 9am AEDT 28.12.",
        "resets 9am AEDT 12/28/2026",
        "resets 9am AEDT 28-12-2026",
        "resets 9am AEDT in three days",
        "resets 9am (AEDT) in a couple of days",
        "resets 9am AEDT for your org on 12/28",
        "resets 9am AEDT on the 28th for your org",
        "resets 9am AEDT on 28",
        "resets 9am Z 12/28",
        "resets 9am AEDT: 12/28",
        "resets 9am AEDT in 2 weeks on Monday",
        "resets 9am AEDT every other Monday",
        "resets 9am AEDT last Monday of the month",
        "resets 9am AEDT every month",
        "resets 9am AEDT on weekdays",
        "resets 9am AEDT 2 days from now",
        "resets 28.12. 9am AEDT",
        "resets 10.12. at 9am AEDT",
    ],
)
def test_a_day_that_cannot_be_read_names_no_reset_instead_of_an_earlier_one(text):
    assert parse_reset_time_detail(text, NOW) == ResetTime()


@pytest.mark.parametrize(
    "text",
    [
        "resets 5:40pm (Australia/Melbourne), weekly limit resets Monday 9am",
        "resets 5:40pm (Australia/Melbourne) and the weekly quota on Monday",
        "resets 5:40pm (Australia/Melbourne), weekly limit resets 28.12.2026",
        "resets 5:40pm (Australia/Melbourne) (attempt 1/3)",
        "resets 5:40pm (Australia/Melbourne) (1/3)",
        "resets 5:40pm (Australia/Melbourne), attempt 1/3",
        "resets 5:40pm (Australia/Melbourne), 3rd attempt",
        "resets 5:40pm (Australia/Melbourne), 45/45 messages used",
        "resets 5:40pm (Australia/Melbourne), 3/5 messages used",
        "resets 5:40pm (Australia/Melbourne), 3/5 Messages used",
        "resets 5:40pm (Australia/Melbourne) on 3 models",
        "resets 5:40pm (Australia/Melbourne) on 3 accounts",
        "resets 5:40pm (Australia/Melbourne) on 2 devices",
        "resets 5:40pm (Australia/Melbourne) on 5 of 5 requests",
        "resets 5:40pm (Australia/Melbourne), next month you get more",
        "resets 5:40pm (Australia/Melbourne), in the last 7 days you used 5M tokens",
    ],
)
def test_a_second_limit_or_a_counter_behind_a_reset_does_not_move_it(text):
    assert parse_reset_time_detail(text, NOW) == ResetTime(reset_at=datetime(2026, 12, 26, 6, 40, tzinfo=UTC))


@pytest.mark.parametrize("text", ["resets at 17.40", "resets at 17.40.", "resets at 17.40. Try again later"])
def test_a_dotted_clock_at_the_end_of_a_sentence_is_read(text):
    assert parse_reset_time_detail(text, NOW) == ResetTime(reset_at=datetime(2026, 12, 26, 17, 40, tzinfo=UTC))


def test_a_day_in_the_next_sentence_does_not_move_the_reset():
    detail = parse_reset_time_detail("resets 9am UTC. Limits change on Monday", NOW)

    assert detail == ResetTime(reset_at=datetime(2026, 12, 26, 9, 0, tzinfo=UTC))
