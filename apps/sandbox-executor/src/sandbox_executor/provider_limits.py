from __future__ import annotations

import enum
import json
import re
from dataclasses import dataclass
from datetime import datetime

from sandbox_executor.provider_reset_time import (
    ResetTime as ResetTime,
)
from sandbox_executor.provider_reset_time import (
    parse_reset_time as parse_reset_time,
)
from sandbox_executor.provider_reset_time import (
    parse_reset_time_detail as parse_reset_time_detail,
)

CLAUDE_MODEL_FAMILIES = ("fable", "opus", "sonnet", "haiku")
JUDGED_TAIL_LINES = 8

_ESTABLISHED_WORDING = (
    re.compile(
        r"(?:HTTP|status|code|error)[\s:=]*429\b|\b429\b\W*(?:too\s+many|quota|rate(?:[\s_-]?limit(?:ed)?)?|resource(?:[\s_-]exhausted)?)|RESOURCE_EXHAUSTED"
        r"|quota\s+(?:exceeded|exhausted)|exceeded\s+(?:your|the)\s+(?:current\s+)?quota"
        r"|rate[\s_-]?limit(?:ed)?|too\s+many\s+requests|usage\s+limit"
        r"|spend(?:ing)?\s+limit|billing\s+(?:hard\s+)?limit|credit\s+balance\s+is\s+too\s+low|out\s+of\s+credits",
        re.IGNORECASE,
    ),
)
_WINDOW_LIMIT_RE = re.compile(r"\b(?:session|daily|weekly)[\s-]limit", re.IGNORECASE)
_FAMILIES_PATTERN = "|".join(CLAUDE_MODEL_FAMILIES)
_VERSION_PATTERN = r"\d+(?:\.\d+)*"
_MODEL_FAMILY_LIMIT_RE = re.compile(
    rf"\b(?:(?:hit|reached)\s+your\s+(?:{_FAMILIES_PATTERN})(?:\s+{_VERSION_PATTERN})?"
    rf"|(?:{_FAMILIES_PATTERN})\s+{_VERSION_PATTERN})\s+limit\b",
    re.IGNORECASE,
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

_STANDALONE_RESET_LINE_RE = re.compile(r"^\s*(?:resets?|retry[-_\s]?after|try\s+again|available)\b", re.IGNORECASE)
_AGY_ERROR_PREFIX = "AGY_ERROR:"
_INDIVIDUAL_QUOTA_PREFIX = "error: individual quota reached"
_JSON_ERROR_KEYS = ("short_error", "error", "message", "status", "detail", "reason", "type", "code", "error_code")
_JSON_DECODER = json.JSONDecoder()
# why: a runner states a limit behind error labels and the opening words of a limit sentence only; any other word
# why: before the limit wording marks a line that talks about a limit, such as a review text or a test name.
_LEAD_WORD_RE = re.compile(
    r"\d+[a-z]?\d*|"
    r"a|an|the|this|that|your|our|you|youve|youre|we|have|has|had|are|is|been|was|will|would|exceed|exceeds"
    r"|exceeded|reached|hit|over|with|api|error|errors|err|fatal|remote|graphql|gh|git|http|https|stream|agy"
    r"|request|requests|requested|url|server|response|returned|failed|failure|status|code|last|retry|limit"
    r"|unexpected|exception|unable|access|claude|ai|anthropic|openai|gemini|google|codex|github|antigravity"
    r"|model|account|accounts|org|orgs|organization|organizations|organisation|organisations|workspace|project"
    r"|user|team|plan|monthly|daily|weekly|hourly|current|total|secondary|primary|individual|third|party|quota"
    r"|resource|exhausted|to|from|provider|service|its|it|rejected|disconnected|before|completion|attempt|attempts"
    r"|after|when|talking|insufficient|core|warning|warn|info|currently|temporarily|upstream|client|gaxios|resourceexhausted|turn|sorry"
    # why: a failing test or a bug raises these, and the text behind them is not a provider answer.
    r"|(?!(?:assertion|type|value|attribute|name|key|index|import|syntax|runtime)(?:error|exception))"
    r"[a-z]+(?:error|exception)"
)
_EXCEPTION_MODULE_RE = re.compile(r"(?<![\w/.\\-])(?:[A-Za-z_]\w*\.)+(?=[A-Z]\w*(?:Error|Exception|Exhausted)\b)")
_PARENTHESES_RE = re.compile(r"\([^()]*\)")
# why: a diff, a quoted reply and a table print text that somebody else wrote.
_COPIED_LINE_RE = re.compile(r"\s*(?:[-+>|]|E\s{2,})")
_PATH_SEPARATORS = ("/", "\\", ".")
# why: wording that runs on into a longer name or into the subject of a bug, such as rate_limit_wait.py or rate limit
# why: handling, names a file, a symbol or a piece of code, not a limit.
_NAME_TAIL_RE = re.compile(
    r"(?:ed|s|ing)?(?:_?(?:error|exceeded|reached|exception))?(?![\w/\\-]|\.\w)"
    r"(?!\s+(?:tests?(?:\b|_)|(?:handling|handler|parser|parsing|checks?|rules?|detection|patterns?|classifier|logic"
    r"|wording)\b|(?:reached\s+)?(?:is|are|was|were)\s+(?:not|never|the|an?|(?!exceed|reach|exhaust)[a-z]+ed)\b))",
    re.IGNORECASE,
)
# why: single-quote delimiters exclude apostrophes between word chars so contractions like You've or org's stay intact.
_QUOTED_SPAN_RE = re.compile(
    r'"[^"\n]*"'
    r"|`[^`\n]*`"
    r"|(?<![A-Za-z0-9_])'(?:[^'\n]|(?<=[A-Za-z0-9_])'(?=[A-Za-z0-9_]))*'(?![A-Za-z0-9_])"
)


class LimitScope(enum.StrEnum):
    MODEL = "model"
    ACCOUNT = "account"
    UNNAMED = "unnamed"


@dataclass(frozen=True)
class LimitVerdict:
    scope: LimitScope
    reset_at: datetime | None = None
    unknown_zone: str | None = None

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
    reset = parse_reset_time_detail(text or "", now)
    return LimitVerdict(scope, reset.reset_at, reset.unknown_zone)


def strip_quoted_spans(text: str, *, keep_length: bool = False) -> str:
    if not text:
        return ""
    return _QUOTED_SPAN_RE.sub(lambda span: " " * len(span.group()) if keep_length else "", text)


def _json_error_field(key: str, value: object) -> str:
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        return ""
    stated = str(value).strip()
    if key in ("code", "error_code"):
        return f"code {stated}" if stated else ""
    if key == "status" and stated.isdigit():
        return f"status {stated}"
    return strip_quoted_spans(stated) if isinstance(value, str) else ""


def _json_error_fields(payload: dict[str, object]) -> list[str]:
    fields: list[str] = []
    for key in _JSON_ERROR_KEYS:
        value = payload.get(key)
        fields.extend(_json_error_fields(value) if isinstance(value, dict) else [_json_error_field(key, value)])
    return [stated for stated in fields if stated]


def _unquoted_json_payload(line: str) -> tuple[dict[str, object], int, int] | None:
    quoted = [match.span() for match in _QUOTED_SPAN_RE.finditer(line)]
    for brace in (match.start() for match in re.finditer(r"\{", line)):
        if any(start < brace < end for start, end in quoted):
            continue
        try:
            payload, payload_end = _JSON_DECODER.raw_decode(line, brace)
        except json.JSONDecodeError:
            continue
        if isinstance(payload, dict):
            return payload, brace, payload_end
    return None


def _is_lead_in(text: str) -> bool:
    words = re.findall(r"[a-z0-9]+", re.sub(r"['\u2019]", "", _PARENTHESES_RE.sub(" ", text).lower()))
    return all(_LEAD_WORD_RE.fullmatch(word) for word in words)


def _line_statements(line: str) -> list[str]:
    decoded = _unquoted_json_payload(line)
    if decoded is None:
        return [strip_quoted_spans(line)]
    payload, payload_start, payload_end = decoded
    label = strip_quoted_spans(line[:payload_start])
    # why: a payload behind anything but an error label is data that a test or a log line prints.
    fields = _json_error_fields(payload) if _is_lead_in(label) else []
    return [stated for stated in (label, *fields, strip_quoted_spans(line[payload_end:])) if stated.strip()]


def _leads_with_wording(stated: str, wording: tuple[re.Pattern[str], ...]) -> bool:
    if _COPIED_LINE_RE.match(stated):
        return False
    statement = _EXCEPTION_MODULE_RE.sub("", stated)
    found = [match for match in (pattern.search(statement) for pattern in wording) if match is not None]
    if not found:
        return False
    first = min(found, key=lambda match: match.start())
    lead_in = statement[: first.start()]
    if lead_in.endswith(_PATH_SEPARATORS) or _NAME_TAIL_RE.match(statement, first.end()) is None:
        return False
    return _is_lead_in(lead_in)


# why: a runner error line whose payload was cut short cannot be decoded, and it is still the runner's own line.
def _is_cut_runner_payload(line: str) -> bool:
    if not line.lstrip().startswith(_AGY_ERROR_PREFIX):
        return False
    return "{" in line and _unquoted_json_payload(line) is None


def _states_limit(line: str, wording: tuple[re.Pattern[str], ...]) -> bool:
    if _is_cut_runner_payload(line):
        return any(pattern.search(line) for pattern in wording)
    return any(_leads_with_wording(statement, wording) for statement in _line_statements(line))


def _stated_text(line: str) -> str:
    # why: a line break keeps the next field of a payload from being read as the zone of the reset before it.
    return line if _is_cut_runner_payload(line) else "\n".join(_line_statements(line))


def _stated_limit(text: str, wording: tuple[re.Pattern[str], ...], *, first_line_decides: bool = False) -> str | None:
    lines = [line for line in (text or "").splitlines() if line.strip()]
    deciding = lines[:1] if first_line_decides else lines
    if not any(_states_limit(line, wording) for line in deciding):
        return None
    return "\n".join(_stated_text(line) for line in lines)


def limit_stop_of_turn(
    exit_code: int | None,
    error_text: str,
    reply_text: str,
    now: datetime,
    *,
    runner_error: str | None = None,
) -> LimitVerdict | None:
    if exit_code == 0:
        return None
    if runner_error and runner_error.strip():
        # why: an error field is the runner's whole answer, so its opening line must state the limit and no other
        # why: stream is asked; a limit sentence on a later line of the field is quoted text.
        stated = _stated_limit(runner_error, _ALL_WORDING, first_line_decides=True)
    else:
        # why: the reply is model-authored and may quote a limit sentence, so only established wording counts there.
        stated = _stated_limit(_final_error_block(error_text), _ALL_WORDING) or _stated_limit(
            _last_non_empty_line(reply_text), _ESTABLISHED_WORDING
        )
    return named_limit(stated, now) if stated else None


def limit_scope_of_probe(exit_code: int | None, *streams: str, runner_error: str | None = None) -> LimitScope | None:
    if runner_error and runner_error.strip():
        stated = _stated_limit(runner_error, _ALL_WORDING, first_line_decides=True)
    else:
        # why: a probe that exited 0 printed a model reply, so the added wording needs a failed probe.
        wording = _ESTABLISHED_WORDING if exit_code == 0 else _ALL_WORDING
        judged = (_stated_limit(_final_error_block(stream), wording) for stream in streams)
        stated = next((answer for answer in judged if answer), None)
    return limit_scope(stated) if stated else None


def last_lines(text: str) -> str:
    tail = (text or "").strip().splitlines()[-JUDGED_TAIL_LINES:]
    return "\n".join(tail)


def _final_error_block(text: str) -> str:
    lines = [line for line in (text or "").splitlines() if line.strip()]
    if not lines:
        return ""
    last = lines[-1]
    if len(lines) >= 2 and _STANDALONE_RESET_LINE_RE.match(last) and lines[-2].lstrip().startswith(_AGY_ERROR_PREFIX):
        if len(lines) >= 3 and lines[-3].lstrip().lower().startswith(_INDIVIDUAL_QUOTA_PREFIX):
            return "\n".join(lines[-3:])
        return "\n".join(lines[-2:])
    return last


def _last_non_empty_line(text: str) -> str:
    written_lines = [line for line in (text or "").splitlines() if line.strip()]
    return written_lines[-1] if written_lines else ""
