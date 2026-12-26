from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta, timezone, tzinfo
from zoneinfo import ZoneInfo, available_timezones

_HOURS, _MINUTES, _SECONDS = r"h|hours?|hrs?", r"m|mins?|minutes?", r"s|secs?|seconds?"
_UNIT_SECONDS = {"h": 3600, "m": 60, "s": 1}
_AMOUNT = r"\d{1,6}(?:\.\d+)?"
# why: a number that runs on into a date or a clock time is a stamp for the other readers, not a count of seconds.
_RETRY_AFTER_RE = re.compile(
    rf"(?i)retry[-_\s]?after\W+({_AMOUNT})(?![-:.]?\d)\s*(?P<unit>{_HOURS}|{_MINUTES}|{_SECONDS})?\b"
)
# why: a duration counts only after reset wording, so an elapsed time such as "failed after 30s" is never a reset.
_RELATIVE_RE = re.compile(
    r"(?i)\b(?:(?:retry|resets?|try\s+again|available|wait|cooldown)[^\n]{0,40}?\bin"
    r"|(?:resets?|try\s+again|available(?:\s+again)?)\s+after)\s+"
    rf"(?={_AMOUNT}\s*[hms])(?:({_AMOUNT})\s*(?:{_HOURS}))?\s*(?:({_AMOUNT})\s*(?:{_MINUTES}))?\s*"
    rf"(?:({_AMOUNT})\s*(?:{_SECONDS}))?\b"
)
_MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")
_MONTH_NAMES_PATTERN = rf"(?:{'|'.join(_MONTHS)})(?:r?uary|ch|il|[ey]|ust|t(?:ember)?|(?:o|em)ber)?"
_WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
_WEEKDAY_NAMES_PATTERN = r"(?:mon|tues?|wed(?:nes)?|thu(?:rs?)?|fri|sat(?:ur)?|sun)(?:day)?"

