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

_ESTABLISHED_WORDING_RE = re.compile(
    r"(?i)(?:HTTP|status|code|error)[\s:=]*429\b|\b429\b[^\w#]*(?:too\s+many(?:\s+requests)?|quota"
    r"|rate(?:[\s_-]?limit(?:ed)?)?|resource(?:[\s_-]exhausted)?)|RESOURCE_EXHAUSTED|quota\s+(?:exceeded|exhausted)"
    r"|exceeded\s+(?:your|the)\s+(?:current\s+)?quota|rate[\s_-]?limit(?:ed)?|too\s+many\s+requests|usage\s+limit"
    r"|temporarily\s+limiting\s+requests|spend(?:ing)?\s+limit|billing\s+(?:hard\s+)?limit"
    r"|credit\s+balance\s+is\s+too\s+low|out\s+of\s+credits"
)
_FAMILIES_PATTERN = "|".join(CLAUDE_MODEL_FAMILIES)
_VERSION_PATTERN = r"\d+(?:\.\d+)*"
_MODEL_FAMILY_LIMIT_RE = re.compile(
    rf"(?i:\b(?:(?:hit|reached)\s+your\s+(?:{_FAMILIES_PATTERN})(?:\s+{_VERSION_PATTERN})?"
    rf"|(?:{_FAMILIES_PATTERN})\s+{_VERSION_PATTERN})\s+limit\b)"
)
_ALL_WORDING_RE = re.compile(
    rf"{_ESTABLISHED_WORDING_RE.pattern}|{_MODEL_FAMILY_LIMIT_RE.pattern}|\b(?:session|daily|weekly|usage)[\s-]limit"
)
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
_MODEL_NAME_RE = re.compile(
    rf"(?<![\w.-])(?i:{_FAMILIES_PATTERN}|claude|gemini|gemma|gpt|llama|qwen|deepseek|mistral|grok|kimi|glm)"
    r"(?:(?=[\w.-]*\d)[\w.]*(?:-[\w.]+)+|\s+\d[\w.]*\s+[A-Z][a-z]+\b)"
)
# why: these words alone open a limit sentence; another word makes it prose unless a stop verb stands before the limit.
_OPENING_WORD_RE = re.compile(
    rf"\d+[a-z]?\d*|{_FAMILIES_PATTERN}|an?|the|this|that|your|our|you|youve|youre|we|weve|have|has|had|are|is|been|was"
    r"|being|were|will|would|exceed(?:s|ed)?|reached|hit(?:ting)?|over|with|at|api|err|errors|fatal|remote|graphql|gh"
    r"|git|https?|stream|agy|request(?:s|ed)?|url|server|response|returned|responded|received|got|failed|failure|status"
    r"|code|last|retry|retries|max|maximum|limit|unexpected|unable|access|claude|ai|anthropic|openai|chatgpt|gpt|gemini"
    r"|google|codex|github|antigravity|npm|models?|accounts?|orgs?|organi[sz]ations?|workspace|project|user|team|plans?"
    r"|monthly|daily|weekly|hourly|current(?:ly)?|total|secondary|primary|individual|third|party|quota|resource"
    r"|to|from|provider|service|its?|rejected|disconnected|before|completion|attempts?|after|when|talking|insufficient"
    r"|core|warning|warn|info|critical|level|msg|up|all|x|temporarily|upstream|client|turn|pro|sending|[a-z]*exhausted"
    r"|sorry|please|selected|specified|rpc|desc|key|tokens?|input|output|of|per|minute|hour|day|used|free|tier|global"
    r"|r[au]n|aws|amazon|bedrock|azure|vertex|groq|xai|mistral|deepseek|openrouter|subscriptions?|prepaid|concurren(?:t|cy)"
    r"|(?!(?:assertion|type|value|attribute|name|key|index|import|syntax|runtime)e)[a-z]*(?:error|exception)"
)
_STOP_PATTERN = r"hit|reached|exceed\w*|exhausted|over|used(?:\s+up)?|consumed|depleted|burned\s+through|insufficient"
# why: these words before an attached limit, such as max_rate_limit, name a setting or a function in code.
_IDENTIFIER_WORD_RE = re.compile(r"(?i)(?:^|[_-])(?:is|are|has|had|was|max|maximum|last|retry|to|with|at)[_-]")
# why: a label such as "missing setting:" introduces the name of the thing in code, here one spelled like a limit.
_IDENTIFIER_LABEL_RE = re.compile(
    r"(?i)\b(?:setting|function|option|variable|argument|parameter|attribute)s?[\s:=-]+[a-z]+[_-]limit(?:ed)?$"
)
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
_LOG_SOURCE_RE = re.compile(r"\b(?:ERROR|WARN(?:ING)?|FATAL|CRITICAL|INFO)\s+(?=\S+[._]\S)[\w-]+(?:\.[\w-]+)*(?=\s)")
_CODE_LINE_RE = re.compile(
    r"(?i)==|[!<>]=|(?:^\s*|(?<!\w)(?=\w*_\w)|(?<=\.))\w++\s+=\s|\w(?<!error)(?<!exception)\([^()]*$"
)
_EXCEPTION_MODULE_RE = re.compile(r"(?<![\w/.\\-])(?:[A-Za-z_]\w*\.)+(?=[A-Z]\w*(?:Error|Exception|Exhausted)\b)")
_BRACKETS_RE = re.compile(r"\([^()]*\)|\[[^][]*\]")
# why: a diff, a quoted reply and a table print text that somebody else wrote.
_COPIED_LINE_RE = re.compile(r"\s*(?:[-+>|]|E\s{2,})")
# why: any text but a stop, a reset or punctuation behind a limit runs on into a longer name or into what code does.
_LIMIT_TAIL_RE = re.compile(
    r"(?i)(?:ed|s|ing(?:\s+requests)?)?(?:[\s_-]*(?:(?:was|is|are|were|has|have|been|being|already|now|currently)\s+)*"
    r"(?:hit|reached|exceeded|exhausted|errors?|exception|responses?|returned|received|message(?=\s*:)"
    r"|too\s+many\s+requests|quota|(?:rate|usage)[\s_-]?limit(?:ed)?)(?![a-z]))*"
    r"(?![\w/\\([-]|\.\w|[:;,)\]]*\s+#\s(?!\s*\d)|\s*(?:[=+*<>\\&%@~^]|!=)"
    r"|(?<=429),\s*$|(?<=limit|mited):\s*(?:\d+|true|false|none|null|(?:int|float|str|bool)\b.*)\s*,?$)"
    r"(?=(?<=429)\s+(?-i:[A-Z])|\s*(?:$|[^\w\s]|\d|(?P<joined>for|of|on|per|at|by|from|with|while|when|during|as|and|to"
    r"|in|after|before|because|due|since)\b|(?:until|today|now|again|please|upgrade|contact|giving\s+up|slow\s+down"
    r"|this\s+\w+|switch\s+to|(?:(?:will\s+(?:be\s+)?)?resets?|(?:try|retry|wait)(?:ing)?)(?=\s*(?:$|[^\w\s]|\d"
    r"|(?:again|after|and|an?|at|by|for|in|later|on|soon|time|today|tomorrow|until|\w+day|\w+\s+\d+)\b)))\b)"
    r"|(?<=429)\s+(?:curl\s+\d|(?:status\s+code|client\s+error|overloaded|(?:insufficient|overloaded|billing|resource"
    r"|usage|credits?|engine|server)_(?:[a-z]+_)*(?:error|quota|credits|exceeded|exhausted|reached|overloaded))"
    r"\s*(?:$|[\]).:;]|\(no\s+body\))))"
)
_TAIL_CLAUSE_BREAK_RE = re.compile(r"(?i)[.;:,!?()|]|\s[^\w\s]\s|\b(?:and|as|because|before|since|until|when|while)\b")
_TAIL_PREDICATE_RE = re.compile(
    r"(?i)\b(?:is|are|was|were|should|must|does|needs?)\b(?!\s+(?:(?:been|already|now|currently)\s+)*"
    r"(?:hit|reached|exceeded|exhausted)\b)|\b(?:not|never|missing)\b"
)
# why: single-quote delimiters exclude apostrophes between word chars so contractions like You've or org's stay intact.
_QUOTED_SPAN_RE = re.compile(
    r""""[^"\n]*"|`[^`\n]*`|(?<![A-Za-z0-9_])'(?:[^'\n]|(?<=[A-Za-z0-9_])'(?=[A-Za-z0-9_]))*'(?![A-Za-z0-9_])"""
)
# why: httpx quotes the status in its own error line, so only a quote around the whole error shows a copy.
_HTTPX_STATUS_RE = re.compile(
    rf"(?m)^((?:[^\"`'\n]|(?<=\w)'|(?>{_QUOTED_SPAN_RE.pattern}))*?)\bClient error '(429[\w ]*)'(?= for url\b)"
)
_HTTPX_HINT = "For more information check: http"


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
    return LimitScope.MODEL if _SWITCH_MODEL_HINT_RE.search(judged) else LimitScope.UNNAMED


