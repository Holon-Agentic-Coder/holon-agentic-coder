from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, timezone, tzinfo
from zoneinfo import ZoneInfo, available_timezones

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

# why: only names with one fixed offset are listed; IST, CST, BST and AST each have several meanings and stay unknown.
_ZONE_NAMES_BY_OFFSET_HOURS = {
    0: "utc|gmt|z|wet|coordinated universal time|greenwich mean time",
    1: "west|cet|central european time",
    2: "cest|eet|central european summer time|eastern european time",
    3: "eest|eastern european summer time",
    5.5: "india standard time",
    8: "awst|hkt|sgt|australian western standard time|singapore standard time|hong kong time",
    9: "jst|kst|japan standard time|korea standard time",
    9.5: "acst|australian central standard time",
    10: "aest|australian eastern standard time",
    10.5: "acdt|australian central daylight time",
    11: "aedt|australian eastern daylight time",
    12: "nzst|new zealand standard time",
    13: "nzdt|new zealand daylight time",
    -4: "edt|eastern daylight time",
    -5: "est|cdt|eastern standard time",
    -6: "mdt|mountain daylight time",
    -7: "mst|pdt|mountain standard time|pacific daylight time",
    -8: "pst|akdt|pacific standard time",
    -9: "akst",
    -10: "hst",
}
_KNOWN_ZONES: dict[str, tzinfo] = {
    name: timezone(timedelta(hours=hours))
    for hours, names in _ZONE_NAMES_BY_OFFSET_HOURS.items()
    for name in names.split("|")
}
_AMBIGUOUS_ABBREVS = frozenset({"ist", "cst", "bst", "ast"})
_LATER_AMBIGUOUS_ABBREV_RE = re.compile(r"[^\n]*?\b(IST|CST|BST|AST)\b")
# why: in lower case these two are ordinary English words far more often than zone abbreviations.
_PROSE_ABBREVS = frozenset({"wet", "west"})
# why: a sentence may run on after the time; any word that is not one of these is a written zone and never read as UTC.
_PROSE_WORD_RE = re.compile(
    r"a|again|also|an|and|any|are|as|ask|before|but|by|check|click|contact|daily|done|due|each|every|first|for"
    r"|from|go|if|increase|is|it|its|later|learn|limit|log|login|manage|monthly|more|next|no|not|now|ok|on|once|or"
    r"|per|please|purchase|raise|request|rerun|resume|retry|run|see|sharp|since|so|soon|start|switch|the|then|this"
    r"|to|today|tomorrow|tonight|try|until|unless|update|upgrade|use|via|view|visit|wait|we|weekly|when|which|while"
    r"|will|with|you|your|http|https|get|post|put|alert|error|errors|fatal|info|warn|warning|debug|code|status"
    r"|[a-z]+(?:ing|ed)",
    re.IGNORECASE,
)
_DASHES_TO_MINUS = str.maketrans("\u2010\u2011\u2012\u2013\u2212", "-----")
_NUMERIC_OFFSET_RE = re.compile(
    r"^(?:UTC|GMT)?([+-])(?:(\d{2})(\d{2})|(\d{1,2})(?::(\d{2})|\.(\d+))?)$",
    re.IGNORECASE,
)
# why: a zone may follow the time after a comma, a dash or a connecting word, in brackets, attached, and in any case.
_ZONE_CANDIDATE_RE = re.compile(
    r"[ \t]*(?:,[ \t]*)?(?:(?:tomorrow|today|tonight|daily|(?:every|each)[ \t]+day|hours|hrs|in|at)\b"
    r"[ \t]*(?:,[ \t]*)?)*"
    r"(?:(?P<offset>(?:(?:UTC|GMT)[ \t]*[+-][ \t]*|[+-])\d+(?:[:.]\d+)?|[+-][ \t]+\d{1,2}:\d{2})(?![A-Za-z0-9_])"
    r"|(?:[\u2014-][ \t]*)?(?:[(\[][ \t]*(?P<bracketed>[A-Za-z+-][A-Za-z0-9_/:+. -]*?)[ \t]*[)\]]"
    r"|(?P<region>[A-Za-z][A-Za-z0-9_+-]*(?:/[A-Za-z0-9_+-]+)+|[A-Za-z]{2,5}\d{1,2}[A-Za-z]{2,5})(?![A-Za-z0-9_/])"
    r"|(?P<words>[A-Za-z]+(?:[ \t]+[A-Za-z]+){0,4})(?![A-Za-z0-9_]|\.\w)))",
    re.IGNORECASE,
)
_RESET_WORDING_BEFORE_STAMP_RE = re.compile(
    r"\b(?:reset|retry|again|available|until|after)\w*\W{0,4}(?:(?:at|on|by|time)\W{0,4})?$", re.IGNORECASE
)
_ISO_RE = re.compile(r"(?P<iso>\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?)(?P<embedded_tz>Z|[+-]\d{2}:?\d{2})?")
# why: the hour may not run on into more digits, so the year of an ISO stamp after "resets at" is never read as a clock.
_CLOCK_RE = re.compile(
    rf"resets?\s+(?:(?:on\s+)?(?:"
    rf"(?P<month>{_MONTH_NAMES_PATTERN})\.?\s+(?P<day>\d{{1,2}})"
    rf"|(?P<weekday>{_WEEKDAY_NAMES_PATTERN})\.?"
    r")(?:,\s*|\s+))?"
    r"(?:at\s+)?(?P<hour>\d{1,2})(?!\d)(?::(?P<minute>\d{2}))?(?:[ \t]*(?P<meridiem>am|pm|a\.m\.|p\.m\.))?"
    rf"(?:(?:[ \t]*,[ \t]*|[ \t]+)(?:(?:on|next|this)[ \t]+)?(?:(?P<post_weekday>{_WEEKDAY_NAMES_PATTERN})\b\.?"
    rf"|(?P<post_month>{_MONTH_NAMES_PATTERN})\.?[ \t]+(?P<post_day>\d{{1,2}})(?!\d)))?",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class ResetTime:
    reset_at: datetime | None = None
    unknown_zone: str | None = None


def parse_reset_time_detail(text: str, now: datetime) -> ResetTime:
    text = text.translate(_DASHES_TO_MINUS)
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
        if match.group("embedded_tz"):
            resolved_zone, unknown_zone = _resolve_zone(match.group("embedded_tz"))
        else:
            line_start = text.rfind("\n", 0, match.start()) + 1
            after_reset_wording = _RESET_WORDING_BEFORE_STAMP_RE.search(text, line_start, match.start()) is not None
            resolved_zone, unknown_zone = _written_zone(text, match.end(), after_reset_wording)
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
    hours = int(match.group(2) or match.group(4))
    minutes = int(match.group(3) or match.group(5) or 0)
    if match.group(6):
        minutes = round(float(f"0.{match.group(6)}") * 60)
    if hours > 23 or minutes > 59:
        return None
    delta = timedelta(hours=hours, minutes=minutes)
    return timezone(-delta if match.group(1) == "-" else delta)


def _region_zone(name: str) -> tzinfo | None:
    if "/" not in name and not any(char.isdigit() for char in name):
        return None
    try:
        return ZoneInfo(name)
    except (KeyError, ValueError, OSError):
        folded = {key.casefold(): key for key in available_timezones()}.get(name.casefold())
    return ZoneInfo(folded) if folded else None


def _resolve_zone(name: str) -> tuple[tzinfo | None, str | None]:
    resolved = (
        _parse_numeric_offset("".join(name.split()))
        or _KNOWN_ZONES.get(" ".join(name.lower().split()))
        or _region_zone(name)
    )
    return (resolved, None) if resolved is not None else (None, name)


def _words_before_prose(words: list[str]) -> list[str]:
    for index, word in enumerate(words):
        if _PROSE_WORD_RE.fullmatch(word):
            return words[:index]
    return words


def _zone_in_words(words: list[str]) -> tuple[tzinfo | None, str | None]:
    first = words[0]
    lowered = [word.lower() for word in words]
    if lowered[0] in _AMBIGUOUS_ABBREVS:
        return None, first
    if lowered[0] in _KNOWN_ZONES and (first.isupper() or lowered[0] not in _PROSE_ABBREVS):
        return _KNOWN_ZONES[lowered[0]], None
    zone_words = _words_before_prose(words)
    if "time" in lowered[1 : len(zone_words)]:
        zone_words = zone_words[: lowered.index("time", 1) + 1]
    return _resolve_zone(" ".join(zone_words)) if zone_words else (None, None)


def _written_zone(text: str, time_end: int, after_reset_wording: bool) -> tuple[tzinfo | None, str | None]:
    candidate = _ZONE_CANDIDATE_RE.match(text, time_end)
    resolved, unknown = None, None
    if candidate is not None and candidate.group("words"):
        resolved, unknown = _zone_in_words(candidate.group("words").split())
    elif candidate is not None:
        resolved, unknown = _resolve_zone(
            candidate.group("offset") or candidate.group("bracketed") or candidate.group("region")
        )
    if resolved is not None:
        return resolved, None
    if unknown is None and after_reset_wording:
        later = _LATER_AMBIGUOUS_ABBREV_RE.match(text, time_end)
        unknown = later.group(1) if later else None
    # why: beside a log time stamp the next word is the log's own, so only an ambiguous abbreviation counts there.
    if unknown is None or not (after_reset_wording or unknown.lower() in _AMBIGUOUS_ABBREVS):
        return UTC, None
    return None, unknown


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
        hour = hour % 12 + (12 if meridiem.lower().startswith("p") else 0)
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
    resolved_zone, unknown_zone = _written_zone(text, match.end(), True)
    if resolved_zone is None:
        return ResetTime(unknown_zone=unknown_zone)
    local_now = now.astimezone(resolved_zone)
    month_name = match.group("month") or match.group("post_month")
    day_text = match.group("day") or match.group("post_day")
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
