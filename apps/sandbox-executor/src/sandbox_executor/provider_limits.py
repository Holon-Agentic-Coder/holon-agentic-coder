from __future__ import annotations

import ast
import enum
import json
import re
from dataclasses import dataclass, field
from datetime import datetime

from sandbox_executor.provider_limit_mentions import CLAUDE_MODEL_FAMILIES as CLAUDE_MODEL_FAMILIES
from sandbox_executor.provider_limit_mentions import (
    has_words_of_a_mention,
    opens_like_a_provider_message,
    runs_on_as_a_mention,
)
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
_BARE_NAME_START_RE = re.compile(r"\{\s*(?!(?:True|False|None|set)\b)[A-Za-z_]\w*+(?![\"'])")
_BRACKET_STEPS = {"[": 1, "(": 1, "]": -1, ")": -1}
# why: Python reads no literal with more open brackets than this, so only its less deep part can be a payload.
_PYTHON_BRACKET_LIMIT = 200
# why: each brace hidden in a triple-quoted string can start a reading that runs to the end of the line.
_REREAD_LINE_LENGTHS = 20
_CODE_BEFORE_PAYLOAD_RE = re.compile(
    r"(?:\b(?!\w*(?:error|err|exception|response|body|details?|cause)\s*[(=])\w+\s*[(=]|\breturn)\s*$", re.IGNORECASE
)
_EXCEPTION_MODULE_RE = re.compile(r"(?<![\w/.\\-])(?:[A-Za-z_]\w*\.)+(?=[A-Z]\w*(?:Error|Exception|Exhausted)\b)")
# why: a diff, a quoted reply and a table print text that somebody else wrote.
_COPIED_LINE_RE = re.compile(r"\s*(?:[-+>|]|E\s{2,})")
_PATH_SEPARATORS = ("/", "\\", ".")
# why: single-quote delimiters exclude apostrophes between word chars so contractions like You've or org's stay intact.
_QUOTED_SPAN_RE = re.compile(
    r'"[^"\n]*"|`[^`\n]*`'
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
    return LimitScope.MODEL if _SWITCH_MODEL_HINT_RE.search(judged) else LimitScope.UNNAMED


def limit_scope_in_text(text: str, *, established_only: bool = False) -> LimitScope | None:
    wording = _ESTABLISHED_WORDING if established_only else _ALL_WORDING
    return limit_scope(text or "") if any(pattern.search(text or "") for pattern in wording) else None


def named_limit(text: str, now: datetime) -> LimitVerdict:
    reset = parse_reset_time_detail(text or "", now)
    return LimitVerdict(limit_scope(text), reset.reset_at, reset.unknown_zone)


def strip_quoted_spans(text: str, *, keep_length: bool = False) -> str:
    return _QUOTED_SPAN_RE.sub(lambda span: " " * len(span.group()) if keep_length else "", text) if text else ""


def _json_error_field(key: str, value: object) -> str:
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        return ""
    stated = str(value).strip()
    if key in ("code", "error_code"):
        return f"code {stated}" if stated else ""
    if key == "status" and stated.isdigit():
        return f"status {stated}"
    return _opening_statement(strip_quoted_spans(stated)) if isinstance(value, str) else ""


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


@dataclass
class _BraceGroup:
    start: int
    read_until: int
    own_text: list[str] = field(default_factory=list)
    is_closed: bool = False
    is_json: bool = True
    is_python: bool = True
    is_dict: bool = False
    open_brackets: int = 1
    bracket_depth: int = 1

    def step_bracket(self, step: int) -> None:
        self.open_brackets += step
        self.bracket_depth = max(self.bracket_depth, self.open_brackets)

    def take_in(self, line: str, inner: _BraceGroup) -> None:
        self.own_text += (line[self.read_until : inner.start], "{}")
        self.read_until = inner.read_until
        self.is_json &= inner.is_json
        self.is_python &= inner.is_python
        self.bracket_depth = max(self.bracket_depth, self.open_brackets + inner.bracket_depth)

    def close(self, line: str, end: int) -> None:
        text = "".join((*self.own_text, line[self.read_until : end]))
        may_be_python = self.bracket_depth <= _PYTHON_BRACKET_LIMIT and not _BARE_NAME_START_RE.match(text)
        literal = _decoded(text, as_json=False) if self.is_python and may_be_python else None
        self.is_json = self.is_json and _decoded(text, as_json=True) is not None
        self.is_python = literal is not None
        self.is_dict = self.is_json or isinstance(literal, dict)
        self.read_until, self.is_closed = end, True


def _decoded(text: str, *, as_json: bool) -> object | None:
    try:
        return json.loads(text) if as_json else ast.literal_eval(text)
    except (SyntaxError, ValueError, TypeError, MemoryError, RecursionError):
        return None


# why: each group is judged once by its own text with the groups inside it cut out, so a deep nest is not read again
# why: for each of its braces; a group that is never closed leaves each group around it open too.
def _read_brace_groups(line: str, start: int, groups: dict[int, _BraceGroup]) -> int:
    opened = [groups.setdefault(start, _BraceGroup(start, start))]
    position = start + 1
    while opened and (token := _PAYLOAD_TOKEN_RE.search(line, position)):
        position, mark = token.end(), line[token.start()]
        if mark == "{" and token.start() not in groups:
            opened.append(groups.setdefault(token.start(), _BraceGroup(token.start(), token.start())))
        elif mark in "{}":
            inner = groups[token.start()] if mark == "{" else opened.pop()
            if mark == "}":
                inner.close(line, position)
            if not inner.is_closed:
                return position
            if opened:
                opened[-1].take_in(line, inner)
            position = inner.read_until
        elif mark == "\\":
            return position
        else:
            opened[-1].step_bracket(_BRACKET_STEPS.get(mark, 0))
    return len(line) if opened else position


def _unquoted_json_payload(line: str) -> tuple[dict[str, object], int, int] | None:
    groups: dict[int, _BraceGroup] = {}
    searched_until = read_until = 0
    rereads_left = _REREAD_LINE_LENGTHS * len(line)
    unquoted = strip_quoted_spans(line, keep_length=True)[: line.rfind("}") + 1]
    for brace in (match.start() for match in re.finditer(r"\{", unquoted)):
        if brace not in groups:
            if brace < read_until and rereads_left <= 0:
                continue
            stopped_at = _read_brace_groups(line, brace, groups)
            rereads_left -= max(0, min(stopped_at, read_until) - brace)
            read_until = max(read_until, stopped_at)
        group = groups[brace]
        if not group.is_dict or brace < searched_until:
            continue
        searched_until = group.read_until
        text = line[brace:searched_until]
        payload = _decoded(text, as_json=group.is_json)
        if isinstance(payload, dict):
            return payload, brace, searched_until
    return None


def _opening_statement(text: str) -> str:
    lines = [line for line in text.splitlines() if line.strip()]
    follows = len(lines) > 1 and _STANDALONE_RESET_LINE_RE.match(lines[1]) and not has_words_of_a_mention(lines[1])
    return "\n".join(lines[: 2 if follows else 1])


def _line_statements(line: str) -> list[str]:
    decoded = _unquoted_json_payload(line)
    if decoded is None:
        return [strip_quoted_spans(line)]
    payload, payload_start, payload_end = decoded
    label = strip_quoted_spans(line[:payload_start])
    # why: a payload behind a mention, a diff mark or a piece of code is data that a test or a log line prints.
    is_data = has_words_of_a_mention(label) or _COPIED_LINE_RE.match(label) or _CODE_BEFORE_PAYLOAD_RE.search(label)
    fields = [] if is_data else _json_error_fields(payload)
    return [stated for stated in (label, *fields, strip_quoted_spans(line[payload_end:])) if stated.strip()]


def _first_wording(statement: str, wording: tuple[re.Pattern[str], ...]) -> re.Match[str] | None:
    found = [match for match in (pattern.search(statement) for pattern in wording) if match is not None]
    return min(found, key=lambda match: match.start()) if found else None


def _leads_with_wording(stated: str, wording: tuple[re.Pattern[str], ...]) -> bool:
    if _COPIED_LINE_RE.match(stated):
        return False
    statement = _EXCEPTION_MODULE_RE.sub("", stated)
    first = _first_wording(statement, wording)
    if first is None:
        return False
    lead_in = statement[: first.start()]
    # why: "separate limit" and "corporate limit" hold the letters of a rate limit without naming one.
    if lead_in.endswith(_PATH_SEPARATORS) or (first.group().startswith("rate") and re.search(r"[a-z]$", lead_in)):
        return False
    return not runs_on_as_a_mention(statement, first.end()) and not has_words_of_a_mention(lead_in)


# why: a runner error line whose payload was cut short cannot be decoded, and it is still the runner's own line.
def _is_cut_runner_payload(line: str) -> bool:
    is_runner_line = line.lstrip().startswith(_AGY_ERROR_PREFIX)
    return is_runner_line and "{" in line and _unquoted_json_payload(line) is None


def _stated_limit(text: str, wording: tuple[re.Pattern[str], ...]) -> list[str]:
    stating: list[str] = []
    beside: list[str] = []
    for line in (line for line in (text or "").splitlines() if line.strip()):
        is_cut = _is_cut_runner_payload(line)
        for statement in [line] if is_cut else _line_statements(line):
            found = _first_wording(statement, wording)
            if found and (is_cut or _leads_with_wording(statement, wording)):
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
