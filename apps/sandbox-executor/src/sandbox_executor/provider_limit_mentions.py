from __future__ import annotations

import re

CLAUDE_MODEL_FAMILIES = ("fable", "opus", "sonnet", "haiku")
# why: a runner words its limits freely, so only a review, a test, a bug, a negation or a longer name shows a mention.
_MENTION_RE = re.compile(
    r"(?i)\b(?:review|(?:py|unit)?tests?(?:\b|_)|testing|tested|assert|mention|treat|ignor|describ"
    r"|documentation)\w*|\b(?:sentence|wording|phrase|string|literal|regex|pattern|quot(?:e[sd]?|ing)|noted|notes"
    r"|says|said|examples?|expect(?:s|ed|ing)?|diff|docs?|docstrings?|comments?|findings?|summary|fixtures?|mock(?:s"
    r"|ed)?|stubs?|prints?|handl(?:es?|ed|ing)|pars(?:es?|ed|er|ing)|covers|adds|added|removes|removed|why|whether"
    r"|where)\b|\s#(?:\s(?!\s*\d)|$)|\btext\b(?!-)|\b(?:a|the|this|that)\s+messages?\b(?!\s*[:=])|\b(?:in|inside|within"
    r"|find|match)\s+(?:(?:an?|the|this|that)\s+)?messages?\b|\b(?:assertion|type|value|attribute|name|key|index|import"
    r"|syntax)(?:error|exception)\b|\b(?:(?:no|not|without|never|isnt|wasnt)(?:\s+(?:an?|any|the|your))?\s*|non-?)$"
)
# why: an error label may name the work that failed, such as "Review failed:"; that work is no mention of a limit.
_ERROR_LABEL_RE = re.compile(
    r"(?i)(?:(?<=[:\]])|^)\s*(?:(?:error|failure|failed|unable"
    r"|cannot|could\s+not)\b[^:\]]*|(?:[\w#-]+(?:/\d+)?\s+){1,6}(?<!\ban\s)(?<!\ba\s)(?<!\bthe\s)(?<!\bthis\s)(?:error"
    r"|failure|failed)(?:\s+(?:after|at|during|for|in|on|while|with)\b[^:\]]*|\s*)):"
)
# why: a text that is searched, read or written holds a quote; the words that introduce it decide, not the failed work.
_QUOTED_TEXT = (
    r"(?:(?:comments?|diff|docs?|documentation|findings?|messages?|summary|text)(?:\s+#?\d+)?(?=\s*:"
    r"|\s+(?:about|at|for|of|on|that|which)\b)|reviews?(?=\s*:|\s+(?:about|at|on|that|which)\b))"
)
_QUOTING_LABEL_RE = re.compile(
    r"(?i)\b(?:found|finds|flagged|reported|wrote"
    r"|writes)\b|\bwith\s+(?:(?:an?|the|this|that)\s+)?text\b|^\W*(?:(?:an?|the|code|pr|review(?:er)?)\s+)*(?:comments?"
    r"|findings?)(?:\s+#?\d+)?\s+(?:error|failure|failed)\b|\b(?:in|inside|within|find|match(?:ing)?|reading|pars(?:e"
    rf"|ing)|testing|describing|quoting)\s+(?:(?!(?:\w+ing|for|of|on|to|while)\b)[\w-]+\s+){{0,3}}{_QUOTED_TEXT}"
)
_FAILED_WORK_RE = re.compile(
    r"(?i)\b(?:review\w*|handl(?:e|ing)(?=\s+\w)"
    r"|pars(?:er|ing)|testing|describing|documentation|docs?|diff|summary|comments?|findings?|messages?|text)\b"
)
_ATTACHED_NAME_RE = re.compile(r"(?<![\w-])[\w-]*[_-]$")
_ATTACHED_WORD_RE = re.compile(
    r"\d+|account|anthropic|api|claude|code|codex|current|daily|day|error|free|gemini"
    r"|github|global|google|hour|hourly|http|input|insufficient|minute|model|monthly|openai|org|organization|output|per"
    r"|primary|project|provider|requests?|resource|response|secondary|status|tier|tokens?|total|user|weekly|workspace|x"
)
_URL_RE = re.compile(r"\b[a-z]+://\S*[^\s:]", re.IGNORECASE)
_CODE_BEFORE_PAYLOAD_RE = re.compile(
    r"(?:\b(?!\w*(?:error|err|exception|response|body|details?|cause)\s*[(=])\w+\s*[(=]|\breturn)\s*$", re.IGNORECASE
)
# why: a diff, a quoted reply and a table print text that somebody else wrote.
_COPIED_LINE_RE = re.compile(r"\s*(?:[-+>|]|E\s{2,})")
# why: single-quote delimiters exclude apostrophes between word chars so contractions like You've or org's stay intact.
_QUOTED_SPAN_RE = re.compile(r"""`[^`\n]*`|"[^"\n]*"|(?a:(?<!\w)'(?:[^'\n]|(?<=\w)'(?=\w))*'(?!\w))""")
_APOSTROPHE_RE = re.compile(r"['\u2019]")
_PARENTHESES_RE = re.compile(r"\([^()]*\)")
# why: the model writes the reply, so a limit counts there only behind error labels and the opening words of a limit.
_REPLY_LEAD_WORD_RE = re.compile(
    rf"\d+(?:[a-z]\d*)?|{'|'.join(CLAUDE_MODEL_FAMILIES)}|an?|the|this|that|our|you(?:r|ve|re)?|we|have|has|had|are|is"
    r"|been|was|will|would|exceed(?:s|ed)?|reached|hit|over|with|at|api|err(?:ors?)?|fatal|remote|graphql|gh|git|https?"
    r"|stream|agy|request(?:s|ed)?|url|server|response|returned|failed|failure|status|code|last|retry|limit|unexpected"
    r"|exception|unable|access|claude|ai|anthropic|openai|gemini|google|codex|github|antigravity|model|accounts?"
    r"|orgs?|organi[sz]ations?|workspace|project|user|team|plan|monthly|daily|weekly|hourly|current|total|secondary"
    r"|primary|individual|third|party|quota|resource|exhausted|to|from|provider|service|its?|rejected|disconnected"
    r"|before|completion|attempts?|after|when|talking|insufficient|core|warn(?:ing)?|info|currently|temporarily"
    r"|upstream|client|gaxios|resourceexhausted|turn|sorry|selected|specified|pro|max|rpc|desc|(?!(?:assertion"
    r"|type|value|attribute|name|key|index|import|syntax|runtime)(?:error|exception))[a-z]+(?:error|exception)"
)
# why: wording that runs on, as in rate_limit_wait.py or rate limit handling, names a file or a piece of code.
_NAME_TAIL_RE = re.compile(
    r"(?i)(?:ed|s|ing)?(?:_?(?:error|exceeded|reached"
    r"|exception))?(?![\w/\\-]|\.\w|[:;,)\]]*\s+#\s(?!\s*\d))(?!\s+(?:(?:error|exceeded|reached)\s+)?(?:tests?(?:\b"
    r"|_)|(?:handling|handler|parser|parsing|checks?|rules?|detection|(?:response\s+)?headers?|patterns?|classifier"
    r"|logic|wording|sentence|text)\b|messages?\b(?!\s*:)|wait(?:s|ing)?\b(?!\s+(?:time\b|until\b|for\b|and\b"
    r"|an?\b|\d))|(?:is|are|was|were)\s+(?:not|never|the|an?|what|missing|wrong|(?!exceed|reach|exhaust)[a-z]+ed)\b))"
)
# why: a wording that opens with 429 can end before or inside "too many requests", so its rest is stepped over.
_REST_OF_TOO_MANY_REQUESTS = r"(?:(?<=429)[^\w#]*too\smany|(?<=too many))\srequests"
# why: every other wording states a limit, and one space keeps words apart between which a quoted text was cut out.
_SENTENCE_ABOUT_A_LIMIT_RE = re.compile(
    rf"(?i)(?:{_REST_OF_TOO_MANY_REQUESTS})?(?:\s(?:exceeded|reached))?"
    r"\s(?:(?:branch(?:es)?|paths?|cases?)\s(?:is|are|was|were|has|have|had)\b"
    r"|(?:error|response)s?\s(?:is|are|was|were)\s(?:swallowed|untested|ignored|dropped|masked|lost|hidden|unhandled"
    rf"|logged|skipped)\b)|(?:{_REST_OF_TOO_MANY_REQUESTS}|(?<=too many requests))"
    r"\s(?:is|are|was|were)\s(?:sent|made)\sby\s(?:the|an?)\b"
    r"(?!\s+(?:account|organization|project|user|workspace)\b)"
)


