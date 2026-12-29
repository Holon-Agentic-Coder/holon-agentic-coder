from __future__ import annotations

import ast
import enum
import json
import re
from dataclasses import dataclass
from datetime import datetime

from sandbox_executor.provider_limit_mentions import CLAUDE_MODEL_FAMILIES as CLAUDE_MODEL_FAMILIES
from sandbox_executor.provider_limit_mentions import (
    has_words_of_a_mention,
    introduces_printed_data,
    is_copied_line,
    only_mentions_a_limit,
    opens_like_a_provider_message,
)
from sandbox_executor.provider_limit_mentions import strip_quoted_spans as strip_quoted_spans
from sandbox_executor.provider_reset_time import ResetTime as ResetTime
from sandbox_executor.provider_reset_time import parse_reset_time as parse_reset_time
from sandbox_executor.provider_reset_time import parse_reset_time_detail as parse_reset_time_detail

JUDGED_TAIL_LINES = 8

_ESTABLISHED_WORDING = (
    re.compile(
        r"(?i)(?:HTTP|status|code|error)[\s:=]*429\b|\b429\b[^\w#]*(?:too\s+many|(?:insufficient[\s_-])?quota|rate(?:[\s_-]?limit(?:ed)?)?|resource(?:[\s_-]exhausted)?)|RESOURCE_EXHAUSTED"
        r"|quota\s+(?:exceeded|exhausted)|exceeded\s+(?:your|the)\s+(?:current\s+)?quota"
        r"|rate[\s_-]?limit(?:ed)?|too\s+many\s+requests|usage\s+limit|temporarily\s+limiting\s+requests"
        r"|spend(?:ing)?\s+limit|billing\s+(?:hard\s+)?limit|credit\s+balance\s+is\s+too\s+low|out\s+of\s+credits"
    ),
)
_WINDOW_LIMIT_RE = re.compile(r"\b(?:session|daily|weekly)[\s-]limit", re.IGNORECASE)
_FAMILIES_PATTERN = "|".join(CLAUDE_MODEL_FAMILIES)
_VERSION_PATTERN = r"\d+(?:\.\d+)*"
_MODEL_FAMILY_LIMIT_RE = re.compile(
    rf"(?i)\b(?:(?:hit|reached)\s+your\s+(?:{_FAMILIES_PATTERN})(?:\s+{_VERSION_PATTERN})?"
    rf"|(?:{_FAMILIES_PATTERN})\s+{_VERSION_PATTERN})\s+limit\b"
)
_ADDED_WORDING = (_WINDOW_LIMIT_RE, _MODEL_FAMILY_LIMIT_RE, re.compile(r"\busage-limit", re.IGNORECASE))
_ALL_WORDING = (*_ESTABLISHED_WORDING, *_ADDED_WORDING)

_EXPLICIT_MODEL_LIMIT_RE = re.compile(
    r"(?i)for\s+this\s+model|\bmodel(?:'s)?\s+(?:spend|spending|rate|usage|token)\s+limit|per-model\s+limit"
)
_SWITCH_MODEL_HINT_RE = re.compile(r"switch\s+to\s+(?:another|a\s+different)\s+model", re.IGNORECASE)
_ACCOUNT_WORDING = (
    re.compile(
        r"(?i)(?:\borg\b|\borg's|organi[sz]ation|\baccount\b|\bworkspace\b|\bbilling\b)[^\n]{0,40}?"
        r"(?:limit|quota|spend|spending|budget)"
    ),
    re.compile(r"credit\s+balance\s+is\s+too\s+low|individual\s+quota\s+reached", re.IGNORECASE),
    _WINDOW_LIMIT_RE,
)

