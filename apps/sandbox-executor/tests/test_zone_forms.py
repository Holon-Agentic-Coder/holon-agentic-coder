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
    ],
)
def test_unknown_or_ambiguous_zone_forms_never_default_to_utc(text, expected_unknown):
    detail = parse_reset_time_detail(text, NOW)

    assert detail == ResetTime(reset_at=None, unknown_zone=expected_unknown)
    assert parse_reset_time(text, NOW) is None


@pytest.mark.parametrize(
    "text",
    [
        "resets 9am tomorrow",
        "resets 9am please retry later",
        "resets 9am, try again later",
    ],
)
def test_trailing_lowercase_prose_words_are_not_misread_as_unknown_zones(text):
    detail = parse_reset_time_detail(text, NOW)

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