def limit_scope_in_text(text: str, *, established_only: bool = False) -> LimitScope | None:
    wording = _ESTABLISHED_WORDING_RE if established_only else _ALL_WORDING_RE
    return limit_scope(text) if wording.search(text or "") else None


def named_limit(text: str, now: datetime) -> LimitVerdict:
    reset = parse_reset_time_detail(text or "", now)
    return LimitVerdict(limit_scope(text), reset.reset_at, reset.unknown_zone)


def strip_quoted_spans(text: str, *, keep_length: bool = False) -> str:
    stated = _HTTPX_STATUS_RE.sub(rf"\1{'HTTP':<14}\2 ", text or "")
    return _QUOTED_SPAN_RE.sub(lambda span: " " * len(span.group()) if keep_length else "", stated)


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
    words = re.findall(r"[a-z0-9]+", _MODEL_NAME_RE.sub(" model ", text).lower())
    return all(_OPENING_WORD_RE.fullmatch(word) for word in words)


def _is_mention(lead_in: str) -> bool:
    words = _plain_words(lead_in)
    labels, colon, opening = words.rpartition(":")
    if _are_opening_words(opening):
        quotes = _QUOTING_LABEL_RE.search
        words = _ERROR_LABEL_RE.sub(lambda label: label[0] if quotes(label[0]) else " ", labels + colon) + opening
    return _MENTION_RE.search(words) is not None