_STANDALONE_RESET_LINE_RE = re.compile(
    r"(?i)^\s*(?:please\s+|(?:your\s+|the\s+)?(?:limit|quota|usage)\s+(?:will\s+)?)?"
    r"(?:resets?|retry[-_\s]?after|try\s+again|available)\b"
)
_AGY_ERROR_PREFIX = "AGY_ERROR:"
_INDIVIDUAL_QUOTA_PREFIX = "error: individual quota reached"
_JSON_ERROR_KEYS = ("short_error", "error", "message", "status", "detail", "reason", "type", "code", "error_code")
_PAYLOAD_TOKEN_RE = re.compile(
    r"[{}\[\]()\\]"
    r"|\"{3}(?:[^\"\\]|\\.|\"(?!\"\"))*+(?:\"{3}|\\?\Z)|'{3}(?:[^'\\]|\\.|'(?!''))*+(?:'{3}|\\?\Z)"
    r"|\"(?:[^\"\\]|\\.)*+(?:\"|\\?\Z)|'(?:[^'\\]|\\.)*+(?:'|\\?\Z)",
    re.DOTALL,
)
_TEXT_BETWEEN_PAYLOAD_TOKENS_RE = re.compile(
    r"(?:[\s,:.+-]|\d[\w.]*|(?:true|false|none|set|null|nan|infinity)\b|[bru]{1,2}\Z)*+", re.IGNORECASE
)
_EMPTY_PAYLOAD_RE = re.compile(r"\{\s*\}")
_BRACKET_STEPS = {"[": 1, "(": 1, "]": -1, ")": -1}
# why: Python reads no literal with more open brackets than this, so only its less deep part can be a payload.
_PYTHON_BRACKET_LIMIT = 200
_EXCEPTION_MODULE_RE = re.compile(r"(?<![\w/.\\-])(?:[A-Za-z_]\w*\.)+(?=[A-Z]\w*(?:Error|Exception|Exhausted)\b)")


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
    return LimitScope.MODEL if _SWITCH_MODEL_HINT_RE.search(judged) else LimitScope.UNNAMED


def limit_scope_in_text(text: str, *, established_only: bool = False) -> LimitScope | None:
    wording = _ESTABLISHED_WORDING if established_only else _ALL_WORDING
    return limit_scope(text or "") if any(pattern.search(text or "") for pattern in wording) else None


def named_limit(text: str, now: datetime) -> LimitVerdict:
    reset = parse_reset_time_detail(text or "", now)
    return LimitVerdict(limit_scope(text), reset.reset_at, reset.unknown_zone)


def _json_error_field(key: str, value: object) -> str:
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        return ""
    stated = str(value).strip()
    if key in ("code", "error_code"):
        return f"code {stated}" if stated else ""
    if key == "status" and stated.isdigit():
        return f"status {stated}"
    unquoted_lines = [line for line in stated.splitlines() if strip_quoted_spans(line).strip()]
    return _opening_statement("\n".join(unquoted_lines)) if isinstance(value, str) else ""


def _json_error_fields(payload: dict[str, object]) -> list[str]:
    fields: list[str] = []
    unread: list[tuple[str, object]] = [("", payload)]
    while unread:
        key, value = unread.pop()
        if isinstance(value, dict):
            unread.extend((inner_key, value.get(inner_key)) for inner_key in reversed(_JSON_ERROR_KEYS))
        else:
            fields.append(_json_error_field(key, value))
    return [stated for stated in fields if stated]


def _decoded(text: str, *, as_json: bool) -> object | None:
    try:
        return json.loads(text) if as_json else ast.literal_eval(text)
    except (SyntaxError, ValueError, TypeError, MemoryError, RecursionError):
        return None


@dataclass(frozen=True)
class _Rest:
    end: int
    colons: int
    separating_commas: int
    open_brackets: int = 0
    has_brackets: bool = False


@dataclass(frozen=True)
class _JudgedGroup:
    end: int
    is_json: bool
    is_python: bool
    bracket_depth: int


def _rest_from(line: str, start: int, token: re.Match[str], rests: dict[int, _Rest | None]) -> _Rest | None:
    mark, own_text = line[token.start()], line[start : token.start()]
    if mark == "\\" or not _TEXT_BETWEEN_PAYLOAD_TOKENS_RE.fullmatch(own_text):
        return None
    colons, commas = own_text.count(":"), own_text.count(",")
    if mark == "}":
        return _Rest(token.end(), colons, commas - own_text.rstrip().endswith(","))
    rest = rests[token.end()]
    rest = rests[rest.end] if rest and mark == "{" else rest
    if rest is None:
        return None
    step = _BRACKET_STEPS.get(mark, 0)
    colons, commas = rest.colons + colons, rest.separating_commas + commas
    return _Rest(rest.end, colons, commas, rest.open_brackets + step, rest.has_brackets or step != 0)


