from __future__ import annotations

import ast
import enum
import json
import re
from dataclasses import dataclass
from datetime import datetime

from sandbox_executor.provider_reset_time import ResetTime as ResetTime
from sandbox_executor.provider_reset_time import parse_reset_time as parse_reset_time
from sandbox_executor.provider_reset_time import parse_reset_time_detail as parse_reset_time_detail

CLAUDE_MODEL_FAMILIES = ("fable", "opus", "sonnet", "haiku")
JUDGED_TAIL_LINES = 8

_ESTABLISHED_WORDING = (
    re.compile(
        r"(?i)(?:HTTP|status|code|error)[\s:=]*429\b|\b429\b[^\w#]*(?:too\s+many|quota|rate(?:[\s_-]?limit(?:ed)?)?|resource(?:[\s_-]exhausted)?)|RESOURCE_EXHAUSTED"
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
_JSON_DECODER = json.JSONDecoder()
# why: a runner words its limit messages freely, so its own error text is refused only when the words before the limit
# why: show a mention: a review, a test, a bug in code, a negation or the front of a longer name.
_MENTION_RE = re.compile(
    r"(?i)\b(?:review|(?:py|unit)?tests?(?:\b|_)|testing|tested|assert|mention|treat|ignor|describ|documentation)\w*"
    r"|\b(?:sentence|wording|phrase|string|literal|regex|pattern|quot(?:e[sd]?|ing)|noted|notes|says|said|examples?"
    r"|expect(?:s|ed|ing)?|diff|docs?|docstrings?|comments?|findings?|summary|fixtures?|mock(?:s|ed)?|stubs?|prints?"
    r"|handl(?:es?|ed|ing)|pars(?:es?|ed|er|ing)|covers|adds|added|removes|removed|why|whether|where)\b"
    r"|\s#(?:\s(?!\s*\d)|$)|\btext\b(?!-)|\b(?:a|the|this|that)\s+messages?\b(?!\s*[:=])"
    r"|\b(?:in|inside|within|find|match)\s+(?:(?:an?|the|this|that)\s+)?messages?\b"
    r"|\b(?:assertion|type|value|attribute|name|key|index|import|syntax)(?:error|exception)\b"
    r"|\b(?:(?:no|not|without|never|isnt|wasnt)(?:\s+(?:an?|any|the|your))?\s*|non-?)$"
)
# why: an error label may name the work that failed, such as "Review failed:"; that work is no mention of a limit.
_ERROR_LABEL_RE = re.compile(
    r"(?i)(?:(?<=[:\]])|^)\s*(?:(?:error|failure|failed|unable|cannot|could\s+not)\b[^:\]]*"
    r"|(?:[\w#-]+(?:/\d+)?\s+){1,6}(?<!\ban\s)(?<!\ba\s)(?<!\bthe\s)(?<!\bthis\s)(?:error|failure|failed)"
    r"(?:\s+(?:after|at|during|for|in|on|while|with)\b[^:\]]*)?\s*):"
)
# why: a text that is searched, read or written holds a quote; the words that introduce it decide, not the failed work.
_QUOTED_TEXT_PATTERN = (
    r"(?:(?:comments?|diff|docs?|documentation|findings?|messages?|summary|text)(?:\s+#?\d+)?"
    r"(?=\s*:|\s+(?:about|at|for|of|on|that|which)\b)|reviews?(?=\s*:|\s+(?:about|at|on|that|which)\b))"
)
_QUOTING_LABEL_RE = re.compile(
    r"(?i)\b(?:found|finds|flagged|reported|wrote|writes)\b|\bwith\s+(?:(?:an?|the|this|that)\s+)?text\b"
    r"|^\W*(?:(?:an?|the|code|pr|review(?:er)?)\s+)*(?:comments?|findings?)(?:\s+#?\d+)?\s+(?:error|failure|failed)\b"
    r"|\b(?:in|inside|within|find|match(?:ing)?|reading|pars(?:e|ing)|testing|describing|quoting)\s+"
    rf"(?:(?!(?:\w+ing|for|of|on|to|while)\b)[\w-]+\s+){{0,3}}{_QUOTED_TEXT_PATTERN}"
)
_FAILED_WORK_RE = re.compile(
    r"(?i)\b(?:review\w*|handl(?:e|ing)(?=\s+\w)|pars(?:er|ing)|testing|describing|documentation|docs?|diff|summary"
    r"|comments?|findings?|messages?|text)\b"
)
_ATTACHED_NAME_RE = re.compile(r"[\w-]*[_-]$")
_ATTACHED_WORD_RE = re.compile(
    r"\d+|account|anthropic|api|claude|code|codex|current|daily|day|error|free|gemini|github|global|google|hour|hourly"
    r"|http|input|insufficient|minute|model|monthly|openai|org|organization|output|per|primary|project|provider"
    r"|requests?|resource|response|secondary|status|tier|tokens?|total|user|weekly|workspace|x"
)
_URL_RE = re.compile(r"\b[a-z]+://\S*[^\s:]", re.IGNORECASE)
_CODE_BEFORE_PAYLOAD_RE = re.compile(
    r"(?:\b(?!\w*(?:error|err|exception|response|body|details?|cause)\s*[(=])\w+\s*[(=]|\breturn)\s*$", re.IGNORECASE
)
# why: the reply is written by the model, so a limit on it counts only behind error labels and the opening words of a
# why: limit sentence, never behind ordinary prose.
_REPLY_LEAD_WORD_RE = re.compile(
    rf"\d+[a-z]?\d*|{_FAMILIES_PATTERN}"
    r"|a|an|the|this|that|your|our|you|youve|youre|we|have|has|had|are|is|been|was|will|would|exceed|exceeds"
    r"|exceeded|reached|hit|over|with|at|api|error|errors|err|fatal|remote|graphql|gh|git|http|https|stream|agy"
    r"|request|requests|requested|url|server|response|returned|failed|failure|status|code|last|retry|limit"
    r"|unexpected|exception|unable|access|claude|ai|anthropic|openai|gemini|google|codex|github|antigravity"
    r"|model|account|accounts|org|orgs|organization|organizations|organisation|organisations|workspace|project"
    r"|user|team|plan|monthly|daily|weekly|hourly|current|total|secondary|primary|individual|third|party|quota"
    r"|resource|exhausted|to|from|provider|service|its|it|rejected|disconnected|before|completion|attempt|attempts"
    r"|after|when|talking|insufficient|core|warning|warn|info|currently|temporarily|upstream|client|gaxios"
    r"|resourceexhausted|turn|sorry|selected|specified|pro|max|rpc|desc"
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
    r"(?i)(?:ed|s|ing)?(?:_?(?:error|exceeded|reached|exception))?(?![\w/\\-]|\.\w|[:;,)\]]*\s+#\s(?!\s*\d))"
    r"(?!\s+(?:(?:error|exceeded|reached)\s+)?(?:tests?(?:\b|_)|(?:handling|handler|parser|parsing|checks?|rules?"
    r"|detection|(?:response\s+)?headers?|patterns?|classifier|logic|wording|sentence|text)\b|messages?\b(?!\s*:)"
    r"|wait(?:s|ing)?\b(?!\s+(?:time\b|until\b|for\b|and\b|an?\b|\d))"
    r"|(?:is|are|was|were)\s+(?:not|never|the|an?|what|missing|wrong|(?!exceed|reach|exhaust)[a-z]+ed)\b))"
)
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
    for key in _JSON_ERROR_KEYS:
        value = payload.get(key)
        fields.extend(_json_error_fields(value) if isinstance(value, dict) else [_json_error_field(key, value)])
    return [stated for stated in fields if stated]


def _python_dict_payload(line: str, start: int) -> tuple[dict[str, object], int] | None:
    for match in re.finditer(r"\}", line[start:]):
        try:
            payload = ast.literal_eval(line[start : start + match.end()])
        except (SyntaxError, ValueError):
            continue
        if isinstance(payload, dict):
            return payload, start + match.end()
    return None


def _unquoted_json_payload(line: str) -> tuple[dict[str, object], int, int] | None:
    quoted = [match.span() for match in _QUOTED_SPAN_RE.finditer(line)]
    for brace in (match.start() for match in re.finditer(r"\{", line)):
        if any(start < brace < end for start, end in quoted):
            continue
        try:
            payload, end = _JSON_DECODER.raw_decode(line, brace)
            decoded = (payload, end) if isinstance(payload, dict) else None
        except json.JSONDecodeError:
            decoded = _python_dict_payload(line, brace)
        if decoded is not None:
            return decoded[0], brace, decoded[1]
    return None


def _without_failed_work(label: re.Match[str]) -> str:
    return label.group() if _QUOTING_LABEL_RE.search(label.group()) else _FAILED_WORK_RE.sub("", label.group())


def _is_mention(lead_in: str) -> bool:
    words = re.sub(r"['\u2019]", "", _PARENTHESES_RE.sub(" ", _URL_RE.sub(" url ", lead_in)))
    labels, colon, opening = words.rpartition(":")
    if all(map(_REPLY_LEAD_WORD_RE.fullmatch, re.findall(r"[a-z0-9]+", opening.lower()))):
        words = _ERROR_LABEL_RE.sub(_without_failed_work, labels + colon) + opening
    attached = _ATTACHED_NAME_RE.search(words)
    if attached and not all(map(_ATTACHED_WORD_RE.fullmatch, re.findall(r"[^\W_]+", attached.group().lower()))):
        return True
    return _MENTION_RE.search(words) is not None


def _opening_statement(text: str) -> str:
    lines = [line for line in text.splitlines() if line.strip()]
    follows = len(lines) > 1 and _STANDALONE_RESET_LINE_RE.match(lines[1]) and not _is_mention(lines[1])
    return "\n".join(lines[: 2 if follows else 1])


def _line_statements(line: str) -> list[str]:
    decoded = _unquoted_json_payload(line)
    if decoded is None:
        return [strip_quoted_spans(line)]
    payload, payload_start, payload_end = decoded
    label = strip_quoted_spans(line[:payload_start])
    # why: a payload behind a mention, a diff mark or a piece of code is data that a test or a log line prints.
    is_data = _is_mention(label) or _COPIED_LINE_RE.match(label) or _CODE_BEFORE_PAYLOAD_RE.search(label)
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
    return _NAME_TAIL_RE.match(statement, first.end()) is not None and not _is_mention(lead_in)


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
            elif _first_wording(statement, _ALL_WORDING) is None and not _is_mention(statement):
                beside.append(statement)
    return [*stating, *beside] if stating else []


def _reply_limit(reply_text: str) -> list[str]:
    line = next((line for line in reversed((reply_text or "").splitlines()) if line.strip()), "")
    label = _EXCEPTION_MODULE_RE.sub("", strip_quoted_spans(line)).split("{")[0]
    first = _first_wording(label, _ESTABLISHED_WORDING)
    lead_in = _PARENTHESES_RE.sub(" ", label[: first.start()] if first else label)
    words = re.findall(r"[a-z0-9]+", re.sub(r"['\u2019]", "", lead_in.lower()))
    return _stated_limit(line, _ESTABLISHED_WORDING) if all(map(_REPLY_LEAD_WORD_RE.fullmatch, words)) else []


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
