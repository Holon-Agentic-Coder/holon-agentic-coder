from __future__ import annotations

import enum
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, tzinfo
from zoneinfo import ZoneInfo

CLAUDE_MODEL_FAMILIES = ("fable", "opus", "sonnet", "haiku")
JUDGED_TAIL_LINES = 8

_ESTABLISHED_WORDING = (
    re.compile(
        r"(?:HTTP|status|code|error)[\s:=]*429\b|\b429\b\W*(?:too\s+many|quota|rate|resource)|RESOURCE_EXHAUSTED"
        r"|quota\s+(?:exceeded|exhausted)|exceeded\s+(?:your|the)\s+(?:current\s+)?quota"
        r"|rate[\s_-]?limit(?:ed)?|too\s+many\s+requests|usage\s+limit"
        r"|spend(?:ing)?\s+limit|billing\s+(?:hard\s+)?limit|credit\s+balance\s+is\s+too\s+low|out\s+of\s+credits",
        re.IGNORECASE,
    ),
)
_WINDOW_LIMIT_RE = re.compile(r"\b(?:session|daily|weekly)[\s-]limit", re.IGNORECASE)
_MODEL_FAMILY_LIMIT_RE = re.compile(
    rf"\b(?:hit|reached)\s+your\s+(?:{'|'.join(CLAUDE_MODEL_FAMILIES)})\s+limit", re.IGNORECASE
)
_ADDED_WORDING = (_WINDOW_LIMIT_RE, _MODEL_FAMILY_LIMIT_RE, re.compile(r"\busage-limit", re.IGNORECASE))
_ALL_WORDING = (*_ESTABLISHED_WORDING, *_ADDED_WORDING)

_EXPLICIT_MODEL_LIMIT_RE = re.compile(
    r"for\s+this\s+model"
    r"|\bmodel(?:'s)?\s+(?:spend|spending|rate|usage|token)\s+limit"
    r"|per-model\s+limit",
    re.IGNORECASE,
)
_SWITCH_MODEL_HINT_RE = re.compile(r"switch\s+to\s+(?:another|a\s+different)\s+model", re.IGNORECASE)
_ACCOUNT_WORDING = (
    re.compile(
        r"(?:\borg\b|\borg's|organi[sz]ation|\baccount\b|\bworkspace\b|\bbilling\b)[^\n]{0,40}?"
        r"(?:limit|quota|spend|spending|budget)",
        re.IGNORECASE,
    ),
    re.compile(r"credit\s+balance\s+is\s+too\s+low|individual\s+quota\s+reached", re.IGNORECASE),
    _WINDOW_LIMIT_RE,
)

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
_ISO_RE = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:\d{2})?")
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
# why: the hour may not run on into more digits, so the year of an ISO stamp after "resets at" is never read as a clock.
_CLOCK_RE = re.compile(
    rf"resets?\s+(?:(?:on\s+)?(?P<month>{_MONTH_NAMES_PATTERN})\.?\s+(?P<day>\d{{1,2}})(?:,\s*|\s+))?"
    r"(?:at\s+)?(?P<hour>\d{1,2})(?!\d)(?::(?P<minute>\d{2}))?\s*(?P<meridiem>am|pm)?"
    r"(?:\s*\((?P<zone>[A-Za-z][A-Za-z0-9_/+-]*)\))?",
    re.IGNORECASE,
)


class LimitScope(enum.StrEnum):
    MODEL = "model"
    ACCOUNT = "account"
    UNNAMED = "unnamed"


@dataclass(frozen=True)
class LimitVerdict:
    scope: LimitScope
    reset_at: datetime | None = None

    @property
    def account_wide(self) -> bool:
        return self.scope is LimitScope.ACCOUNT


def limit_scope(text: str) -> LimitScope:
    judged = text or ""
    # why: explicit per-model wording names the exhausted scope even when the sentence also mentions the account.
    if _EXPLICIT_MODEL_LIMIT_RE.search(judged) or _MODEL_FAMILY_LIMIT_RE.search(judged):
        return LimitScope.MODEL
    # why: an org or account limit outranks a "switch model" hint because no other model on the provider can succeed.
    if any(pattern.search(judged) for pattern in _ACCOUNT_WORDING):
        return LimitScope.ACCOUNT
    if _SWITCH_MODEL_HINT_RE.search(judged):
        return LimitScope.MODEL
    return LimitScope.UNNAMED