# why: only names with one fixed offset are listed; IST, CST, BST and AST each have several meanings and stay unknown.
_ZONE_NAMES_BY_OFFSET_HOURS = {
    0: "utc|gmt|z|wet|coordinated universal time|greenwich mean time",
    1: "west|cet|central european time",
    2: "cest|eet|central european summer time|eastern european time",
    3: "eest|eastern european summer time",
    5.5: "india standard time",
    8: "awst|hkt|sgt|australian western standard time|singapore standard time|hong kong time|beijing time",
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
# why: in lower case these two are ordinary English words far more often than zone abbreviations.
_PROSE_ABBREVS = frozenset({"wet", "west"})
# why: a sentence may run on after the time; any word that is not one of these is a written zone and never read as UTC.
_PROSE_WORD_RE = re.compile(
    r"(?i:a|again|also|an|and|any|are|as|ask|at|before|but|by|check|click|contact|daily|done|due|each|every|first|for|from"
    r"|go|if|in|increase|is|it|its|later|learn|limit|log|login|manage|monthly|more|next|no|not|now|ok|on|once|or|per"
    r"|please|purchase|raise|request|rerun|resume|retry|run|see|sharp|since|so|soon|start|switch|the|then|this|to"
    r"|today|tomorrow|tonight|try|until|unless|update|upgrade|use|via|view|visit|wait|we|weekly|when|which|while|will"
    r"|with|you|your|http|https|get|post|put|alert|error|errors|fatal|info|warn|warning|debug|code|status|ai|am|api|be"
    r"|cli|faq|gpt|id|ids|ide|json|llm|may|of|pm|sdk|url)"
)
_NO_ZONE_WORD_RE = re.compile(rf"{_PROSE_WORD_RE.pattern}|(?!beijing)[a-z]+(?:ing|ed)", re.IGNORECASE)
_DATE_KEYS = frozenset({"month", "last_month", "iso_date"})
_DASHES_TO_MINUS = str.maketrans("\u2010\u2011\u2012\u2013\u2212", "-----")
_NUMERIC_OFFSET_RE = re.compile(r"^(?:UTC|GMT)?([+-])(?:(\d{2})(\d{2})|(\d{1,2})(?::(\d{2})|\.(\d+))?)$", re.I)
_DOTTED_ABBREV_RE = re.compile(r"(?<![\w.])(?!(?:[ap]\.m|e\.g|i\.e)\b)[a-z](?:\.[a-z])+\b\.?", re.I)
# why: a zone may follow the time after a comma, a dash or a connecting word, in brackets, attached, and in any case.
_ZONE_CANDIDATE_RE = re.compile(
    r"(?i)[ \t]*(?:[,/|][ \t]*)?(?:(?:tomorrow|today|tonight|daily|(?:every|each)[ \t]+day|hours|hrs|sharp|in|at|by)\b"
    r"[ \t]*(?:,[ \t]*)?)*"
    r"(?:(?P<offset>(?:(?:UTC|GMT)[ \t]*[+-][ \t]*|[+-])\d+(?:[:.]\d+)?|[+-][ \t]+\d{1,2}:\d{2})(?![A-Za-z0-9_])"
    r"|(?:[\u2014-][ \t]*)?(?:[(\[][ \t]*(?P<bracketed>[^()\[\]\n]+?)[ \t]*[)\]]"
    r"|(?P<region>[A-Za-z][A-Za-z0-9_+-]*(?:/[A-Za-z0-9_+-]+)+|[A-Za-z]{2,5}\d{1,2}[A-Za-z]{2,5})(?![A-Za-z0-9_/])"
    r"|(?P<words>[A-Za-z]+(?:[ \t]+[A-Za-z]+){0,4})(?![A-Za-z0-9_]|\.\w)))"
)
_NAMED_ZONES_PATTERN = "|".join(sorted({*_KNOWN_ZONES, *_AMBIGUOUS_ABBREVS} - {"z", *_PROSE_ABBREVS}, key=len)[::-1])
# why: a zone written anywhere later on the line still belongs to the reset, so UTC needs a line without one.
_LATER_ZONE_RE = re.compile(
    r"(?P<offset>(?i:\b(?:UTC|GMT)[ \t]*[+-][ \t]*\d{1,2}(?::?\d{2}|\.\d+)?|(?<![\w:.+-])[+-]\d{2}:?\d{2})(?![\w:]))"
    r"|(?P<region>(?<![\w/.:-])[A-Za-z]+(?:/[A-Za-z0-9_+-]+)+)"
    rf"|(?P<name>\b(?i:{_NAMED_ZONES_PATTERN}|local[ \t]+time)\b)"
    r"|(?P<phrase>\b(?:[A-Z][A-Za-z]*[ \t]+){1,4}[Tt]ime\b)"
    r"|(?P<capitals>(?<![\w/.-])[A-Z]{2,5}(?![\w/-]|\.\w))"
)
# why: a time zone that is only spoken of, such as "your timezone", is a zone that cannot be read.
_ZONE_WORDING_RE = re.compile(
    r"(?i)\b(?:(?!(?:the|a|in)\b)[a-z]+[ \t]+)?time[ \t-]?zone\b(?:[ \t]*(?:[:=]|is\b)[ \t]*[a-z]+)?"
    r"|\byour[ \t]+(?:[a-z]+[ \t]+)?time\b|(?<=\bin the )[a-z]+[ \t]+time\b"
)
_NAMES_A_ZONE_NEXT_RE = re.compile(r"\b(?:in|times?|(?:time)?zone)\W+(?:(?:is|are)\W+)?$", re.IGNORECASE)
_CLOCK_IN_BRACKETS_RE = re.compile(r"\b\d{1,2}(?::\d{2})?[ \t]*[ap]\.?m\b", re.IGNORECASE)
_DURATION_WORD_RE = re.compile(rf"(?i)~?\d+(?:\.\d+)?(?:{_HOURS}|{_MINUTES}|{_SECONDS}|d)?|days?|{_HOURS}|{_MINUTES}")
_RESET_WORDING_BEFORE_STAMP_RE = re.compile(
    r"\b(?:reset|retry|again|available|until|after)\w*\W{0,4}(?:(?:at|on|by|time|is|will|be)\W{0,4}){0,3}$", re.I
)
_ISO_RE = re.compile(r"(?P<iso>\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?)(?P<embedded_tz>Z|[+-]\d{2}:?\d{2})?")


def _date_pattern(prefix: str) -> str:
    return (
        rf"(?:(?:on|next|this)[ \t]+)?(?:the[ \t]+)?(?:(?P<{prefix}weekday>{_WEEKDAY_NAMES_PATTERN})\b\.?"
        rf"(?:,?[ \t]+(?:the[ \t]+)?(?=\d|{_MONTH_NAMES_PATTERN}))?)?(?:(?:"
        rf"(?P<{prefix}month>{_MONTH_NAMES_PATTERN})\b\.?[ \t]+(?P<{prefix}day>\d{{1,2}})(?:st|nd|rd|th)?(?![\d:])"
        rf"|(?P<{prefix}first_day>\d{{1,2}})(?:st|nd|rd|th)?[ \t]+(?:of[ \t]+)?"
        rf"(?P<{prefix}last_month>{_MONTH_NAMES_PATTERN})\b\.?)"
        rf"(?:,?[ \t]+(?P<{prefix}year>\d{{4}})(?![\d:]))?|(?P<{prefix}iso_date>\d{{4}}-\d{{2}}-\d{{2}})(?![\dT]))?"
    )


# why: the hour may not run on into digits, a dash or a slash, so a date after "resets at" is never read as a clock.
_CLOCK_RE = re.compile(
    rf"(?i)resets?\s+(?:{_date_pattern('')}(?:,\s*|\s+))?(?:at\s+)?"
    r"(?P<hour>\d{1,2})(?![\d/]|-\d|\.\d+\.)(?:[:.](?P<minute>\d{2})(?!\d)(?::(?P<second>\d{2})(?:\.\d+)?)?)?"
    r"(?:[ \t]*o['\u2019]?clock\b)?(?:[ \t]*(?P<meridiem>[ap]m|[ap]\.m\b\.?))?"
    rf"(?:(?:[ \t]*,[ \t]*|[ \t]+){_date_pattern('post_')}(?![A-Za-z\d]))?"
)
_DAY_GAP_PATTERN = (
    r"[ \t]*(?:\([^()]*\)[ \t]*)??(?:[)\]][ \t]*)?(?![ \t,]*[(\[]\d+/\d+[)\]])(?:[,(\[-][ \t]*){0,2}"
    r"(?:(?:time(?:[ \t-]?zone)?|sharp|again|this|next|the|on|coming|following)\b[ \t,]*)*?"
)
_DATE_BEHIND_RE = re.compile(
    rf"(?i){_DAY_GAP_PATTERN}(?={_WEEKDAY_NAMES_PATTERN}|{_MONTH_NAMES_PATTERN}|\d){_date_pattern('')}(?![A-Za-z\d])"
)
# why: a number in front of a noun, such as "3/5 messages used" or "3rd attempt", counts something and is no day.
_UNREAD_DAY_BEHIND_RE = re.compile(
    rf"(?i){_DAY_GAP_PATTERN}(?:on[ \t]+(?:the[ \t]+)?\d|(?:next[ \t]+(?:week|month)|day[ \t]+after)\b"
    r"|in[ \t]+(?:[\w-]+[ \t]+){1,4}?(?:day|week|month)s?\b"
    r"|(?:\d{1,2}\.\d{1,2}\.(?:\d{2,4})?|\d{1,2}([/-])\d{1,2}\1\d{2,4}|\d{4}([/.])\d{1,2}\2\d{1,2})(?![\w/])"
    r"|(?:\d{1,2}(?:st|nd|rd|th)|(?:3[01]|[012]?\d)/(?:3[01]|[012]?\d))(?![\w/])"
    rf"(?![ \t]+(?!(?:{_PROSE_WORD_RE.pattern}|{_NAMED_ZONES_PATTERN})\b)(?-i:[a-z])))"
)


@dataclass(frozen=True)
class ResetTime:
    reset_at: datetime | None = None
    unknown_zone: str | None = None


def parse_reset_time_detail(text: str, now: datetime) -> ResetTime:
    text = _DOTTED_ABBREV_RE.sub(lambda found: found.group().replace(".", ""), text.translate(_DASHES_TO_MINUS))
    # why: a retry-after of zero names a reset that is already due, which is not the same as naming none.
    if (relative_reset := _relative_reset(text, now)) is not None and relative_reset >= now:
        return ResetTime(reset_at=relative_reset)
    iso_reset, clock_reset = _iso_reset(text, now), _clock_reset(text, now)
    for named in (iso_reset, clock_reset):
        if named.reset_at is not None and named.reset_at >= now:
            return named
    return ResetTime(unknown_zone=clock_reset.unknown_zone or iso_reset.unknown_zone)


def parse_reset_time(text: str, now: datetime) -> datetime | None:
    detail = parse_reset_time_detail(text, now)
    return detail.reset_at


def _relative_reset(text: str, now: datetime) -> datetime | None:
    if retry_after_match := _RETRY_AFTER_RE.search(text):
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
            before = _RESET_WORDING_BEFORE_STAMP_RE.search(text[: match.start()].rpartition("\n")[2])
            resolved_zone, unknown_zone = _written_zone(text, match.end(), before is not None)
        if resolved_zone is None:
            first_unknown = first_unknown or unknown_zone
            continue
        parsed = naive.replace(tzinfo=resolved_zone).astimezone(UTC)
        if parsed > now:
            return ResetTime(reset_at=parsed)
    return ResetTime(unknown_zone=first_unknown)


def _parse_numeric_offset(zone: str) -> tzinfo | None:
    if not (match := _NUMERIC_OFFSET_RE.match(zone)):
        return None
    hours = int(match.group(2) or match.group(4))
    minutes = int(match.group(3) or match.group(5) or round(float(f"0.{match.group(6) or 0}") * 60))
    if hours > 23 or minutes > 59:
        return None
    delta = timedelta(hours=hours, minutes=minutes)
    return timezone(-delta if match.group(1) == "-" else delta)


def _region_zone(name: str) -> tzinfo | None:
    if "/" not in name and not any(char.isdigit() for char in name):
        return None
    known_name = {key.casefold(): key for key in available_timezones()}.get(name.casefold())
    return ZoneInfo(known_name) if known_name else None


def _resolve_zone(name: str) -> tuple[tzinfo | None, str | None]:
    known = _KNOWN_ZONES.get(" ".join(name.lower().split()))
    resolved = known or _parse_numeric_offset("".join(name.split())) or _region_zone(name)
    return (resolved, None) if resolved is not None else (None, name)


def _zone_in_words(words: list[str]) -> tuple[tzinfo | None, str | None]:
    first, lowered = words[0], [word.lower() for word in words]
    if lowered[0] == "timezone" or lowered[:2] == ["time", "zone"]:
        return None, None
    if lowered[0] in _AMBIGUOUS_ABBREVS:
        return None, first
    if lowered[0] in _KNOWN_ZONES and (first.isupper() or lowered[0] not in _PROSE_ABBREVS):
        return _KNOWN_ZONES[lowered[0]], None
    # why: a phrase that ends in "time" is a zone name even when a word in it looks like an ordinary verb form.
    if "time" in lowered[1:]:
        phrase = words[: lowered.index("time", 1) + 1]
        if not any(_PROSE_WORD_RE.fullmatch(word) for word in phrase):
            return _resolve_zone(" ".join(phrase))
    zone_end = next((index for index, word in enumerate(words) if _NO_ZONE_WORD_RE.fullmatch(word)), len(words))
    return _resolve_zone(" ".join(words[:zone_end])) if zone_end else (None, None)


def _later_zone(token: re.Match[str]) -> tuple[tzinfo | None, str | None]:
    if token.group("offset") or token.group("region"):
        resolved, unknown = _resolve_zone(token.group())
        # why: a slash joins ordinary words and paths too, so a lower-case pair that is no region names no zone.
        return (resolved, unknown) if resolved or token.group("offset") or token.group()[0].isupper() else (None, None)
    return _zone_in_words(token.group().split())


def _zone_in_brackets(content: str) -> tuple[tzinfo | None, str | None]:
    resolved, unknown = _resolve_zone(content)
    if resolved is not None:
        return resolved, None
    words = re.findall(r"[^\s,;:]+", content)
    if all(_NO_ZONE_WORD_RE.fullmatch(word) or _DURATION_WORD_RE.fullmatch(word) for word in words):
        return None, None
    zones = [zone for zone, _ in map(_later_zone, _LATER_ZONE_RE.finditer(content)) if zone is not None]
    offsets = {zone.utcoffset(None) for zone in zones} - {None}
    # why: a clock time in the brackets belongs to the zone beside it, not to the reset in front of them.
    if not zones or len(offsets) > 1 or _CLOCK_IN_BRACKETS_RE.search(content):
        return None, unknown
    return next((zone for zone in zones if zone.utcoffset(None) is None), zones[0]), None


def _zone_later_on_line(text: str, time_end: int) -> tuple[tzinfo | None, str | None]:
    rest = text[time_end:].partition("\n")[0]
    for token in _LATER_ZONE_RE.finditer(rest):
        resolved, unknown = _later_zone(token)
        if resolved is None and unknown is None:
            continue
        between = rest[: token.start()]
        if re.search(r";|[.!?]\s.*\w", between):
            is_strong = resolved or token.group("offset") or token.group("name") or token.group("phrase")
            if not is_strong and not _NAMES_A_ZONE_NEXT_RE.search(between):
                continue
            # why: a zone in another sentence may belong to something else, so it is neither used nor replaced by UTC.
            if resolved is None or resolved.utcoffset(None) != timedelta(0):
                return None, token.group()
        return resolved, unknown
    wording = _ZONE_WORDING_RE.search(rest)
    return (None, wording.group()) if wording else (UTC, None)


def _written_zone(text: str, time_end: int, after_reset_wording: bool) -> tuple[tzinfo | None, str | None]:
    candidate = _ZONE_CANDIDATE_RE.match(text, time_end)
    resolved, unknown = None, None
    if candidate is not None and candidate.group("words"):
        resolved, unknown = _zone_in_words(candidate.group("words").split())
    elif candidate is not None and candidate.group("bracketed"):
        resolved, unknown = _zone_in_brackets(candidate.group("bracketed"))
    elif candidate is not None:
        resolved, unknown = _resolve_zone(candidate.group("offset") or candidate.group("region"))
    if resolved is None and unknown is None and after_reset_wording:
        return _zone_later_on_line(text, time_end)
    # why: beside a log time stamp the next word is the log's own, so only an ambiguous abbreviation counts there.
    if resolved is None and not after_reset_wording and (unknown or "").lower() not in _AMBIGUOUS_ABBREVS:
        return UTC, None
    return resolved, unknown


def _dated_clock_target(local_now: datetime, stated: dict[str, str], clock: time) -> datetime | None:
    try:
        if "iso_date" in stated:
            return datetime.combine(date.fromisoformat(stated["iso_date"]), clock, local_now.tzinfo)
        month = _MONTHS.index((stated.get("month") or stated["last_month"])[:3].lower()) + 1
        day = date(int(stated.get("year", local_now.year)), month, int(stated.get("day") or stated["first_day"]))
        candidate = datetime.combine(day, clock, local_now.tzinfo)
        return candidate if candidate > local_now or "year" in stated else candidate.replace(year=local_now.year + 1)
    except ValueError:
        return None


def _next_clock_target(local_now: datetime, stated: dict[str, str], clock: time) -> datetime:
    weekday_name = stated.get("weekday")
    days_ahead = (_WEEKDAYS.index(weekday_name[:3].lower()) - local_now.weekday()) % 7 if weekday_name else 0
    candidate = datetime.combine(local_now.date() + timedelta(days=days_ahead), clock, local_now.tzinfo)
    return candidate if candidate > local_now else candidate + timedelta(days=7 if weekday_name else 1)


def _clock_time(match: re.Match[str]) -> time | None:
    hour = int(match.group("hour"))
    if meridiem := match.group("meridiem"):
        hour = hour % 12 + (12 if meridiem.lower().startswith("p") else 0)
    try:
        return time(hour, int(match.group("minute") or 0), int(match.group("second") or 0))
    except ValueError:
        return None


# why: a day behind the zone that cannot be read must not give an earlier reset, and a second limit has its own day.
def _day_behind_zone(text: str, time_end: int) -> dict[str, str] | None:
    rest = re.split(r"(?i)[;\n]|\b(?:resets?|limits?|quota)\b", text[time_end:], maxsplit=1)[0]
    zone = _ZONE_CANDIDATE_RE.match(rest)
    zone_end = re.compile(r"[A-Za-z]+").match(rest, zone.start("words")) if zone and zone["words"] else zone
    later_zones = (token for token in _LATER_ZONE_RE.finditer(rest) if _later_zone(token)[0] is not None)
    ends = [0, *(found.end() for found in (zone_end, next(later_zones, None)) if found is not None)]
    if found := next(filter(None, (_DATE_BEHIND_RE.match(rest, end) for end in ends)), None):
        return {name: value for name, value in found.groupdict().items() if value}
    return None if any(_UNREAD_DAY_BEHIND_RE.match(rest, end) for end in ends) else {}


def _clock_reset(text: str, now: datetime) -> ResetTime:
    match = _CLOCK_RE.search(text)
    clock = _clock_time(match) if match else None
    if match is None or clock is None:
        return ResetTime()
    resolved_zone, unknown_zone = _written_zone(text, match.end(), True)
    if resolved_zone is None:
        return ResetTime(unknown_zone=unknown_zone)
    local_now = now.astimezone(resolved_zone)
    stated = {name.removeprefix("post_"): value for name, value in match.groupdict().items() if value}
    if not stated.keys() & {"weekday", *_DATE_KEYS}:
        stated = _day_behind_zone(text, match.end())
    if stated is None:
        return ResetTime()
    target = (_dated_clock_target if stated.keys() & _DATE_KEYS else _next_clock_target)(local_now, stated, clock)
    return ResetTime(reset_at=target.astimezone(UTC) if target is not None else None)