def _opens_limit_sentence(lead_in: str, limit: str, limit_tail: re.Match[str], tail_clause: str) -> bool:
    opening = _LOG_SOURCE_RE.sub(" ", _plain_words(lead_in)).rpartition(":")[2]
    clause = _BLOCKED_REQUEST_RE.sub(" hit ", _CLAUSE_BREAK_RE.split(opening)[-1])
    own_clause = clause.rpartition(",")[2]
    names_a_stop = re.search(r"(?i)429|(?<!limit)$|(?:hit|reached)\s", limit)
    if names_a_stop or _STOP_RE.search(own_clause + limit_tail.group() + tail_clause):
        clause = own_clause
    elif limit_tail["joined"] or _NEEDS_STOP_RE.search(clause):
        return False
    if _are_opening_words(clause):
        return clause.lower().split()[:1] != ["when"]
    verb = (_ANSWER_VERB_RE if names_a_stop else _STOP_VERB_RE).match(clause)
    return verb is not None and _are_opening_words(clause[verb.end() :]) and not _ORDINARY_CLAUSE_RE.search(clause)


def _opening_statement(text: str) -> str:
    lines = [line for line in text.splitlines() if line.strip()]
    follows = len(lines) > 1 and _STANDALONE_RESET_LINE_RE.match(lines[1]) and not _is_mention(lines[1])
    return "\n".join(lines[: 2 if follows else 1])


def _line_statements(line: str) -> list[str]:
    if (decoded := _unquoted_json_payload(line)) is None:
        return [strip_quoted_spans(line)]
    payload, payload_start, payload_end = decoded
    label = strip_quoted_spans(line[:payload_start])
    # why: a payload behind a mention, a diff mark or a piece of code is data that a test or a log line prints.
    is_data = _is_mention(label) or _COPIED_LINE_RE.match(label) or _CODE_BEFORE_PAYLOAD_RE.search(label)
    fields = [] if is_data else _json_error_fields(payload)
    return [stated for stated in (label, *fields, strip_quoted_spans(line[payload_end:])) if stated.strip()]