# why: readings that start at different braces meet at the same tokens, so what follows a token is judged once for all.
def _end_of_possible_dict(line: str, brace: int, rests: dict[int, _Rest | None]) -> int | None:
    tokens: list[tuple[int, re.Match[str]]] = []
    position = brace + 1
    while position not in rests:
        rests[position] = None
        if token := _PAYLOAD_TOKEN_RE.search(line, position):
            tokens.append((position, token))
            position = token.end()
    for start, token in reversed(tokens):
        rests[start] = _rest_from(line, start, token, rests)
    rest = rests[brace + 1]
    if rest is None or rest.open_brackets or rest.colons > rest.separating_commas + 1:
        return None
    has_a_colon_in_each_item = rest.colons > (0 if rest.has_brackets else rest.separating_commas)
    return rest.end if has_a_colon_in_each_item or _EMPTY_PAYLOAD_RE.match(line, brace) else None


def _judged_group(line: str, start: int, judged: dict[int, _JudgedGroup]) -> _JudgedGroup:
    own_text: list[str] = []
    read_until, position = start, start + 1
    is_json = is_python = True
    open_brackets = bracket_depth = 1
    while (token := _PAYLOAD_TOKEN_RE.search(line, position)) and line[token.start()] != "}":
        position = token.end()
        inner = judged.get(token.start())
        if inner:
            own_text += (line[read_until : token.start()], "{}")
            read_until = position = inner.end
            is_json, is_python = is_json and inner.is_json, is_python and inner.is_python
        open_brackets += _BRACKET_STEPS.get(line[token.start()], 0)
        bracket_depth = max(bracket_depth, open_brackets + (inner.bracket_depth if inner else 0))
    end = token.end() if token else len(line)
    text = "".join((*own_text, line[read_until:end]))
    is_json = is_json and _decoded(text, as_json=True) is not None
    may_be_python = is_python and bracket_depth <= _PYTHON_BRACKET_LIMIT
    return _JudgedGroup(end, is_json, may_be_python and _decoded(text, as_json=False) is not None, bracket_depth)


# why: each group is judged once by its own text with the groups inside it cut out, so a deep nest is read once.
def _judge_groups(line: str, brace: int, end: int, judged: dict[int, _JudgedGroup]) -> None:
    unjudged = [] if brace in judged else [brace]
    position = brace + 1
    while unjudged and (token := _PAYLOAD_TOKEN_RE.search(line, position, end)):
        position = token.end()
        if token.start() in judged:
            position = judged[token.start()].end
        elif token.group() == "{":
            unjudged.append(token.start())
    for start in reversed(unjudged):
        judged[start] = _judged_group(line, start, judged)


def _unquoted_json_payload(line: str) -> tuple[dict[str, object], int, int] | None:
    rests: dict[int, _Rest | None] = {}
    judged: dict[int, _JudgedGroup] = {}
    searched_until = 0
    unquoted = strip_quoted_spans(line, keep_length=True)[: line.rfind("}") + 1]
    for brace in (match.start() for match in re.finditer(r"\{", unquoted)):
        end = _end_of_possible_dict(line, brace, rests) if brace >= searched_until else None
        if end is None:
            continue
        _judge_groups(line, brace, end, judged)
        if judged[brace].is_json or judged[brace].is_python:
            searched_until = end
            payload = _decoded(line[brace:end], as_json=judged[brace].is_json)
            if isinstance(payload, dict):
                return payload, brace, end
    return None


def _opening_statement(text: str) -> str:
    lines = [line for line in text.splitlines() if line.strip()]
    follows = len(lines) > 1 and _STANDALONE_RESET_LINE_RE.match(lines[1]) and not has_words_of_a_mention(lines[1])
    return "\n".join(lines[: 2 if follows else 1])


def _line_statements(line: str) -> list[str]:
    decoded = _unquoted_json_payload(line)
    if decoded is None:
        return [line]
    payload, payload_start, payload_end = decoded
    label = line[:payload_start]
    fields = [] if introduces_printed_data(strip_quoted_spans(label)) else _json_error_fields(payload)
    return [stated for stated in (label, *fields, line[payload_end:]) if strip_quoted_spans(stated).strip()]


def _first_wording(statement: str, wording: tuple[re.Pattern[str], ...]) -> re.Match[str] | None:
    found = [match for match in (pattern.search(statement) for pattern in wording) if match is not None]
    return min(found, key=lambda match: match.start()) if found else None


