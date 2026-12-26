from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, timezone, tzinfo
from zoneinfo import ZoneInfo

_HOURS, _MINUTES, _SECONDS = r"h|hours?|hrs?", r"m|mins?|minutes?", r"s|secs?|seconds?"
_UNIT_SECONDS = {"h": 3600, "m": 60, "s": 1}
_AMOUNT = r"\d{1,6}(?:\.\d+)?"
# why: a number that runs on into a date or a clock time is a stamp for the other readers, not a count of seconds.
_RETRY_AFTER_RE = re.compile(
    rf"retry[-_\s]?after\W+({_AMOUNT})(?![-:.]?\d)\s*(?P<unit>{_HOURS}|{_MINUTES}|{_SECONDS})?\b", re.IGNORECASE
)
# why: a duration counts only after reset wording, so an elapsed time such as "failed after 30s" is never a reset.
_RELATIVE_RE = re.compile(
    r"\b(?:(?:retry|resets?|try\s+again|available|wait|cooldown)[^\n]{0,40}?\bin"
    r"|(?:resets?|try\s+again|available(?:\s+again)?)\s+after)\s+"
    rf"(?={_AMOUNT}\s*[hms])(?:({_AMOUNT})\s*(?:{_HOURS}))?\s*(?:({_AMOUNT})\s*(?:{_MINUTES}))?\s*"
    rf"(?:({_AMOUNT})\s*(?:{_SECONDS}))?\b",
    re.IGNORECASE,
)
_MONTH_NUMBERS = {
    name: number
    for number, name in enumerate(
        ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"), start=1
    )
}
_MONTH_NAMES_PATTERN = (
    r"jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|"
    r"jul(?:y)?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?"
)
_WEEKDAY_NUMBERS = {name: number for number, name in enumerate(("mon", "tue", "wed", "thu", "fri", "sat", "sun"))}
_WEEKDAY_NAMES_PATTERN = (
    r"mon(?:day)?|tue(?:s(?:day)?)?|wed(?:nesday)?|thu(?:r(?:s(?:day)?)?)?|fri(?:day)?|sat(?:urday)?|sun(?:day)?"
)

