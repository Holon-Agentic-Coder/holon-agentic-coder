from __future__ import annotations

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
        r"(?i)(?:HTTP|status|code|error)[\s:=]*429\b|\b429\b[^\w#]*(?:too\s+many(?:\s+requests)?|quota"
        r"|rate(?:[\s_-]?limit(?:ed)?)?|resource(?:[\s_-]exhausted)?)|RESOURCE_EXHAUSTED|quota\s+(?:exceeded|exhausted)"
        r"|exceeded\s+(?:your|the)\s+(?:current\s+)?quota"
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
_ALL_WORDING = (*_ESTABLISHED_WORDING, _WINDOW_LIMIT_RE, _MODEL_FAMILY_LIMIT_RE, re.compile(r"(?i)\busage-limit"))
_EXPLICIT_MODEL_LIMIT_RE = re.compile(
    r"(?i)for\s+this\s+model|\bmodel(?:'s)?\s+(?:spend|spending|rate|usage|token)\s+limit|per-model\s+limit"
)
_SWITCH_MODEL_HINT_RE = re.compile(r"switch\s+to\s+(?:another|a\s+different)\s+model", re.IGNORECASE)
_ACCOUNT_WORDING_RE = re.compile(
    r"(?i)(?:\borg\b|organi[sz]ation|\b(?:account|workspace|billing)\b)[^\n]{0,40}?(?:limit|quota|spend|budget)"
    r"|credit\s+balance\s+is\s+too\s+low|individual\s+quota\s+reached|\b(?:session|daily|weekly)[\s-]limit"
)