def limit_scope_in_text(text: str, *, established_only: bool = False) -> LimitScope | None:
    judged = text or ""
    wording = _ESTABLISHED_WORDING if established_only else _ALL_WORDING
    if not any(pattern.search(judged) for pattern in wording):
        return None
    return limit_scope(judged)


def named_limit(text: str, now: datetime) -> LimitVerdict:
    scope = limit_scope(text)
    return LimitVerdict(scope, parse_reset_time(text or "", now))


def limit_stop_in_error_text(text: str, now: datetime) -> LimitVerdict | None:
    scope = limit_scope_in_text(text)
    return LimitVerdict(scope, parse_reset_time(text or "", now)) if scope is not None else None


def limit_stop_of_turn(exit_code: int | None, error_text: str, reply_text: str, now: datetime) -> LimitVerdict | None:
    if exit_code == 0:
        return None
    error_tail, reply_line = last_lines(error_text), _last_non_empty_line(reply_text)
    # why: the reply is model-authored and may quote a limit sentence, so only long-established wording counts there.
    for judged, established_only in ((error_tail, False), (reply_line, True)):
        scope = limit_scope_in_text(judged, established_only=established_only)
        if scope is not None:
            return LimitVerdict(scope, parse_reset_time(judged, now))
    return None


def limit_scope_of_probe(exit_code: int | None, output: str) -> LimitScope | None:
    # why: wording the probe always recognised keeps its reach over the whole output, so a 429 line above a stack trace
    # why: still answers quota; a probe that exited 0 printed a model reply, so the added wording needs a failed probe.
    established_scope = limit_scope_in_text(output, established_only=True)
    if established_scope is not None or exit_code == 0:
        return established_scope
    return limit_scope_in_text(last_lines(output))


def last_lines(text: str) -> str:
    tail = (text or "").strip().splitlines()[-JUDGED_TAIL_LINES:]
    return "\n".join(tail)


def _last_non_empty_line(text: str) -> str:
    written_lines = [line for line in (text or "").splitlines() if line.strip()]
    return written_lines[-1] if written_lines else ""


def parse_reset_time(text: str, now: datetime) -> datetime | None:
    for candidate_reset in (_relative_reset(text, now), _iso_reset(text, now), _clock_reset(text, now)):
        # why: a retry-after of zero names a reset that is already due, which is not the same as naming none.
        if candidate_reset is not None and candidate_reset >= now:
            return candidate_reset
    return None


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


def _iso_reset(text: str, now: datetime) -> datetime | None:
    for match in _ISO_RE.finditer(text):
        try:
            parsed = datetime.fromisoformat(match.group(0).replace("Z", "+00:00"))
        except ValueError:
            continue
        parsed = parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
        if parsed > now:
            return parsed
    return None


def _zone_or_utc(zone: str | None) -> tzinfo:
    if not zone:
        return UTC
    try:
        return ZoneInfo(zone)
    except (KeyError, ValueError, OSError):
        return UTC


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


def _clock_reset(text: str, now: datetime) -> datetime | None:
    match = _CLOCK_RE.search(text)
    if not match:
        return None
    hour = int(match.group("hour"))
    minute = int(match.group("minute") or 0)
    meridiem = match.group("meridiem")
    if meridiem:
        hour = hour % 12 + (12 if meridiem.lower() == "pm" else 0)
    if hour > 23 or minute > 59:
        return None
    local_now = now.astimezone(_zone_or_utc(match.group("zone")))
    month_name, day_text = match.group("month"), match.group("day")
    if month_name and day_text:
        dated_reset = _dated_clock_target(local_now, month_name, day_text, hour, minute)
        return dated_reset.astimezone(UTC) if dated_reset is not None else None
    same_day_reset = local_now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    next_reset = same_day_reset if same_day_reset > local_now else same_day_reset + timedelta(days=1)
    return next_reset.astimezone(UTC)
