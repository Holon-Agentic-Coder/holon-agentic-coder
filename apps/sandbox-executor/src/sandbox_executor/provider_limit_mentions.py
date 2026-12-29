from __future__ import annotations

import re

CLAUDE_MODEL_FAMILIES = ("fable", "opus", "sonnet", "haiku")
_FAMILIES_PATTERN = "|".join(CLAUDE_MODEL_FAMILIES)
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
    r"(?:\s+(?:after|at|during|for|in|on|while|with)\b[^:\]]*|\s*)):"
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
_ATTACHED_NAME_RE = re.compile(r"(?<![\w-])[\w-]*[_-]$")
_ATTACHED_WORD_RE = re.compile(
    r"\d+|account|anthropic|api|claude|code|codex|current|daily|day|error|free|gemini|github|global|google|hour|hourly"
    r"|http|input|insufficient|minute|model|monthly|openai|org|organization|output|per|primary|project|provider"
    r"|requests?|resource|response|secondary|status|tier|tokens?|total|user|weekly|workspace|x"
)
_URL_RE = re.compile(r"\b[a-z]+://\S*[^\s:]", re.IGNORECASE)
_APOSTROPHE_RE = re.compile(r"['\u2019]")
_PARENTHESES_RE = re.compile(r"\([^()]*\)")
# why: the reply is written by the model, so a limit on it counts only behind error labels and the opening words of a
# why: limit sentence, never behind ordinary prose.
_REPLY_LEAD_WORD_RE = re.compile(
    rf"\d+(?:[a-z]\d*)?|{_FAMILIES_PATTERN}"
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
# why: wording that runs on into a longer name or into the subject of a bug, such as rate_limit_wait.py or rate limit
# why: handling, names a file, a symbol or a piece of code, not a limit.
_NAME_TAIL_RE = re.compile(
    r"(?i)(?:ed|s|ing)?(?:_?(?:error|exceeded|reached|exception))?(?![\w/\\-]|\.\w|[:;,)\]]*\s+#\s(?!\s*\d))"
    r"(?!\s+(?:(?:error|exceeded|reached)\s+)?(?:tests?(?:\b|_)|(?:handling|handler|parser|parsing|checks?|rules?"
    r"|detection|(?:response\s+)?headers?|patterns?|classifier|logic|wording|sentence|text)\b|messages?\b(?!\s*:)"
    r"|wait(?:s|ing)?\b(?!\s+(?:time\b|until\b|for\b|and\b|an?\b|\d))"
    r"|(?:is|are|was|were)\s+(?:not|never|the|an?|what|missing|wrong|(?!exceed|reach|exhaust)[a-z]+ed)\b))"
)
_FURTHER_LIMIT_WORDS_PATTERN = (
    r"(?:ed|s|ing)?(?:[\s_:-]+(?:too\s+many|requests?|quota|rate|usage|limit(?:s|ed)?|insufficient|exceeded|reached"
    r"|exhausted)(?![a-z]))*"
)
# why: a message that states a limit uses these nouns too, so behind them only a listed verb makes a mention.
_MESSAGE_NOUN_PATTERN = r"(?:error|exception|response|failure|state|code|condition|block|backoff|fallback|retry)"
_CODE_NOUN_PATTERN = (
    r"(?:path|case|scenario|behaviou?r|flow|function|method|module|clause|guard|callback|loop|helper|hook|wrapper"
    r"|branch|class)"
)
_PLURAL_NOUN_PATTERN = rf"(?:(?:{_MESSAGE_NOUN_PATTERN}|{_CODE_NOUN_PATTERN})s|branches|classes|retries)"
_LEADING_NOUNS_PATTERN = rf"(?:(?:{_PLURAL_NOUN_PATTERN}|{_MESSAGE_NOUN_PATTERN}|{_CODE_NOUN_PATTERN})[\s_-]){{0,2}}"
_FILE_PLACE_PATTERN = r"(?:\s+(?:in|inside|within)\s+[\w./-]+\.[a-z]{1,4}(?::\d+)?(?=\s))?"
_PLACE_PATTERN = (
    r"(?:\s+(?:in|inside|within|at|on|from|of|for)\s+(?:(?:an?|the|this|that|its|our)\s+)?"
    r"[\w./:-]*\w(?:\(\))?(?:\s+[\w./:-]*\w){0,2}?(?=\s))??"
)
_ADVERB_PATTERN = r"\s+(?:(?:never|always|still|also|now|often|sometimes|only|just|then|[a-z]+ly)\s+)?"
_NEGATION_PATTERN = r"(?:n['\u2019]?t)?"
_MODAL_PATTERN = rf"(?:(?:had|did|can|could|will|would|should|might|must|ca|wo){_NEGATION_PATTERN}|may|cannot)"
_SINGULAR_AUXILIARY_PATTERN = rf"(?:(?:is|was|has|does){_NEGATION_PATTERN}|{_MODAL_PATTERN})"
_PLURAL_AUXILIARY_PATTERN = rf"(?:(?:are|were|have|do){_NEGATION_PATTERN}|{_MODAL_PATTERN})"
_VERB_PATTERN = (
    r"(?:fail|return|raise|need|lack|hide|skip|swallow|break|drop|lose|leak|hang|fire|stay|remain|seem|appear|cause"
    r"|trigger|lead|throw|assume|depend|block|get|run|use|call|log|stop|end|work|look|expect|ignore|handle|set|write"
    r"|make|kill|propagate|bubble|escape|vanish|disappear|crash|miss|catch|reach|pass|match|go)"
)
_PLURAL_VERB_PATTERN = (
    rf"(?:{_VERB_PATTERN}|abort|bypass|cancel|change|come|corrupt|create|delay|delete|disable|enter|exit|fall|flood"
    r"|force|give|happen|interrupt|keep|leave|let|mask|occur|open|overwrite|poison|prevent|print|produce|remove|reset|send|show"
    r"|slip|spam|stall|start|surface|take|terminate|turn|wake)"
)
_ANY_THIRD_PERSON_VERB_PATTERN = (
    r"(?!(?:as|its|his|this|perhaps|sometimes|details|hours|minutes|seconds|days|times|requests|tokens|models|attempts"
    r"|limits|resets|expires|lasts)\b)[a-z]+(?<![su])s"
)
# why: a verb is part of the sentence only in running text: a capital opens an instruction, a colon makes a label of
# why: the word, and a number behind it is a value or a time that the message states.
_IN_RUNNING_TEXT_PATTERN = r"(?-i:(?=[a-z]))"
_VERB_END_PATTERN = r"(?![\w'\u2019-]|\s*[:=]|\s+(?:per\b|(?:(?:at|in)\s+)?\d))"
_OUTCOME_OF_A_LIMIT_PATTERN = r"(?!\s+(?:(?:re)?try\b|(?:been\s+)?(?:exceed|exhaust|reach)))"
_NOUN_WITH_ITS_VERB_PATTERN = (
    rf"(?:\s+|[_-]){_LEADING_NOUNS_PATTERN}(?:"
    rf"{_MESSAGE_NOUN_PATTERN}{_FILE_PLACE_PATTERN}{_ADVERB_PATTERN}{_IN_RUNNING_TEXT_PATTERN}"
    rf"(?:{_SINGULAR_AUXILIARY_PATTERN}{_VERB_END_PATTERN}{_OUTCOME_OF_A_LIMIT_PATTERN}"
    rf"|{_VERB_PATTERN}e?s{_VERB_END_PATTERN})"
    rf"|{_CODE_NOUN_PATTERN}{_PLACE_PATTERN}{_ADVERB_PATTERN}{_IN_RUNNING_TEXT_PATTERN}"
    rf"(?:{_SINGULAR_AUXILIARY_PATTERN}|{_ANY_THIRD_PERSON_VERB_PATTERN}){_VERB_END_PATTERN}"
    rf"|{_PLURAL_NOUN_PATTERN}{_PLACE_PATTERN}{_ADVERB_PATTERN}{_IN_RUNNING_TEXT_PATTERN}"
    rf"(?:{_PLURAL_AUXILIARY_PATTERN}|{_PLURAL_VERB_PATTERN}){_VERB_END_PATTERN})"
)
_INSTRUCTION_WORD_PATTERN = (
    r"(?:please|slow|retry|try|wait|reduce|pause|stop|lower|limit|cut|throttle|decrease|increase|upgrade|spread"
    r"|back\s+off)\b"
)
_AMOUNT_OR_TIME_PATTERN = (
    r"(?:(?:about|around|at\s+least|roughly|up\s+to)\b|\d|half\b|an?\s+(?:factor|third|quarter|half|few)\b|noon\b"
    r"|midnight\b|today\b|tomorrow\b|(?:the\s+)?(?:next|end)\b|(?:mon|tues|wednes|thurs|fri|satur|sun)day\b|[a-z]+ing\b)"
)
_SENT_BY_A_NAMED_SENDER_PATTERN = (
    rf"(?<=requests)\s+(?:(?:is|was|has|gets?|got){_NEGATION_PATTERN}|{_PLURAL_AUXILIARY_PATTERN})"
    r"(?:\s+(?:be|been|being|not|also|still|now|often|[a-z]+ly)){0,3}"
    r"\s+(?:sent|made|issued|fired|triggered|generated|caused|produced|started|submitted)"
    rf"(?:\s+(?!{_INSTRUCTION_WORD_PATTERN})[\w'\u2019./-]*\w){{0,6}}?\s+by\s+(?!{_AMOUNT_OR_TIME_PATTERN})\w"
)
# why: a sentence about a limit goes on behind the wording, either with a noun for code and its verb (the quota exceeded
# why: branch is untested) or with a passive that names who sent the requests; a message that states a limit does not.
_SENTENCE_ABOUT_A_LIMIT_RE = re.compile(
    rf"(?i:{_FURTHER_LIMIT_WORDS_PATTERN}(?:{_NOUN_WITH_ITS_VERB_PATTERN}|{_SENT_BY_A_NAMED_SENDER_PATTERN}))"
)


def _without_failed_work(label: re.Match[str]) -> str:
    return label.group() if _QUOTING_LABEL_RE.search(label.group()) else _FAILED_WORK_RE.sub("", label.group())


def _holds_only_lead_words(text: str) -> bool:
    words = re.findall(r"[a-z0-9]+", text.lower())
    return all(map(_REPLY_LEAD_WORD_RE.fullmatch, words))


def opens_like_a_provider_message(lead_in: str) -> bool:
    opening = _PARENTHESES_RE.sub(" ", lead_in)
    return _holds_only_lead_words(_APOSTROPHE_RE.sub("", opening))


def has_words_of_a_mention(text: str) -> bool:
    words = _APOSTROPHE_RE.sub("", _PARENTHESES_RE.sub(" ", _URL_RE.sub(" url ", text)))
    labels, colon, opening = words.rpartition(":")
    if _holds_only_lead_words(opening):
        words = _ERROR_LABEL_RE.sub(_without_failed_work, labels + colon) + opening
    attached = _ATTACHED_NAME_RE.search(words)
    if attached and not all(map(_ATTACHED_WORD_RE.fullmatch, re.findall(r"[^\W_]+", attached.group().lower()))):
        return True
    return _MENTION_RE.search(words) is not None


def runs_on_as_a_mention(statement: str, wording_end: int) -> bool:
    is_longer_name = _NAME_TAIL_RE.match(statement, wording_end) is None
    return is_longer_name or _SENTENCE_ABOUT_A_LIMIT_RE.match(statement, wording_end) is not None