_STANDALONE_RESET_LINE_RE = re.compile(
    r"(?i)^\s*(?:please\s+|(?:your\s+|the\s+)?(?:limit|quota|usage)\s+(?:will\s+)?)?"
    r"(?:resets?|retry[-_\s]?after|try\s+again|available)\b"
)
_AGY_ERROR_PREFIX = "AGY_ERROR:"
_INDIVIDUAL_QUOTA_PREFIX = "error: individual quota reached"
_JSON_ERROR_KEYS = ("short_error", "error", "message", "status", "detail", "reason", "type", "code", "error_code")
# why: these words before a limit show a mention wherever they stand: a review, a test, a quote or a bug in code.
_MENTION_RE = re.compile(
    r"(?i)\b(?:review|(?:py|unit)?tests?(?:\b|_)|testing|tested|assert|mention|treat|ignor|describ|documentation)\w*"
    r"|\b(?:sentence|wording|phrase|string|literal|regex|pattern|quot(?:e[sd]?|ing)|noted|notes|says|said|examples?"
    r"|expect(?:s|ed|ing)?|diff|docs?|docstrings?|comments?|findings?|summary|fixtures?|mock(?:s|ed)?|stubs?|prints?"
    r"|handl(?:es?|ed|ing)|pars(?:es?|ed|er|ing)|covers|adds|added|removes|removed|why|whether|where)\b"
    r"|\b(?:todo|fixme|nit|bug)\b|\s#(?:\s(?!\s*\d)|$)|\btext\b(?!-)|\b(?:a|the|this|that)\s+messages?\b(?!\s*[:=])"
    r"|\b(?:in|inside|within|find|match)\s+(?:(?:an?|the|this|that)\s+)?messages?\b"
    r"|\b(?:assertion|type|value|attribute|name|key|index|import|syntax)(?:error|exception)\b"
)
# why: an error label may name the work that failed, such as "Review failed:"; that work is no mention of a limit.
_ERROR_LABEL_RE = re.compile(
    r"(?i)(?:(?<=[:\]])|^)\s*(?:(?:error|failure|failed|unable|cannot|could\s+not)\b[^:\]]*"
    r"|(?:[\w#-]+(?:/\d+)?\s+){1,6}(?<!\ban\s)(?<!\ba\s)(?<!\bthe\s)(?<!\bthis\s)(?:error|failure|failed)"
    r"(?:\s+(?:after|at|during|for|in|on|while|with)\b[^:\]]*)?\s*):"
)
# why: these words introduce a text that holds a quote, so the label names no failed work of the runner.
_QUOTING_LABEL_RE = re.compile(
    r"(?i)\b(?:in|inside|within|find|finds|found|flagged|reported|wrote|writes|match(?:ing)?|reading|testing"
    r"|describing|quoting|about|that|which|tests?|handling(?=\s*:)|parsing\s+messages?)\b"
    r"|^\W*(?:(?:an?|the|code|pr|review(?:er)?)\s+)*(?:comments?|findings?)(?:\s+#?\d+)?\s+(?:error|failure|failed)\b"
)
_URL_RE = re.compile(r"\b[a-z]+://\S*[^\s:]", re.IGNORECASE)
_CODE_BEFORE_PAYLOAD_RE = re.compile(
    r"(?:\b(?!\w*(?:error|err|exception|response|body|details?|cause)\s*[(=])\w+\s*[(=]|\breturn)\s*$", re.IGNORECASE
)
# why: these words alone open a limit sentence; another word makes it prose unless a stop verb stands before the limit.
_OPENING_WORD_RE = re.compile(
    rf"\d+[a-z]?\d*|{_FAMILIES_PATTERN}|an?|the|this|that|your|our|you|youve|youre|we|weve|have|has|had|are|is|been|was"
    r"|being|were|will|would|exceed(?:s|ed)?|reached|hit(?:ting)?|over|with|at|api|err|errors|fatal|remote|graphql|gh"
    r"|git|https?|stream|agy|request(?:s|ed)?|url|server|response|returned|responded|received|got|failed|failure|status"
    r"|code|last|retry|retries|max|maximum|limit|unexpected|unable|access|claude|ai|anthropic|openai|chatgpt|gpt|gemini"
    r"|google|codex|github|antigravity|npm|models?|accounts?|orgs?|organi[sz]ations?|workspace|project|user|team|plans?"
    r"|up|monthly|daily|weekly|hourly|current|total|secondary|primary|individual|third|party|quota|resource|exhausted"
    r"|to|from|provider|service|its?|rejected|disconnected|before|completion|attempts?|after|when|talking|insufficient"
    r"|core|warning|warn|info|critical|level|msg|currently|temporarily|upstream|client|resourceexhausted|turn|sorry|pro"
    r"|please|selected|specified|rpc|desc|key|tokens?|input|output|of|per|minute|hour|day|used|free|tier|global|sending"
    r"|run|ran|(?!(?:assertion|type|value|attribute|name|key|index|import|syntax|runtime)e)[a-z]*(?:error|exception)"
)
_STOP_PATTERN = r"hit|reached|exceed(?:s|ed|ing)?|exhausted|over|used(?:\s+up)?|insufficient"
_STOP_RE = re.compile(rf"(?i)\b(?:{_STOP_PATTERN}|at|failed|rejected|stopped|blocked|due\s+to|ing\s+requests)\b")
_STOP_VERB_RE = re.compile(rf"(?i).*\b(?:{_STOP_PATTERN})\b(?:\s+(?:your|its|their|our)(?:\s+[\w-]+){{0,3}}\s*$)?")
_ANSWER_VERB_RE = re.compile(
    rf"(?i).*\b(?:{_STOP_PATTERN}|failed|error|returned|responded|answered|rejected|got|received|status|due\s+to)\b"
)
# why: a sentence with one of these tells what code does about a limit, even when a stop verb stands in it.
_ORDINARY_CLAUSE_RE = re.compile(
    r"(?i)\b(?:not?|never|n?either|nor|cannot|without|(?:do|does|did|is|was|are|were|has|have|had|would|could|should"
    r"|must|ca|wo)nt|when|if|once|unless|until|that|which|because|although|how"
    r"|(?:function|helper|method|caller|module)s?)\b"
)
_NEEDS_STOP_RE = re.compile(r"(?i)\b(?:an?|the|this|that|its?|is|are|was|were|has|have|had|will|would|to)\b")
_CLAUSE_BREAK_RE = re.compile(r"(?<!\be\.g)(?<!\bi\.e)[.;!?]\s+|\s[^\w\s#=<>+*&%]\s")
_BLOCKED_REQUEST_RE = re.compile(
    r"(?i)^\W*(?:(?:your|the|this|api|agent|claude|model|you|we|i|request|run|server|session|task|turn|can(?:not|t)?"
    r"|could(?:nt)?|was(?:nt)?|were|is|has|have|be|been|not|no\s+longer|at\s+this\s+time|right\s+now|continue|proceed"
    r"|sent|complete|(?:complet|process|serv|start|stopp|paus|end|reject|deni|block|fail|refus)ed)\s+)+"
    r"(?:because(?:\s+of)?|due\s+to|as|since)\b"
)
_LOG_SOURCE_RE = re.compile(r"\b(?:ERROR|WARN(?:ING)?|FATAL|CRITICAL|INFO)\s+[\w-]+(?:[._][\w-]+)+(?=\s)")
_CODE_LINE_RE = re.compile(r"(?i)==|[!<>]=|(?:^\s*|[._])\w+\s+=\s|\w(?<!error)(?<!exception)\([^()]*$")
_EXCEPTION_MODULE_RE = re.compile(r"(?<![\w/.\\-])(?:[A-Za-z_]\w*\.)+(?=[A-Z]\w*(?:Error|Exception|Exhausted)\b)")
_BRACKETS_RE = re.compile(r"\([^()]*\)|\[[^][]*\]")
# why: a diff, a quoted reply and a table print text that somebody else wrote.
_COPIED_LINE_RE = re.compile(r"\s*(?:[-+>|]|E\s{2,})")
# why: only the end of the statement, punctuation or the words of a stop and its reset may follow a limit; anything else
# why: runs on into a longer name, such as rate_limit_wait.py, or into what code does with the limit.
_LIMIT_TAIL_RE = re.compile(
    r"(?i)(?:ed|s|ing(?:\s+requests)?)?(?:[\s_-]*(?:(?:was|is|are|were|has|have|been|being|already|now|currently)\s+)*"
    r"(?:hit|reached|exceeded|exhausted|errors?|exception|responses?|returned|received|message(?=\s*:)"
    r"|too\s+many\s+requests|quota|(?:rate|usage)[\s_-]?limit(?:ed)?)(?![a-z]))*"
    r"(?![\w/\\([-]|\.\w|[:;,)\]]*\s+#\s(?!\s*\d)|\s*(?:[=+*<>\\&%@~^]|!=)"
    r"|(?<=429),\s*$|(?<=limit|mited):\s*(?:\d+|true|false|none|null|(?:int|float|str|bool)\b.*)\s*,?$)"
    r"(?=(?<=429)\s+(?-i:[A-Z])|\s*(?:$|[^\w\s]|\d|(?P<joined>for|of|on|per|at|by|from|with|while|when|during|as|and|to"
    r"|in|after|before|because|due|since)\b|(?:until|today|now|again|please|upgrade|contact|giving\s+up|slow\s+down"
    r"|this\s+\w+|switch\s+to|(?:(?:will\s+(?:be\s+)?)?resets?|(?:try|retry|wait)(?:ing)?)(?=\s*(?:$|[^\w\s]|\d"
    r"|(?:again|after|and|an?|at|by|for|in|later|on|soon|time|today|tomorrow|until|\w+day|\w+\s+\d+)\b)))\b))"
)
_TAIL_CLAUSE_BREAK_RE = re.compile(r"(?i)[.;:,!?()|]|\s[^\w\s]\s|\b(?:and|as|because|before|since|until|when|while)\b")
_TAIL_PREDICATE_RE = re.compile(
    r"(?i)\b(?:is|are|was|were|should|must|does|needs?)\b(?!\s+(?:(?:been|already|now|currently)\s+)*"
    r"(?:hit|reached|exceeded|exhausted)\b)|\b(?:not|never|missing)\b"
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
    if _ACCOUNT_WORDING_RE.search(judged):
        return LimitScope.ACCOUNT
    if _SWITCH_MODEL_HINT_RE.search(judged):
        return LimitScope.MODEL
    return LimitScope.UNNAMED


def limit_scope_in_text(text: str, *, established_only: bool = False) -> LimitScope | None:
    wording = _ESTABLISHED_WORDING if established_only else _ALL_WORDING
    return limit_scope(text) if _first_wording(text or "", wording) else None


def named_limit(text: str, now: datetime) -> LimitVerdict:
    reset = parse_reset_time_detail(text or "", now)
    return LimitVerdict(limit_scope(text), reset.reset_at, reset.unknown_zone)


def strip_quoted_spans(text: str, *, keep_length: bool = False) -> str:
    if not text:
        return ""
    return _QUOTED_SPAN_RE.sub(lambda span: " " * len(span.group()) if keep_length else "", text)


def _json_error_fields(payload: dict[str, object]) -> list[str]:
    fields: list[str] = []
    for key in _JSON_ERROR_KEYS:
        value = payload.get(key)
        stated = str(value).strip() if isinstance(value, (int, str)) and not isinstance(value, bool) else ""
        if isinstance(value, dict):
            fields.extend(_json_error_fields(value))
        elif stated and (key in ("code", "error_code") or (key == "status" and stated.isdigit())):
            fields.append(f"{key.removeprefix('error_')} {stated}")
        elif isinstance(value, str):
            fields.append(_opening_statement(strip_quoted_spans(stated)))
    return [stated for stated in fields if stated]


def _unquoted_json_payload(line: str) -> tuple[dict[str, object], int, int] | None:
    for brace in re.finditer(r"\{", strip_quoted_spans(line, keep_length=True)):
        try:
            payload, payload_end = json.JSONDecoder().raw_decode(line, brace.start())
        except json.JSONDecodeError:
            continue
        return payload, brace.start(), payload_end
    return None


def _plain_words(lead_in: str) -> str:
    without_addresses = _URL_RE.sub(" url ", lead_in)
    return re.sub(r"['\u2019]", "", _BRACKETS_RE.sub(" ", without_addresses))


def _are_opening_words(text: str) -> bool:
    words = re.findall(r"[a-z0-9]+", text.lower())
    return all(_OPENING_WORD_RE.fullmatch(word) for word in words)


def _is_mention(lead_in: str) -> bool:
    words = _plain_words(lead_in)
    labels, colon, opening = words.rpartition(":")
    if _are_opening_words(opening):
        quotes = _QUOTING_LABEL_RE.search
        words = _ERROR_LABEL_RE.sub(lambda label: label[0] if quotes(label[0]) else " ", labels + colon) + opening
    return _MENTION_RE.search(words) is not None


def _opens_limit_sentence(lead_in: str, tail: str, *, names_a_stop: bool, is_joined: bool) -> bool:
    opening = _LOG_SOURCE_RE.sub(" ", _plain_words(lead_in)).rpartition(":")[2]
    clause = _BLOCKED_REQUEST_RE.sub(" hit ", _CLAUSE_BREAK_RE.split(opening)[-1])
    own_clause = clause.rpartition(",")[2]
    if names_a_stop or _STOP_RE.search(own_clause + tail):
        clause = own_clause
    elif is_joined or _NEEDS_STOP_RE.search(clause):
        return False
    if _are_opening_words(clause):
        return clause.split()[:1] != ["when"]
    verb = (_ANSWER_VERB_RE if names_a_stop else _STOP_VERB_RE).match(clause)
    return verb is not None and _are_opening_words(clause[verb.end() :]) and not _ORDINARY_CLAUSE_RE.search(clause)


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
    statement = _EXCEPTION_MODULE_RE.sub("", stated).partition("\n")[0]
    first = _first_wording(statement, wording)
    if first is None:
        return False
    lead_in = statement[: first.start()]
    # why: "separate limit" and "corporate limit" hold the letters of a rate limit without naming one.
    if lead_in.endswith(("/", "\\", ".")) or (first.group().startswith("rate") and re.search(r"[a-z]$", lead_in)):
        return False
    limit_tail = _LIMIT_TAIL_RE.match(statement, first.end())
    if limit_tail is None or _CODE_LINE_RE.search(statement[: first.end()]) or _is_mention(lead_in):
        return False
    tail_clause = _TAIL_CLAUSE_BREAK_RE.split(statement[limit_tail.end() :])[0]
    if _TAIL_PREDICATE_RE.search(tail_clause):
        return False
    names_a_stop = re.search(r"(?i)429|(?<!limit)$|(?:hit|reached)\s", first.group()) is not None
    tail = limit_tail.group() + tail_clause
    return _opens_limit_sentence(lead_in, tail, names_a_stop=names_a_stop, is_joined=limit_tail["joined"] is not None)


def _stated_limit(text: str, wording: tuple[re.Pattern[str], ...]) -> list[str]:
    stating: list[str] = []
    beside: list[str] = []
    for line in (line for line in (text or "").splitlines() if line.strip()):
        # why: a runner error line whose payload was cut short cannot be decoded, and it is still the runner's own line.
        is_cut = line.lstrip().startswith(_AGY_ERROR_PREFIX) and "{" in line and _unquoted_json_payload(line) is None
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
    is_opening = _are_opening_words(_plain_words(label[: first.start()] if first else label))
    return _stated_limit(line, _ESTABLISHED_WORDING) if is_opening else []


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


def _final_error_block(text: str) -> str:
    lines = [line for line in (text or "").splitlines() if line.strip()]
    kept = 1
    is_runner_line = len(lines) >= 2 and lines[-2].lstrip().startswith(_AGY_ERROR_PREFIX)
    if is_runner_line and _STANDALONE_RESET_LINE_RE.match(lines[-1]):
        kept = 3 if len(lines) >= 3 and lines[-3].lstrip().lower().startswith(_INDIVIDUAL_QUOTA_PREFIX) else 2
    return "\n".join(lines[-kept:])