def _leads_with_wording(stated: str, wording: tuple[re.Pattern[str], ...]) -> bool:
    statement = _EXCEPTION_MODULE_RE.sub("", stated)
    unquoted = strip_quoted_spans(statement, keep_length=True)
    first = _first_wording(unquoted, wording)
    return first is not None and not is_copied_line(unquoted) and not only_mentions_a_limit(statement, first)


def _stated_limit(text: str, wording: tuple[re.Pattern[str], ...]) -> list[str]:
    stating: list[str] = []
    beside: list[str] = []
    for line in (line for line in (text or "").splitlines() if line.strip()):
        # why: a runner error line whose payload was cut short cannot be decoded, and it is still the runner's own line.
        is_cut = line.lstrip().startswith(_AGY_ERROR_PREFIX) and "{" in line and _unquoted_json_payload(line) is None
        for stated in [line] if is_cut else _line_statements(line):
            statement = stated if is_cut else strip_quoted_spans(stated)
            found = _first_wording(statement, wording)
            if found and (is_cut or _leads_with_wording(stated, wording)):
                stating.append(statement)
            # why: text beside the limit may name its account or its reset, but a mention of another limit may not.
            elif _first_wording(statement, _ALL_WORDING) is None and not has_words_of_a_mention(statement):
                beside.append(statement)
    return [*stating, *beside] if stating else []


def _reply_limit(reply_text: str) -> list[str]:
    line = next((line for line in reversed((reply_text or "").splitlines()) if line.strip()), "")
    label = _EXCEPTION_MODULE_RE.sub("", strip_quoted_spans(line)).split("{")[0]
    first = _first_wording(label, _ESTABLISHED_WORDING)
    lead_in = label[: first.start()] if first else label
    return _stated_limit(line, _ESTABLISHED_WORDING) if opens_like_a_provider_message(lead_in) else []


def limit_stop_of_turn(
    exit_code: int | None, error_text: str, reply_text: str, now: datetime, *, runner_error: str | None = None
) -> LimitVerdict | None:
    if exit_code == 0:
        return None
    if runner_error and runner_error.strip():
        # why: an error field is the runner's whole answer, so no other stream is asked; its opening line must state
        # why: the limit, and a limit sentence on a later line of the field is quoted text.
        stated = _stated_limit(_opening_statement(runner_error), _ALL_WORDING)
    else:
        stated = _stated_limit(_final_error_block(error_text), _ALL_WORDING) or _reply_limit(reply_text)
    # why: a line break keeps the next field of a payload from being read as the zone of the reset before it.
    return named_limit("\n".join(stated), now) if stated else None


def limit_text_of_probe(exit_code: int | None, *streams: str, runner_error: str | None = None) -> str | None:
    if runner_error and runner_error.strip():
        answers = [_stated_limit(_opening_statement(runner_error), _ALL_WORDING)]
    else:
        # why: a probe that exited 0 printed a model reply, so the added wording needs a failed probe.
        wording = _ESTABLISHED_WORDING if exit_code == 0 else _ALL_WORDING
        answers = [_stated_limit(_final_error_block(stream), wording) for stream in streams]
    # why: one line that opens with the limit is judged the same way again when it is read back from a cooldown.
    texts = ["; ".join(" ".join(statement.split()) for statement in answer) for answer in answers if answer]
    named = (text for text in texts if limit_scope(text) is not LimitScope.UNNAMED)
    return next(named, texts[0] if texts else None)


def limit_scope_of_probe(exit_code: int | None, *streams: str, runner_error: str | None = None) -> LimitScope | None:
    limit_text = limit_text_of_probe(exit_code, *streams, runner_error=runner_error)
    return limit_scope(limit_text) if limit_text else None


def last_lines(text: str) -> str:
    tail = (text or "").strip().splitlines()[-JUDGED_TAIL_LINES:]
    return "\n".join(tail)


def _final_error_block(text: str) -> str:
    lines = [line for line in (text or "").splitlines() if line.strip()]
    last = lines[-1] if lines else ""
    if len(lines) >= 2 and _STANDALONE_RESET_LINE_RE.match(last) and lines[-2].lstrip().startswith(_AGY_ERROR_PREFIX):
        if len(lines) >= 3 and lines[-3].lstrip().lower().startswith(_INDIVIDUAL_QUOTA_PREFIX):
            return "\n".join(lines[-3:])
        return "\n".join(lines[-2:])
    return last