# why: allow-list unambiguous fixed-offset zones; ambiguous names (IST, CST, BST, AST) must fail unknown.
_FIXED_OFFSET_ZONES: dict[str, tzinfo] = {
    "UTC": UTC,
    "GMT": UTC,
    "Z": UTC,
    "AEDT": timezone(timedelta(hours=11)),
    "AEST": timezone(timedelta(hours=10)),
    "ACDT": timezone(timedelta(hours=10, minutes=30)),
    "ACST": timezone(timedelta(hours=9, minutes=30)),
    "AWST": timezone(timedelta(hours=8)),
    "NZDT": timezone(timedelta(hours=13)),
    "NZST": timezone(timedelta(hours=12)),
    "WET": timezone(timedelta(hours=0)),
    "WEST": timezone(timedelta(hours=1)),
    "CET": timezone(timedelta(hours=1)),
    "CEST": timezone(timedelta(hours=2)),
    "EET": timezone(timedelta(hours=2)),
    "EEST": timezone(timedelta(hours=3)),
    "EDT": timezone(timedelta(hours=-4)),
    "EST": timezone(timedelta(hours=-5)),
    "CDT": timezone(timedelta(hours=-5)),
    "MDT": timezone(timedelta(hours=-6)),
    "MST": timezone(timedelta(hours=-7)),
    "PDT": timezone(timedelta(hours=-7)),
    "PST": timezone(timedelta(hours=-8)),
    "AKDT": timezone(timedelta(hours=-8)),
    "AKST": timezone(timedelta(hours=-9)),
    "HST": timezone(timedelta(hours=-10)),
    "JST": timezone(timedelta(hours=9)),
    "KST": timezone(timedelta(hours=9)),
    "HKT": timezone(timedelta(hours=8)),
    "SGT": timezone(timedelta(hours=8)),
}
_FULL_ZONE_NAMES: dict[str, tzinfo] = {
    "coordinated universal time": UTC,
    "greenwich mean time": UTC,
    "india standard time": timezone(timedelta(hours=5, minutes=30)),
    "australian eastern daylight time": timezone(timedelta(hours=11)),
    "australian eastern standard time": timezone(timedelta(hours=10)),
    "australian central daylight time": timezone(timedelta(hours=10, minutes=30)),
    "australian central standard time": timezone(timedelta(hours=9, minutes=30)),
    "australian western standard time": timezone(timedelta(hours=8)),
    "new zealand daylight time": timezone(timedelta(hours=13)),
    "new zealand standard time": timezone(timedelta(hours=12)),
    "central european time": timezone(timedelta(hours=1)),
    "central european summer time": timezone(timedelta(hours=2)),
    "eastern european time": timezone(timedelta(hours=2)),
    "eastern european summer time": timezone(timedelta(hours=3)),
    "eastern daylight time": timezone(timedelta(hours=-4)),
    "eastern standard time": timezone(timedelta(hours=-5)),
    "pacific daylight time": timezone(timedelta(hours=-7)),
    "pacific standard time": timezone(timedelta(hours=-8)),
    "mountain daylight time": timezone(timedelta(hours=-6)),
    "mountain standard time": timezone(timedelta(hours=-7)),
    "japan standard time": timezone(timedelta(hours=9)),
    "korea standard time": timezone(timedelta(hours=9)),
    "singapore standard time": timezone(timedelta(hours=8)),
    "hong kong time": timezone(timedelta(hours=8)),
}
# why: allow-list lowercase zone abbreviations so trailing prose words are never misread as zones.
_LOWERCASE_ZONE_ABBREVS = tuple(
    sorted(
        {
            *(name.lower() for name in _FIXED_OFFSET_ZONES if len(name) >= 2 and name.lower() not in {"wet", "west"}),
            "ist",
            "cst",
            "bst",
            "ast",
        },
        key=len,
        reverse=True,
    )
)
_LOWERCASE_ABBREV_PATTERN = "|".join(_LOWERCASE_ZONE_ABBREVS)
_LOG_LEVEL_TOKENS = frozenset({"DEBUG", "INFO", "WARN", "ERROR", "FATAL", "TRACE"})
_NUMERIC_OFFSET_PATTERN = r"(?:(?i:UTC|GMT))?[+-]\d+(?::\d+)?(?![A-Za-z0-9_])"
_NUMERIC_OFFSET_RE = re.compile(
    r"^(?:UTC|GMT)?([+-])(?:(\d{2})(\d{2})|(\d{1,2})(?::(\d{2}))?)$",
    re.IGNORECASE,
)
_PAREN_ZONE_PATTERN = r"[A-Za-z+-][A-Za-z0-9_/:+ -]*?"
# why: inline (?-i:...) restricts bare zones to offsets, IANA names, Title-Case Time names, or allow-listed abbrevs.
_BARE_ZONE_PATTERN = (
    rf"(?:{_NUMERIC_OFFSET_PATTERN}"
    r"|(?-i:[A-Z][A-Za-z0-9_+-]*(?:/[A-Za-z0-9_+-]+)+)"
    r"|(?-i:[A-Z][A-Za-z]+(?:[ \t]+[A-Z][A-Za-z]+){0,4}[ \t]+Time(?![A-Za-z0-9_]))"
    r"|(?-i:[A-Z]{2,5}(?![A-Za-z0-9_+-]))"
    rf"|(?-i:(?:{_LOWERCASE_ABBREV_PATTERN})(?![A-Za-z0-9_+-])))"
)
_ZONE_SUFFIX_PATTERN = (
    rf"(?:[ \t]*\((?P<paren_zone>{_PAREN_ZONE_PATTERN})\)"
    rf"|(?:[ \t]*,[ \t]*|[ \t]+)(?P<bare_zone>{_BARE_ZONE_PATTERN}))?"
)
_ISO_RE = re.compile(
    r"(?P<iso>\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?)"
    r"(?P<embedded_tz>Z|[+-]\d{2}:?\d{2})?"
    rf"{_ZONE_SUFFIX_PATTERN}"
)
# why: the hour may not run on into more digits, so the year of an ISO stamp after "resets at" is never read as a clock.
_CLOCK_RE = re.compile(
    rf"resets?\s+(?:(?:on\s+)?(?:"
    rf"(?P<month>{_MONTH_NAMES_PATTERN})\.?\s+(?P<day>\d{{1,2}})"
    rf"|(?P<weekday>{_WEEKDAY_NAMES_PATTERN})\.?"
    r")(?:,\s*|\s+))?"
    r"(?:at\s+)?(?P<hour>\d{1,2})(?!\d)(?::(?P<minute>\d{2}))?(?:[ \t]*(?P<meridiem>am|pm))?"
    rf"(?:(?:[ \t]*,[ \t]*|[ \t]+)(?:on[ \t]+)?(?P<post_weekday>{_WEEKDAY_NAMES_PATTERN})\.?)?"
    rf"{_ZONE_SUFFIX_PATTERN}",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class ResetTime:
    reset_at: datetime | None = None
    unknown_zone: str | None = None


def parse_reset_time_detail(text: str, now: datetime) -> ResetTime:
    relative_reset = _relative_reset(text, now)
    # why: a retry-after of zero names a reset that is already due, which is not the same as naming none.
    if relative_reset is not None and relative_reset >= now:
        return ResetTime(reset_at=relative_reset)
    iso_reset = _iso_reset(text, now)
    if iso_reset.reset_at is not None and iso_reset.reset_at >= now:
        return iso_reset
    clock_reset = _clock_reset(text, now)
    if clock_reset.reset_at is not None and clock_reset.reset_at >= now:
        return clock_reset
    if clock_reset.unknown_zone is not None:
        return clock_reset
    if iso_reset.unknown_zone is not None:
        return iso_reset
    return ResetTime()


def parse_reset_time(text: str, now: datetime) -> datetime | None:
    detail = parse_reset_time_detail(text, now)
    if detail.reset_at is None or detail.reset_at < now:
        return None
    return detail.reset_at


def _relative_reset(text: str, now: datetime) -> datetime | None:
    retry_after_match = _RETRY_AFTER_RE.search(text)
    if retry_after_match:
        unit_seconds = _UNIT_SECONDS[(retry_after_match.group("unit") or "s")[0].lower()]
        return now + timedelta(seconds=float(retry_after_match.group(1)) * unit_seconds)
    for candidate in _RELATIVE_RE.finditer(text):
        hours, minutes, seconds = (float(part or 0) for part in candidate.groups())
        if hours or minutes or seconds:
            return now + timedelta(hours=hours, minutes=minutes, seconds=seconds)
    return None


def _iso_reset(text: str, now: datetime) -> ResetTime:
    first_unknown: str | None = None
    for match in _ISO_RE.finditer(text):
        try:
            naive = datetime.fromisoformat(match.group("iso"))
        except ValueError:
            continue
        bare_zone = match.group("bare_zone")
        if bare_zone in _LOG_LEVEL_TOKENS:
            bare_zone = None
        zone_name = match.group("embedded_tz") or match.group("paren_zone") or bare_zone
        resolved_zone, unknown_zone = _resolve_zone(zone_name)
        if resolved_zone is None:
            first_unknown = first_unknown or unknown_zone
            continue
        parsed = naive.replace(tzinfo=resolved_zone).astimezone(UTC)
        if parsed > now:
            return ResetTime(reset_at=parsed)
    if first_unknown is not None:
        return ResetTime(unknown_zone=first_unknown)
    return ResetTime()


def _parse_numeric_offset(zone: str) -> tzinfo | None:
    match = _NUMERIC_OFFSET_RE.match(zone)
    if not match:
        return None
    sign = match.group(1)
    hours = int(match.group(2) or match.group(4))
    minutes = int(match.group(3) or match.group(5) or 0)
    if hours > 23 or minutes > 59:
        return None
    delta = timedelta(hours=hours, minutes=minutes)
    return timezone(-delta if sign == "-" else delta)


def _resolve_zone(zone: str | None) -> tuple[tzinfo | None, str | None]:
    cleaned = (zone or "").strip()
    if not cleaned:
        return UTC, None
    resolved = (
        _parse_numeric_offset(cleaned)
        or _FIXED_OFFSET_ZONES.get(cleaned.upper())
        or _FULL_ZONE_NAMES.get(" ".join(cleaned.lower().split()))
    )
    if resolved is not None:
        return resolved, None
    if "/" not in cleaned:
        return None, cleaned
    try:
        return ZoneInfo(cleaned), None
    except (KeyError, ValueError, OSError):
        return None, cleaned


def _dated_clock_target(local_now: datetime, month_name: str, day_text: str, hour: int, minute: int) -> datetime | None:
    month = _MONTH_NUMBERS.get(month_name[:3].lower())
    if month is None:
        return None
    day = int(day_text)
    try:
        candidate = datetime(local_now.year, month, day, hour, minute, tzinfo=local_now.tzinfo)
    except ValueError:
        return None
    if candidate > local_now:
        return candidate
    try:
        return datetime(local_now.year + 1, month, day, hour, minute, tzinfo=local_now.tzinfo)
    except ValueError:
        return None


def _weekday_clock_target(local_now: datetime, weekday_name: str, hour: int, minute: int) -> datetime | None:
    target_weekday = _WEEKDAY_NUMBERS.get(weekday_name[:3].lower())
    if target_weekday is None:
        return None
    days_ahead = (target_weekday - local_now.weekday()) % 7
    candidate = (local_now + timedelta(days=days_ahead)).replace(hour=hour, minute=minute, second=0, microsecond=0)
    if candidate > local_now:
        return candidate
    return candidate + timedelta(days=7)


def _clock_hour_minute(match: re.Match[str]) -> tuple[int, int] | None:
    hour = int(match.group("hour"))
    minute = int(match.group("minute") or 0)
    meridiem = match.group("meridiem")
    if meridiem:
        hour = hour % 12 + (12 if meridiem.lower() == "pm" else 0)
    if hour > 23 or minute > 59:
        return None
    return hour, minute


def _clock_reset(text: str, now: datetime) -> ResetTime:
    match = _CLOCK_RE.search(text)
    if not match:
        return ResetTime()
    clock_hm = _clock_hour_minute(match)
    if clock_hm is None:
        return ResetTime()
    hour, minute = clock_hm
    zone_name = match.group("paren_zone") or match.group("bare_zone")
    resolved_zone, unknown_zone = _resolve_zone(zone_name)
    if resolved_zone is None:
        return ResetTime(unknown_zone=unknown_zone)
    local_now = now.astimezone(resolved_zone)
    month_name, day_text = match.group("month"), match.group("day")
    if month_name and day_text:
        dated = _dated_clock_target(local_now, month_name, day_text, hour, minute)
        return ResetTime(reset_at=dated.astimezone(UTC)) if dated is not None else ResetTime()
    weekday_name = match.group("weekday") or match.group("post_weekday")
    if weekday_name:
        weekday_reset = _weekday_clock_target(local_now, weekday_name, hour, minute)
        return ResetTime(reset_at=weekday_reset.astimezone(UTC)) if weekday_reset is not None else ResetTime()
    same_day = local_now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    next_reset = same_day if same_day > local_now else same_day + timedelta(days=1)
    return ResetTime(reset_at=next_reset.astimezone(UTC))