def _leads_with_wording(stated: str, wording: re.Pattern[str]) -> bool:
    statement = _EXCEPTION_MODULE_RE.sub("", stated).partition("\n")[0]
    first = wording.search(statement)
    if first is None or _COPIED_LINE_RE.match(stated):
        return False
    lead_in = statement[: first.start()]
    # why: matched on the reversed text, because a search for the end of a long unbroken word takes quadratic time.
    name = re.sub(r"\A[^\W_]*([\w-]*).*", r"\1", lead_in[::-1])[::-1]
    is_code_name = _IDENTIFIER_WORD_RE.search(name) or _IDENTIFIER_LABEL_RE.search(statement[: first.end()])
    # why: "separate limit" and "corporate limit" hold the letters of a rate limit without naming one.
    is_inside_a_word = first.group().startswith("rate") and re.search(r"[a-z]$", lead_in)
    if is_code_name or not _are_opening_words(name) or is_inside_a_word or lead_in.endswith(("/", "\\", ".")):
        return False
    limit_tail = _LIMIT_TAIL_RE.match(statement, first.end())
    if limit_tail is None or _CODE_LINE_RE.search(statement[: first.end()]) or _is_mention(lead_in):
        return False
    clause = _TAIL_CLAUSE_BREAK_RE.split(statement[limit_tail.end() :])[0]
    return not _TAIL_PREDICATE_RE.search(clause) and _opens_limit_sentence(lead_in, first.group(), limit_tail, clause)


def _stated_limit(text: str, wording: re.Pattern[str]) -> list[str]:
    stating, beside = [], []
    for line in (line for line in (text or "").splitlines() if line.strip()):
        # why: a runner error line whose payload was cut short cannot be decoded, and it is still the runner's own line.
        is_cut = line.lstrip().startswith(_AGY_ERROR_PREFIX) and "{" in line and _unquoted_json_payload(line) is None
        for statement in [line] if is_cut else _line_statements(line):
            if wording.search(statement) and (is_cut or _leads_with_wording(statement, wording)):
                stating.append(statement)
            # why: text beside the limit may name its account or its reset, but a mention of another limit may not.
            elif _ALL_WORDING_RE.search(statement) is None and not _is_mention(statement):
                beside.append(statement)
    return [*stating, *beside] if stating else []


def _reply_limit(reply_text: str) -> list[str]:
    line = _final_error_block(reply_text).rpartition("\n")[2]
    label = _EXCEPTION_MODULE_RE.sub("", strip_quoted_spans(line)).split("{")[0]
    is_opening = _are_opening_words(_plain_words(_ESTABLISHED_WORDING_RE.split(label)[0]))
    return _stated_limit(line, _ESTABLISHED_WORDING_RE) if is_opening else []


def limit_stop_of_turn(
    exit_code: int | None, error_text: str, reply_text: str, now: datetime, *, runner_error: str | None = None
) -> LimitVerdict | None:
    if exit_code == 0:
        return None
    if runner_error and runner_error.strip():
        # why: an error field is the runner's whole answer, and a limit sentence on a later line of it is quoted text.
        stated = _stated_limit(_opening_statement(runner_error), _ALL_WORDING_RE)
    else:
        stated = _stated_limit(_final_error_block(error_text), _ALL_WORDING_RE) or _reply_limit(reply_text)
    # why: a line break keeps the next field of a payload from being read as the zone of the reset before it.
    return named_limit("\n".join(stated), now) if stated else None


def limit_text_of_probe(exit_code: int | None, *streams: str, runner_error: str | None = None) -> str | None:
    if runner_error and runner_error.strip():
        answers = [_stated_limit(_opening_statement(runner_error), _ALL_WORDING_RE)]
    else:
        # why: a probe that exited 0 printed a model reply, so the added wording needs a failed probe.
        wording = _ESTABLISHED_WORDING_RE if exit_code == 0 else _ALL_WORDING_RE
        answers = [_stated_limit(_final_error_block(stream), wording) for stream in streams]
    # why: one line that opens with the limit is judged the same way again when it is read back from a cooldown.
    texts = ["; ".join(" ".join(statement.split()) for statement in answer) for answer in answers if answer]
    return next((text for text in texts if limit_scope(text) is not LimitScope.UNNAMED), texts[0] if texts else None)


def limit_scope_of_probe(exit_code: int | None, *streams: str, runner_error: str | None = None) -> LimitScope | None:
    return limit_scope(text) if (text := limit_text_of_probe(exit_code, *streams, runner_error=runner_error)) else None


def _final_error_block(text: str) -> str:
    lines = [line for line in (text or "").splitlines() if line.strip() and not line.lstrip().startswith(_HTTPX_HINT)]
    kept = 1
    is_runner_line = len(lines) >= 2 and lines[-2].lstrip().startswith(_AGY_ERROR_PREFIX)
    if is_runner_line and _STANDALONE_RESET_LINE_RE.match(lines[-1]):
        kept = 3 if len(lines) >= 3 and lines[-3].lstrip().lower().startswith("error: individual quota reached") else 2
    return "\n".join(lines[-kept:])
