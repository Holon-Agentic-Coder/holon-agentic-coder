from __future__ import annotations

import re

CLAUDE_MODEL_FAMILIES = ("fable", "opus", "sonnet", "haiku")
_FAMILIES_PATTERN = "|".join(CLAUDE_MODEL_FAMILIES)
# why: a runner words its limit messages freely, so its own error text is refused only when the words before the limit
# why: show a mention: a review, a test, a bug in code, a negation or the front of a longer name.
_MENTION_RE = re.compile(
    r"(?i)\b(?:review|(?:py|unit)?tests?(?:\b|_)|testing|tested|assert|mention|treat|ignor|describ|documentation)\w*|\b"
    r"(?:sentence|wording|phrase|string|literal|regex|pattern|quot(?:e[sd]?|ing)|noted|notes|says|said|examples?|expect"
    r"(?:s|ed|ing)?|diff|docs?|docstrings?|comments?|findings?|summary|fixtures?|mock(?:s|ed)?|stubs?|prints?|handl"
    r"(?:es?|ed|ing)|pars(?:es?|ed|er|ing)|covers|adds|added|removes|removed|why|whether|where)\b|\s#(?:\s(?!\s*\d)|$)"
    r"|\btext\b(?!-)|\b(?:a|the|this|that)\s+messages?\b(?!\s*[:=])|\b(?:in|inside|within|find|match)\s+(?:(?:an?|the"
    r"|this|that)\s+)?messages?\b|\b(?:assertion|type|value|attribute|name|key|index|import|syntax)(?:error"
    r"|exception)\b|\b(?:(?:no|not|without|never|isnt|wasnt)(?:\s+(?:an?|any|the|your))?\s*|non-?)$"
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
_CODE_BEFORE_PAYLOAD_RE = re.compile(
    r"(?:\b(?!\w*(?:error|err|exception|response|body|details?|cause)\s*[(=])\w+\s*[(=]|\breturn)\s*$", re.IGNORECASE
)
_PATH_SEPARATORS = ("/", "\\", ".")
# why: a diff, a quoted reply and a table print text that somebody else wrote.
_COPIED_LINE_RE = re.compile(r"\s*(?:[-+>|]|E\s{2,})")
# why: single-quote delimiters exclude apostrophes between word chars so contractions like You've or org's stay intact.
_QUOTED_SPAN_RE = re.compile(
    r'"[^"\n]*"|`[^`\n]*`'
    r"|(?<![A-Za-z0-9_])'(?:[^'\n]|(?<=[A-Za-z0-9_])'(?=[A-Za-z0-9_]))*'(?![A-Za-z0-9_])"
)
_APOSTROPHE_RE = re.compile(r"['\u2019]")
_PARENTHESES_RE = re.compile(r"\([^()]*\)")
# why: the reply is written by the model, so a limit on it counts only behind error labels and the opening words of a
# why: limit sentence, never behind ordinary prose.
_REPLY_LEAD_WORD_RE = re.compile(
    rf"\d+(?:[a-z]\d*)?|{_FAMILIES_PATTERN}|a|an|the|this|that|your|our|you|youve|youre|we|have|has|had|are|is|been|was"
    r"|will|would|exceed|exceeds|exceeded|reached|hit|over|with|at|api|error|errors|err|fatal|remote|graphql|gh|git"
    r"|http|https|stream|agy|request|requests|requested|url|server|response|returned|failed|failure|status|code|last"
    r"|retry|limit|unexpected|exception|unable|access|claude|ai|anthropic|openai|gemini|google|codex|github|antigravity"
    r"|model|account|accounts|org|orgs|organization|organizations|organisation|organisations|workspace|project|user"
    r"|team|plan|monthly|daily|weekly|hourly|current|total|secondary|primary|individual|third|party|quota|resource"
    r"|exhausted|to|from|provider|service|its|it|rejected|disconnected|before|completion|attempt|attempts|after|when"
    r"|talking|insufficient|core|warning|warn|info|currently|temporarily|upstream|client|gaxios|resourceexhausted|turn"
    r"|sorry|selected|specified|pro|max|rpc|desc|(?!(?:assertion|type|value|attribute|name|key|index|import|syntax"
    r"|runtime)(?:error|exception))[a-z]+(?:error|exception)"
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
_MESSAGE_NOUN_PATTERN = r"(?:error|exception|response|backoff|fallback|retr(?:y|ie(?=s))|event|counter)"
_CODE_NOUN_PATTERN = (
    r"(?:path|case|scenario|behaviou?r|flow|function|method|module|clause|guard|callback|loop|helper|hook|wrapper"
    r"|branch|class|line|statement|step|variable|constant|flag|argument|parameter|middleware|decorator"
    r"|implementation|feature)"
)
# why: a provider reports a failure or a state of the limit itself, so behind these only a word about code decides.
_REPORTED_NOUN_PATTERN = r"(?:failure|state|code)"
_LEADING_NOUNS_PATTERN = (
    rf"(?:(?:{_CODE_NOUN_PATTERN}|{_MESSAGE_NOUN_PATTERN}|{_REPORTED_NOUN_PATTERN}|block|condition)e?s?[\s_-]){{0,2}}"
)
_DETERMINER_PATTERN = r"(?:an?|the|this|that|its|our)"
_PLACE_PATTERN = (
    rf"\s+(?:in|inside|within|at|on|from|of|for)\s+(?:{_DETERMINER_PATTERN}\s+)?(?!{_DETERMINER_PATTERN}\s)"
    r"[\w./:-]*\w(?:\(\))?(?:\s+[\w./:-]*\w){0,2}?(?=\s)"
)
_ADVERB_PATTERN = r"\s+(?:(?:never|always|still|also|now|often|sometimes|only|just|then|[a-z]+ly)\s+)?"
_NEGATION_PATTERN = r"(?:n['\u2019]?t)?"
_MODAL_PATTERN = rf"(?:(?:can|could|will|would|should|might|must|ca|wo){_NEGATION_PATTERN}|may|cannot)"
_SINGULAR_AUXILIARY_PATTERN = rf"(?:(?:is|was|has|had|does|did){_NEGATION_PATTERN}|{_MODAL_PATTERN})"
_PLURAL_AUXILIARY_PATTERN = rf"(?:(?:are|were|have|had|do|did){_NEGATION_PATTERN}|{_MODAL_PATTERN})"
_VERB_THAT_IS_NO_NOUN_PATTERN = (
    r"(?:appear|assume|become|come|corrupt|depend|disappear|expect|fail|go|happen|hide|ignore|keep|lack|lose|occur"
    r"|overwrite|prevent|propagate|raise|seem|swallow|terminate|throw|vanish)"
)
_VERB_PATTERN = (
    rf"(?:{_VERB_THAT_IS_NO_NOUN_PATTERN}|abort|block|break|bubble|bypass|call|cancel|catch|cause|change|crash|create"
    r"|delay|delete|disable|drop|end|enter|escape|exit|fall|fire|flood|force|get|give|handle|hang|interrupt|kill|lead"
    r"|leak|leave|let|log|look|make|mask|match|miss|need|open|pass|poison|print|produce|reach|remain|remove|reset"
    r"|return|run|send|set|show|skip|slip|spam|stall|start|stay|stop|surface|take|trigger|turn|use|wake|work|write)"
)
_WORD_ABOUT_CODE_PATTERN = (
    r"(?:(?:un)?(?:caught|checked|covered|handled|tested|used)|broken|discarded|dropped|hard-?coded|hidden|ignored"
    r"|leaked|logged|lost|masked|missing|overwritten|refactored|skipped|swallowed|thrown|unreachable|wrong)\b"
)
_THIRD_PERSON_VERB_PATTERN = (
    r"(?!(?:as|its|his|this|perhaps|sometimes|details|hours|minutes|seconds|days|times|requests|tokens|models|attempts"
    r"|limits)\b)[a-z]+(?<![su])s"
)
_END_OF_STATEMENT_PATTERN = r"\s*(?:$|[^\w\s'\u2019-]|-(?!\w))"
_NUMBER_PATTERN = r"\d++(?:[.,:]\d++)*+"
_WEEKDAY_PATTERN = r"(?:mon|tues?|wed(?:nes)?|thu(?:rs?)?|fri|sat(?:ur)?|sun)(?:days?)?"
_MONTH_PATTERN = r"(?:jan|feb|mar|apr|may|june?|july?|aug|sept?|oct|nov|dec)(?:r?uary|ch|il|ust|ember|ober)?\b"
_DATE_PATTERN = rf"(?:\d{{4}}-\d\d-\d\d(?!\d)|{_MONTH_PATTERN}\.?\s+\d|\d{{1,2}}(?:st|nd|rd|th)?\s+{_MONTH_PATTERN})"
# why: a digit may follow a unit at once, as in 28m42s.
_PERIOD_PATTERN = r"(?:ms|[smhdw]|(?:(?:milli)?second|sec|min(?:ute)?|hr|hour|day|week|month|year)s?)(?:\b|(?=\d))"
_CLOCK_OR_DATE_PATTERN = (
    rf"(?:{_NUMBER_PATTERN}\s*(?:{_PERIOD_PATTERN}|(?:[ap]\.?m|utc|gmt|today|tomorrow|tonight|o['\u2019]?clock)\b)"
    rf"|\d{{1,2}}:\d\d|{_DATE_PATTERN}|(?:noon|midnight|today|tomorrow|tonight|{_WEEKDAY_PATTERN})\b(?!['\u2019])|"
    rf"(?:the\s+)?next\s+(?:\d|{_PERIOD_PATTERN}|(?:reset|window|morning|{_WEEKDAY_PATTERN})\b))"
)
_TIME_LEAD_PATTERN = (
    r"(?:~\s*|(?:about|almost|another|approx\.|around|exactly|fewer|just|less|local|nearly|over|some|the|under|utc|gmt"
    r"|pacific|at\s+(?:least|most)|(?:more|no\s+(?:later|more)|later)(?=\s+than)|than|up\s+to|approx|[a-z]+ly)\s+){0,5}"
)
_STATED_TIME_PATTERN = (
    rf"(?:{_TIME_LEAD_PATTERN}(?:{_CLOCK_OR_DATE_PATTERN}|{_NUMBER_PATTERN}(?:{_END_OF_STATEMENT_PATTERN}|\s*(?:x|times"
    rf"|percent|per|requests?|tokens?)\b))|(?:the\s+)?end(?:\s+of\b|{_END_OF_STATEMENT_PATTERN}))"
)
_TIME_WORD_PATTERN = r"(?:after|at|before|by|for|in|on|till|through|until|within)"
# why: "the second step" and "the month view" name a thing and no time, so no noun may follow the word for a period.
_NO_NOUN_BEHIND_PATTERN = (
    r"(?!-?\w|\s+(?!(?:after|and|as|at|because|before|but|by|due|for|from|if|in|of|on|or|please|re(?:try|maining)|since"
    r"|so|then|to|try|unless|until|utc|wait|when|while|with|your?|[a-z]+ly)\b)[a-z])"
)
_SPAN_PATTERN = (
    rf"(?:{_PERIOD_PATTERN}|(?:cool-?down|cycle|(?<=billing\s)date|(?<=reset\s)date|moment|morning|night|period|reset"
    rf"|while|window)\b){_NO_NOUN_BEHIND_PATTERN}"
)
_COUNT_PATTERN = (
    r"(?:(?:\d+|an?|another|brief|couple|few|half|last|more|next|of|other|past|several|short|this|one|two|three|four"
    r"|five|six|seven|eight|nine|ten|twelve|[a-z]+t(?:een|y))[\s-]+)"
)
# why: a bare "last week" is history, and a limit that a message states ends in the future.
_WHEN_PATTERN = (
    rf"(?:(?:{_TIME_WORD_PATTERN}\s+|(?!(?:the\s+)?(?:last|past)\s)){_TIME_LEAD_PATTERN}(?:{_CLOCK_OR_DATE_PATTERN}"
    rf"|{_COUNT_PATTERN}{{1,4}}{_SPAN_PATTERN}|\d{{1,2}}(?:st|nd|rd|th)\b{_NO_NOUN_BEHIND_PATTERN})"
    rf"|{_TIME_WORD_PATTERN}\s+(?:(?:its|the|this|your)\s+(?!second))?(?:(?:end|first|rest|start|top)\s+of\s+(?:[a-z]+"
    r"\s+){1,3}|(?:(?:billing|current|limit|next|quota|rate|reset|rolling|session|usage|(?:dai|hour|month|week)ly)"
    rf"\s+){{0,3}}){_SPAN_PATTERN}|{_TIME_WORD_PATTERN}\s+"
    rf"(?:{_TIME_LEAD_PATTERN}{_NUMBER_PATTERN}{_END_OF_STATEMENT_PATTERN}|(?!may){_MONTH_PATTERN})|until\s+further"
    r"\s+notice\b|(?:once|till|until|when)\s+(?:(?:[a-z]+\s+){0,3}?(?:block|cool-?down|cycle|hour|day|it|limit|month"
    r"|period|quota|week|window)s?\s+(?:(?:has|have|is|will)\s+)?(?:elapse|end|expire|over|pass|refill|renew|reset)"
    r"(?:e?[ds])?\b|you\b))"
)
_SOON_OR_WHEN_PATTERN = rf"(?:(?:soon|shortly)\b|{_WHEN_PATTERN})"
# why: a provider names no file, helper or test of ours, so a time or an event beside one is about our code.
_BESIDE_OUR_CODE_PATTERN = (
    rf"(?:[\w:,]*[\w,]\s+){{0,8}}?(?:{_WORD_ABOUT_CODE_PATTERN}|(?:after|at|but|by|during|from|in|inside|on|until|when"
    r"|while|within)\s+(?:(?!(?:and|at|before|for|if|in|on|or|please|so|to|try|until|when|your)\b)[a-z]+\s+){0,4}?"
    rf"(?:[\w/.-]*\w(?:\(\)|\.(?:go|java|js|py|rb|rs|sh|tsx?)\b)|(?:(?:(?!case){_CODE_NOUN_PATTERN}|build|cache|caller"
    r"|ci|client|code|constructor|fake|handler|job|mock|parser|pipeline|poller|restart|runner|script|startup|stub|suite"
    r"|test|worker)(?:e?s)?)\b|(?:each|every|a\s+(?:failed|new|successful))\s+(?:attempt|call|failure"
    r"|request|retry|run|success)\b))"
)
# why: a verb is part of the sentence only in running text: a capital opens an instruction, a colon makes a label.
_IN_RUNNING_TEXT_PATTERN = r"(?-i:(?=[a-z]))"
_VERB_END_PATTERN = r"(?![\w'\u2019-]|\s*[:=])"
_RESET_CONTINUATION_PATTERN = (
    rf"(?:(?:\s+{_TIME_WORD_PATTERN})?{_END_OF_STATEMENT_PATTERN}|\s+(?:(?:again|automatically|later|soon|shortly|daily"
    rf"|hourly|weekly|monthly)\b|(?:(?:each|every)\s+)?{_WHEN_PATTERN}|(?:each|every)\s+{_SPAN_PATTERN}))"
)
_STATED_RESET_PATTERN = rf"(?:resets?|expires?|lasts?){_RESET_CONTINUATION_PATTERN}"
_CODE_VALUE_PATTERN = (
    r"(?:[a-z\d]+_\w|(?:(?=[a-z-]*\d)[\w.,-]*\w|(?:[a-z]+-)*(?:limit|quota|rate|request|resource)s?-[a-z-]*[a-z]|(?-i:"
    r"(?:[A-Z][a-z]+){2,}(?<!Error)(?<!Errors)(?<!Exception)(?<!Exceptions)|[A-Z][a-z]+Limit\w*))(?=\s*(?:$|[^\w\s])))"
)
# why: a quoted value is cut out before a line is judged, so a statement may end behind the verb.
_VALUE_OR_OUTCOME_PATTERN = (
    rf"(?:is|are|was|were)(?:\s+{_CODE_VALUE_PATTERN}|\s*(?:$|[.,;:!?]))|(?:{_SINGULAR_AUXILIARY_PATTERN}"
    rf"|{_PLURAL_AUXILIARY_PATTERN})\s+(?:(?:re)?try\b|(?:be(?:en)?\s+)?(?:exceed|exhaust|reach)\w*"
    rf"(?:{_END_OF_STATEMENT_PATTERN}|\s+(?:\d|(?:again|at|by|for|in|on|per|please|until|your|today|(?:(?:its|the)\s+)?"
    r"(?:[a-z]+\s+)?(?:limit|quota))\b)))"
)
_COURSE_ADVERBS_PATTERN = r"(?:\s+(?:be|been|being|just|now|still|[a-z]+ly)){0,3}"
_PRESENT_COURSE_PATTERN = (
    rf"(?:(?:is|are|do|does){_NEGATION_PATTERN}|{_MODAL_PATTERN}|stays?|remains?)"
    rf"(?:\s+not(?=(?:\s+[a-z]+){{1,5}}\s+(?:before|until)\b))?{_COURSE_ADVERBS_PATTERN}"
    rf"(?:\s+(?:about|due|expected|going|scheduled|set|supposed)\s+to{_COURSE_ADVERBS_PATTERN})?"
)
_END_PATTERN = r"(?:reset|expired?|last|end|lift(?:ed)?|clear|finish|over)"
_IN_FORCE_PATTERN = (
    rf"(?:{_PRESENT_COURSE_PATTERN}(?:\s+(?:remain|stay))?|(?:has|have)\s+been{_COURSE_ADVERBS_PATTERN})\s+"
    r"(?:active|enforced|extended(?:\s+to)?|imposed|valid|in\s+(?:effect|force|place))"
)
# why: a second clause behind "and" or "but" tells what our code did with the message.
_NO_CLAUSE_ABOUT_OUR_CODE_PATTERN = (
    r"(?!(?:[^.;:!?]|\.(?=\w))*?\b(?:but\s+(?!(?:can|may|please|re?try|should|will|you|your)\b)"
    r"|and\s+(?:(?:are|has|have|is|never|not|then|was|we|were)\b|(?:(?:an?|its|our|the)\s+)?"
    r"(?!(?:access|account|limit|quota|requests?)\b)[a-z]+\s+(?:is|was|[a-z]+(?:ed|(?<!s)s))\b"
    rf"|[a-z]+ed(?:{_END_OF_STATEMENT_PATTERN}|\s+(?:again|as|by|in|on|to|twice)\b))))"
)
_ARRIVAL_CONTINUATION_PATTERN = (
    rf"{_NO_CLAUSE_ABOUT_OUR_CODE_PATTERN}(?:\s+[a-z]+ly)?(?:{_END_OF_STATEMENT_PATTERN}|\s+(?:{_WHEN_PATTERN}|again\b"
    r"|\d+\s+times\b|(?:after|and|at|because|but|by|due\s+to|for|from|since|via|when|while|with)\s"
    r"|(?:during|in|on)\s+(?:(?:the\s+(?:current|last|past|same)|this|your)\b|[a-z]+://)))"
)
# why: behind an auxiliary these say when the limit ends or that it has struck, which a message states about itself.
_STATED_COURSE_PATTERN = (
    rf"(?:{_PRESENT_COURSE_PATTERN}\s+(?:{_END_PATTERN}|(?:remain|stay|continue|persist)|retr(?:y|ied|yable)|tried"
    r"|allowed|attempted|available|permitted|possible|resumed?|scheduled|start(?:ed)?)(?:\s+again)?"
    rf"|{_IN_FORCE_PATTERN})\s+{_WHEN_PATTERN}|(?:(?:will|wo){_NEGATION_PATTERN}{_COURSE_ADVERBS_PATTERN}"
    rf"|{_PRESENT_COURSE_PATTERN}(?<=\sto))\s+{_END_PATTERN}{_RESET_CONTINUATION_PATTERN}|(?:(?<=block\s)|(?<=blocks\s)"
    rf"|(?<=backoff\s)|(?<=condition\s)|(?<=fallback\s)){_IN_FORCE_PATTERN}(?:{_END_OF_STATEMENT_PATTERN}|\s+and\s+"
    rf"(?:will\s+)?(?:end|expire|reset)s?\b)|(?:is|are|was|were|has|have|had){_COURSE_ADVERBS_PATTERN}\s+(?:occurred"
    rf"|received)\b{_ARRIVAL_CONTINUATION_PATTERN}"
)
# why: a block is the limit itself, so it can be removed or set, while a retry or a counter is removed from our code.
_STATED_COURSE_OF_A_BLOCK_PATTERN = (
    rf"{_PRESENT_COURSE_PATTERN}\s+(?:cleared|dropped|released|removed|revoked|waived)\s+{_SOON_OR_WHEN_PATTERN}"
    rf"|(?:{_PRESENT_COURSE_PATTERN}|(?:(?:has|have)\s+been|was|were){_COURSE_ADVERBS_PATTERN})"
    rf"\s+(?:activated|applied|kept|placed|set|triggered)\s+{_WHEN_PATTERN}"
)
_STATED_CODE_PATTERN = (
    rf"(?:is|was)\s+\d{{3,}}\b(?!\s+lines)|(?:{_SINGULAR_AUXILIARY_PATTERN}{_COURSE_ADVERBS_PATTERN}\s+(?:detected"
    r"|encountered|included|occurred|raised|received|reported|returned|sent|set(?:\s+to\s+\d+)?)|appears|comes|occurs"
    rf"|persists|remains){_ARRIVAL_CONTINUATION_PATTERN}"
    r"|(?:applies\s+to|denotes|indicates|means|says|signals|stands\s+for)\s+(?!(?:nothing|something)\b)\w"
)
_STATED_BY_A_MESSAGE_PATTERN = (
    rf"ends?\s+{_SOON_OR_WHEN_PATTERN}|[a-z]+\s+(?:(?:per|until)\b|(?:at|in|on|after|for|within)"
    rf"\s+{_STATED_TIME_PATTERN}|{_NUMBER_PATTERN}\s*(?:{_PERIOD_PATTERN}|(?:[ap]\.?m|per)\b))|{_STATED_COURSE_PATTERN}"
)
_STATEMENT_OF_A_LIMIT_RES = {
    noun: re.compile(rf"(?i:{value}|(?!{_BESIDE_OUR_CODE_PATTERN})(?:{_STATED_RESET_PATTERN}|{stated}))")
    for noun, value, stated in (
        ("code noun", r"(?!)", r"(?!)"),
        ("code", _VALUE_OR_OUTCOME_PATTERN, _STATED_CODE_PATTERN),
        ("message", _VALUE_OR_OUTCOME_PATTERN, _STATED_BY_A_MESSAGE_PATTERN),
        ("block", _VALUE_OR_OUTCOME_PATTERN, f"{_STATED_BY_A_MESSAGE_PATTERN}|{_STATED_COURSE_OF_A_BLOCK_PATTERN}"),
    )
}
# why: behind a status number or the word error the code is the provider's own, so only a word about code decides there.
_SINGULAR_CODE_PATTERN = rf"(?:{_CODE_NOUN_PATTERN}|(?<!429[\s_-])(?<!error[\s_-])(?<!response[\s_-])(?P<code>code))"
_SINGULAR_MESSAGE_PATTERN = rf"(?:(?P<message>{_MESSAGE_NOUN_PATTERN})|(?P<block>block|condition))"
_PLURAL_NOUN_PATTERN = (
    rf"(?:{_CODE_NOUN_PATTERN}e?s|(?P<messages>{_MESSAGE_NOUN_PATTERN}s)|(?P<blocks>blocks|conditions))"
)
_NOUN_AND_ITS_VERB_PATTERN = "|".join(
    rf"{noun}(?:{_PLACE_PATTERN}{_ADVERB_PATTERN}{_IN_RUNNING_TEXT_PATTERN}"
    rf"(?=(?:{auxiliary}|{_VERB_THAT_IS_NO_NOUN_PATTERN}{verb_ending}){_VERB_END_PATTERN})"
    rf"|{_ADVERB_PATTERN}{_IN_RUNNING_TEXT_PATTERN}(?=(?:{auxiliary}|{verb}){_VERB_END_PATTERN}))"
    for noun, auxiliary, verb, verb_ending in (
        (_SINGULAR_CODE_PATTERN, _SINGULAR_AUXILIARY_PATTERN, _THIRD_PERSON_VERB_PATTERN, "e?s"),
        (_SINGULAR_MESSAGE_PATTERN, _SINGULAR_AUXILIARY_PATTERN, f"{_VERB_PATTERN}e?s", "e?s"),
        (_PLURAL_NOUN_PATTERN, _PLURAL_AUXILIARY_PATTERN, _VERB_PATTERN, ""),
    )
)
_REPORTED_AND_ITS_VERB_PATTERN = (
    rf"{_REPORTED_NOUN_PATTERN}s?(?:{_PLACE_PATTERN})??{_ADVERB_PATTERN}{_IN_RUNNING_TEXT_PATTERN}(?:"
    rf"(?:{_SINGULAR_AUXILIARY_PATTERN}|{_PLURAL_AUXILIARY_PATTERN})(?:\s+(?:be|been|being|not|never|always|still|now"
    rf"|[a-z]+ly)){{0,3}}\s+{_WORD_ABOUT_CODE_PATTERN}|(?:(?<=s\s)|(?=[a-z]+s\b))(?:abort|break|bubble|corrupt|crash"
    r"|disappear|drop|escape|hide|ignore|kill|leak|lose|mask|overwrite|poison|propagate|skip|swallow|vanish)"
    rf"(?:e?s)?{_VERB_END_PATTERN})"
)
_SENT_BY_A_NAMED_SENDER_PATTERN = (
    rf"(?<=requests)\s+(?:(?:is|was|has|gets?|got){_NEGATION_PATTERN}|{_PLURAL_AUXILIARY_PATTERN})(?:\s+(?:be|been"
    r"|being|not|also|still|now|often|[a-z]+ly)){0,3}\s+(?:sent|made|issued|fired|triggered|generated|caused|produced"
    r"|started|submitted)(?:\s+(?!(?:please|slow|retry|try|wait|reduce|pause|stop|lower|limit|cut|throttle|decrease"
    rf"|increase|upgrade|spread|back\s+off)\b)[\w'\u2019./-]*\w){{0,6}}?\s+by\s+(?!{_STATED_TIME_PATTERN}|half\b(?!\s+"
    rf"(?:of\s+)?(?:our|the)\b)|an?\s+(?:factor|quarter|half)\b|a\s+third\b(?![\s-]+party)|a\s+few\s+{_PERIOD_PATTERN}"
    rf"|[a-z]+ing(?:{_END_OF_STATEMENT_PATTERN}|\s+(?:\d|(?:{_DETERMINER_PATTERN}|again|all|and|at|each|every|for|from"
    r"|in|it|less|more|on|or|so|them|to|too|with|without|your|[a-z]+ly)\b)))\w"
)
# why: a sentence about a limit goes on with a noun for code and its verb, or names who sent the requests.
_SENTENCE_ABOUT_A_LIMIT_RE = re.compile(
    rf"(?i:{_FURTHER_LIMIT_WORDS_PATTERN}(?:(?:\s+|[_-]){_LEADING_NOUNS_PATTERN}"
    rf"(?:{_NOUN_AND_ITS_VERB_PATTERN}|{_REPORTED_AND_ITS_VERB_PATTERN})|{_SENT_BY_A_NAMED_SENDER_PATTERN}))"
)


def strip_quoted_spans(text: str, *, keep_length: bool = False) -> str:
    return _QUOTED_SPAN_RE.sub(lambda span: " " * len(span.group()) if keep_length else "", text) if text else ""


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


def _goes_on_as_a_sentence(statement: str, wording_end: int) -> bool:
    sentence = _SENTENCE_ABOUT_A_LIMIT_RE.match(statement, wording_end)
    if sentence is None:
        return False
    noun = (sentence.lastgroup or "code noun").removesuffix("s")
    return _STATEMENT_OF_A_LIMIT_RES[noun].match(statement, sentence.end()) is None


def only_mentions_a_limit(statement: str, wording: re.Match[str]) -> bool:
    lead_in = statement[: wording.start()]
    # why: "separate limit" and "corporate limit" hold the letters of a rate limit without naming one.
    if lead_in.endswith(_PATH_SEPARATORS) or (wording.group().startswith("rate") and re.search(r"[a-z]$", lead_in)):
        return True
    is_longer_name = _NAME_TAIL_RE.match(statement, wording.end()) is None
    return is_longer_name or _goes_on_as_a_sentence(statement, wording.end()) or has_words_of_a_mention(lead_in)


def is_copied_line(line: str) -> bool:
    return _COPIED_LINE_RE.match(line) is not None


# why: a payload behind a mention, a diff mark or a piece of code is data that a test or a log line prints.
def introduces_printed_data(label: str) -> bool:
    is_code = _CODE_BEFORE_PAYLOAD_RE.search(label) is not None
    return is_code or is_copied_line(label) or has_words_of_a_mention(label)