def strip_quoted_spans(text: str, *, keep_length: bool = False) -> str:
    return _QUOTED_SPAN_RE.sub(lambda span: " " * len(span.group()) if keep_length else "", text) if text else ""


def _without_failed_work(label: re.Match[str]) -> str:
    return label.group() if _QUOTING_LABEL_RE.search(label.group()) else _FAILED_WORK_RE.sub("", label.group())


def opens_like_a_provider_message(lead_in: str) -> bool:
    words = re.findall(r"[a-z0-9]+", _APOSTROPHE_RE.sub("", _PARENTHESES_RE.sub(" ", lead_in)).lower())
    return all(map(_REPLY_LEAD_WORD_RE.fullmatch, words))


def has_words_of_a_mention(text: str) -> bool:
    words = _APOSTROPHE_RE.sub("", _PARENTHESES_RE.sub(" ", _URL_RE.sub(" url ", text)))
    labels, colon, opening = words.rpartition(":")
    if all(map(_REPLY_LEAD_WORD_RE.fullmatch, re.findall(r"[a-z0-9]+", opening.lower()))):
        words = _ERROR_LABEL_RE.sub(_without_failed_work, labels + colon) + opening
    attached = _ATTACHED_NAME_RE.search(words)
    if attached and not all(map(_ATTACHED_WORD_RE.fullmatch, re.findall(r"[^\W_]+", attached.group().lower()))):
        return True
    return _MENTION_RE.search(words) is not None


def only_mentions_a_limit(wording: re.Match[str]) -> bool:
    lead_in = wording.string[: wording.start()]
    # why: "separate limit" and "corporate limit" hold the letters of a rate limit without naming one.
    if lead_in.endswith(("/", "\\", ".")) or (wording.group().startswith("rate") and re.search(r"[a-z]$", lead_in)):
        return True
    if _NAME_TAIL_RE.match(wording.string, wording.end()) is None or has_words_of_a_mention(lead_in):
        return True
    return _SENTENCE_ABOUT_A_LIMIT_RE.match(wording.string, wording.end()) is not None


def is_copied_line(line: str) -> bool:
    return _COPIED_LINE_RE.match(line) is not None


# why: a payload behind a mention, a diff mark or a piece of code is data that a test or a log line prints.
def introduces_printed_data(label: str) -> bool:
    is_code = _CODE_BEFORE_PAYLOAD_RE.search(label) is not None
    return is_code or is_copied_line(label) or has_words_of_a_mention(label)
