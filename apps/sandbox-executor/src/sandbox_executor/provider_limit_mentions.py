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
_MESSAGE_NOUN_PATTERN = r"(?:error|exception|response|condition|block|backoff|fallback|retry|event|counter)"
_CODE_NOUN_PATTERN = (
    r"(?:path|case|scenario|behaviou?r|flow|function|method|module|clause|guard|callback|loop|helper|hook|wrapper"
    r"|branch|class|line|statement|step|variable|constant|flag|argument|parameter|middleware|decorator"
    r"|implementation|feature)"
)
# why: a provider reports a failure or a state of the limit itself, so behind these only a word about code decides.
_REPORTED_NOUN_PATTERN = r"(?:failure|state|code)"
_PLURAL_CODE_NOUN_PATTERN = rf"(?:{_CODE_NOUN_PATTERN}s|branches|classes)"
_PLURAL_MESSAGE_NOUN_PATTERN = rf"(?:{_MESSAGE_NOUN_PATTERN}s|retries)"
_LEADING_NOUNS_PATTERN = (
    rf"(?:(?:{_PLURAL_CODE_NOUN_PATTERN}|{_PLURAL_MESSAGE_NOUN_PATTERN}|{_CODE_NOUN_PATTERN}|{_MESSAGE_NOUN_PATTERN}"
    rf"|{_REPORTED_NOUN_PATTERN}s?)[\s_-]){{0,2}}"
)
_DETERMINER_PATTERN = r"(?:an?|the|this|that|its|our)"
_PLACE_PATTERN = (
    rf"\s+(?:in|inside|within|at|on|from|of|for)\s+(?:{_DETERMINER_PATTERN}\s+)?(?!{_DETERMINER_PATTERN}\s)"
    r"[\w./:-]*\w(?:\(\))?(?:\s+[\w./:-]*\w){0,2}?(?=\s)"
)
_ADVERB_PATTERN = r"\s+(?:(?:never|always|still|also|now|often|sometimes|only|just|then|[a-z]+ly)\s+)?"
_NEGATION_PATTERN = r"(?:n['\u2019]?t)?"
_MODAL_PATTERN = rf"(?:(?:had|did|can|could|will|would|should|might|must|ca|wo){_NEGATION_PATTERN}|may|cannot)"
_SINGULAR_AUXILIARY_PATTERN = rf"(?:(?:is|was|has|does){_NEGATION_PATTERN}|{_MODAL_PATTERN})"
_PLURAL_AUXILIARY_PATTERN = rf"(?:(?:are|were|have|do){_NEGATION_PATTERN}|{_MODAL_PATTERN})"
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
_VERB_ABOUT_CODE_PATTERN = (
    r"(?:abort|break|bubble|corrupt|crash|disappear|drop|escape|hide|ignore|kill|leak|lose|mask|overwrite|poison"
    r"|propagate|skip|swallow|vanish)"
)
_WORD_ABOUT_CODE_PATTERN = (
    r"(?:(?:un)?(?:caught|checked|covered|handled|tested|used)|discarded|dropped|hidden|ignored|leaked|logged|lost"
    r"|masked|missing|overwritten|skipped|swallowed|thrown|wrong)\b"
)
_THIRD_PERSON_VERB_PATTERN = (
    r"(?!(?:as|its|his|this|perhaps|sometimes|details|hours|minutes|seconds|days|times|requests|tokens|models|attempts"
    r"|limits)\b)[a-z]+(?<![su])s"
)
_END_OF_STATEMENT_PATTERN = r"\s*(?:$|[^\w\s'\u2019-]|-(?!\w))"
_WEEKDAY_PATTERN = r"(?:mon|tues|wednes|thurs|fri|satur|sun)day"
_SHORT_WEEKDAY_PATTERN = (
    rf"(?:mon|tues?|wed|thu(?:rs?)?|fri|sat|sun)\b(?:{_END_OF_STATEMENT_PATTERN}|\s+(?:\d|(?:at|morning|noon)\b))"
)
_MONTH_PATTERN = (
    r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|sept?(?:ember)?|oct(?:ober)?"
    r"|nov(?:ember)?|dec(?:ember)?)\b"
)
_DATE_PATTERN = rf"(?:\d{{4}}-\d\d-\d\d(?!\d)|{_MONTH_PATTERN}\.?\s+\d|\d{{1,2}}(?:st|nd|rd|th)?\s+{_MONTH_PATTERN})"
_PERIOD_PATTERN = r"(?:ms|[smhd]|(?:(?:milli)?second|sec|min(?:ute)?|hr|hour|day|week|month|year)s?)\b"
_CLOCK_OR_DATE_PATTERN = (
    rf"(?:\d[\d:.,]*\s*(?:{_PERIOD_PATTERN}|(?:[ap]\.?m|utc|gmt|today|tomorrow|tonight|o['\u2019]?clock)\b)"
    rf"|\d{{1,2}}:\d\d|{_DATE_PATTERN}|{_SHORT_WEEKDAY_PATTERN}"
    rf"|(?:noon|midnight|today|tomorrow|tonight|{_WEEKDAY_PATTERN})\b(?!['\u2019])"
    rf"|(?:the\s+)?next\s+(?:\d|{_PERIOD_PATTERN}|(?:reset|window|morning|{_WEEKDAY_PATTERN})\b))"
)
_STATED_TIME_PATTERN = (
    rf"(?:{_CLOCK_OR_DATE_PATTERN}|\d[\d:.,]*(?:{_END_OF_STATEMENT_PATTERN}|\s*(?:x|times|percent|per|requests?|tokens?)\b)"
    rf"|(?:the\s+)?end(?:\s+of\b|{_END_OF_STATEMENT_PATTERN}))"
)
_APPROXIMATION_PATTERN = r"(?:(?:about|almost|another|around|at\s+least|at\s+most|nearly|roughly|up\s+to)\s+)?"
_TIME_WORD_PATTERN = r"(?:after|at|before|by|for|in|on|till|through|until|within)"
# why: "the second step" and "the month view" name a thing and no time, so no noun may follow the word for a period.
_NO_NOUN_BEHIND_PATTERN = (
    r"(?!-?\w|\s+(?!(?:after|and|as|at|because|before|but|by|due|for|from|if|in|of|on|or|please|re(?:try|maining)|since|so"
    r"|then|to|try|unless|until|wait|when|while|with|your?|[a-z]+ly)\b)[a-z])"
)
_SPAN_PATTERN = (
    rf"(?:{_PERIOD_PATTERN}|(?:cycle|moment|morning|night|period|reset|while|window)\b){_NO_NOUN_BEHIND_PATTERN}"
)
_COUNT_PATTERN = (
    r"(?:(?:\d+|an?|another|brief|couple|few|half|last|more|next|of|other|past|several|short|this|one|two|three|four|five|six"
    r"|seven|eight|nine|ten|twelve|fifteen|twenty|thirty|forty|fifty|sixty|ninety)[\s-]+)"
)
_WHEN_PATTERN = (
    rf"(?:(?:{_TIME_WORD_PATTERN}\s+)?{_APPROXIMATION_PATTERN}(?:{_CLOCK_OR_DATE_PATTERN}"
    rf"|(?:the\s+)?{_COUNT_PATTERN}{{1,4}}{_SPAN_PATTERN})"
    rf"|{_TIME_WORD_PATTERN}\s+(?:(?:its|the|this|your)\s+(?!second))?(?:(?:end|first|rest|start|top)\s+of\s+(?:[a-z]+\s+){{1,3}}"
    r"|(?:(?:billing|current|limit|next|quota|rate|reset|rolling|session|usage|(?:dai|hour|month|week)ly)\s+){0,3})"
    rf"{_SPAN_PATTERN}|(?:till|until)\s+(?:\d{{1,2}}{_END_OF_STATEMENT_PATTERN}|further\s+notice\b)"
    r"|(?:once|till|until|when)\s+(?:[a-z]+\s+){1,3}(?:elapse|end|expire|refill|renew|reset)e?[ds]?\b)"
)
_REPEATED_TIME_PATTERN = rf"(?:each|every)\s+{_COUNT_PATTERN}{{0,2}}{_SPAN_PATTERN}"
_BARE_HOUR_PATTERN = rf"(?:after|at|by|in|within)\s+(?:(?:about|around)\s+)?\d{{1,2}}{_END_OF_STATEMENT_PATTERN}"
_PART_OF_OUR_CODE_PATTERN = (
    rf"(?:(?:(?!case){_CODE_NOUN_PATTERN}|build|cache|caller|client|code|constructor|fake|handler|job|mock|parser|poller"
    r"|proxy|restart|runner|script|startup|stub|suite|test|worker)s?|branches|classes)\b"
)
# why: a provider names no file, helper or test of ours, so a time or an event beside one is about our code.
_BESIDE_OUR_CODE_PATTERN = (
    rf"(?:[\w:,]*[\w,]\s+){{0,8}}?(?:{_WORD_ABOUT_CODE_PATTERN}"
    rf"|(?:after|at|but|by|during|from|in|inside|on|until|when|while|within)\s+"
    r"(?:(?!(?:and|at|before|for|if|in|on|or|please|so|to|try|until|when|your)\b)[a-z]+\s+){0,4}?"
    rf"(?:[\w/.-]*\w(?:\(\)|\.(?:go|java|js|py|rb|rs|sh|tsx?)\b)|{_PART_OF_OUR_CODE_PATTERN}"
    r"|(?:each|every|a\s+(?:failed|new|successful))\s+(?:attempt|call|failure|request|retry|run|success)\b))"
)
# why: a verb is part of the sentence only in running text: a capital opens an instruction, a colon makes a label of
# why: the word, and behind a noun that messages use too, a value or a time is what the message states.
_IN_RUNNING_TEXT_PATTERN = r"(?-i:(?=[a-z]))"
_VERB_END_PATTERN = r"(?![\w'\u2019-]|\s*[:=])"
_RESET_CONTINUATION_PATTERN = (
    rf"(?:{_END_OF_STATEMENT_PATTERN}|\s+(?:(?:again|automatically|soon|shortly|daily|hourly|weekly|monthly)\b"
    rf"|{_WHEN_PATTERN}|{_REPEATED_TIME_PATTERN}|{_BARE_HOUR_PATTERN}))"
)
_NO_RESET_PATTERN = rf"(?!(?!{_BESIDE_OUR_CODE_PATTERN})(?:resets?|expires?|lasts?){_RESET_CONTINUATION_PATTERN})"
_NO_BARE_VALUE_PATTERN = r"(?!(?:is|are|was|were)\s+(?:\d[\w.,-]*(?=\s*(?:$|[^\w\s]))|[a-z\d]+_\w))"
_NO_STATED_TIME_PATTERN = (
    rf"(?!(?!{_BESIDE_OUR_CODE_PATTERN})(?:ends?\s+{_WHEN_PATTERN}"
    rf"|[a-z]+\s+(?:(?:per|until)\b|(?:(?:at|in|on|after|for|within)\s+){_STATED_TIME_PATTERN}"
    rf"|\d[\d:.,]*\s*(?:{_PERIOD_PATTERN}|(?:[ap]\.?m|per)\b))))"
)
_COURSE_ADVERBS_PATTERN = r"(?:\s+(?:be|been|being|just|now|still|[a-z]+ly)){0,3}"
_COURSE_AUXILIARY_PATTERN = (
    rf"(?:{_SINGULAR_AUXILIARY_PATTERN}|{_PLURAL_AUXILIARY_PATTERN}|stays?|remains?)"
    rf"(?:\s+not(?=(?:\s+[a-z]+){{1,5}}\s+(?:before|until)\b))?{_COURSE_ADVERBS_PATTERN}"
)
_SCHEDULED_PATTERN = r"\s+(?:about|due|expected|going|scheduled|set|supposed)\s+to"
# why: a cap, a count or a repair with a time beside it describes how our code is built, not when the limit ends.
_BUILT_OR_COUNTED_PATTERN = (
    r"(?:added|cached|capped|clamped|computed|configured|counted|doubled|fixed|found|increased|incremented|introduced"
    r"|limited|measured|merged|reduced|rounded|seen|stored)"
)
_STATE_PATTERN = (
    rf"{_COURSE_AUXILIARY_PATTERN}(?:{_SCHEDULED_PATTERN})?(?:\s+(?:in\s+(?:effect|force|place)|extended\s+to"
    rf"|(?!(?:{_TIME_WORD_PATTERN}|{_DETERMINER_PATTERN}|{_BUILT_OR_COUNTED_PATTERN}|and|but|each|every|never|not|or|to)\b"
    rf"|{_PART_OF_OUR_CODE_PATTERN})[a-z]+)){{0,3}}"
)
# why: behind an auxiliary these say when the limit ends or that it has struck, which a message states about itself.
_NO_STATED_COURSE_PATTERN = (
    rf"(?!(?!{_BESIDE_OUR_CODE_PATTERN})(?:"
    rf"(?:(?:will|wo){_NEGATION_PATTERN}|{_COURSE_AUXILIARY_PATTERN}{_SCHEDULED_PATTERN}){_COURSE_ADVERBS_PATTERN}\s+"
    rf"(?:reset|expire|last|end|lifted){_RESET_CONTINUATION_PATTERN}|{_STATE_PATTERN}\s+{_WHEN_PATTERN}"
    rf"|(?:(?<=block\s)|(?<=blocks\s)){_STATE_PATTERN}\s+"
    rf"(?:shortly\b|soon\b|{_REPEATED_TIME_PATTERN}|{_BARE_HOUR_PATTERN})"
    r"|(?:(?<=block\s)|(?<=blocks\s)|(?<=backoff\s)|(?<=condition\s)|(?<=fallback\s))"
    rf"{_COURSE_AUXILIARY_PATTERN}(?:\s+(?:remain|stay))?{_COURSE_ADVERBS_PATTERN}\s+(?:active|enforced|imposed|valid"
    rf"|in\s+(?:effect|force|place))(?:{_END_OF_STATEMENT_PATTERN}|\s+and\s+(?:will\s+)?(?:end|expire|reset)s?\b)"
    rf"|(?:is|are|was|were|has|have|had){_COURSE_ADVERBS_PATTERN}\s+(?:occurred|received)\b))"
)
# why: a provider says of a status code only its value, its meaning or that it came; the rest is about source code.
_CODE_ITSELF_PATTERN = (
    rf"code(?!\s+(?!{_BESIDE_OUR_CODE_PATTERN})(?:(?:is|was)\s+\d{{3,}}\b(?!\s+lines)|{_SINGULAR_AUXILIARY_PATTERN}"
    rf"{_COURSE_ADVERBS_PATTERN}\s+(?:included|occurred|received|reported|returned|sent|set)\b"
    r"|(?:appear|appl(?=ie)|come|denote|indicate|mean|occur|persist|remain|say|signal)(?:ie|e)?s\b))"
)
_NO_OUTCOME_OF_A_LIMIT_PATTERN = (
    rf"(?!(?:{_SINGULAR_AUXILIARY_PATTERN}|{_PLURAL_AUXILIARY_PATTERN})\s+(?:(?:re)?try\b"
    rf"|(?:be(?:en)?\s+)?(?:exceed|exhaust|reach)\w*(?:{_END_OF_STATEMENT_PATTERN}|\s+(?:\d|(?:again|at|by|for|in|on|per"
    r"|please|until|your|today|(?:(?:its|the)\s+)?(?:[a-z]+\s+)?(?:limit|quota))\b))))"
)
_CODE_STATES_NOTHING_PATTERN = _NO_BARE_VALUE_PATTERN + _NO_OUTCOME_OF_A_LIMIT_PATTERN
_STATES_NOTHING_PATTERN = _CODE_STATES_NOTHING_PATTERN + _NO_STATED_TIME_PATTERN + _NO_STATED_COURSE_PATTERN
_NOUN_AND_ITS_VERB_PATTERN = "|".join(
    rf"{noun}(?:{_PLACE_PATTERN}{_ADVERB_PATTERN}{_IN_RUNNING_TEXT_PATTERN}{states_nothing}"
    rf"(?:{auxiliary}|{_VERB_THAT_IS_NO_NOUN_PATTERN}{verb_ending})"
    rf"|{_ADVERB_PATTERN}{_IN_RUNNING_TEXT_PATTERN}{states_nothing}"
    rf"(?:{auxiliary}|{_NO_RESET_PATTERN}{verb})){_VERB_END_PATTERN}"
    for noun, states_nothing, auxiliary, verb, verb_ending in (
        (_CODE_NOUN_PATTERN, "", _SINGULAR_AUXILIARY_PATTERN, _THIRD_PERSON_VERB_PATTERN, "e?s"),
        (_PLURAL_CODE_NOUN_PATTERN, "", _PLURAL_AUXILIARY_PATTERN, _VERB_PATTERN, ""),
        (_MESSAGE_NOUN_PATTERN, _STATES_NOTHING_PATTERN, _SINGULAR_AUXILIARY_PATTERN, f"{_VERB_PATTERN}e?s", "e?s"),
        (_PLURAL_MESSAGE_NOUN_PATTERN, _STATES_NOTHING_PATTERN, _PLURAL_AUXILIARY_PATTERN, _VERB_PATTERN, ""),
        (
            _CODE_ITSELF_PATTERN,
            _CODE_STATES_NOTHING_PATTERN,
            _SINGULAR_AUXILIARY_PATTERN,
            _THIRD_PERSON_VERB_PATTERN,
            "e?s",
        ),
    )
)
_VERB_OPENING_PATTERN = rf"(?:{_PLACE_PATTERN})??{_ADVERB_PATTERN}{_IN_RUNNING_TEXT_PATTERN}"
_REPORTED_ADVERBS_PATTERN = r"(?:\s+(?:be|been|being|not|never|always|still|now|[a-z]+ly)){0,3}\s+"
_REPORTED_AND_ITS_VERB_PATTERN = (
    rf"{_REPORTED_NOUN_PATTERN}s?{_VERB_OPENING_PATTERN}(?:"
    rf"(?:{_SINGULAR_AUXILIARY_PATTERN}|{_PLURAL_AUXILIARY_PATTERN}){_REPORTED_ADVERBS_PATTERN}{_WORD_ABOUT_CODE_PATTERN}"
    rf"|(?:(?<=s\s){_VERB_ABOUT_CODE_PATTERN}|{_VERB_ABOUT_CODE_PATTERN}e?s){_VERB_END_PATTERN})"
)
_NOUN_WITH_ITS_VERB_PATTERN = (
    rf"(?:\s+|[_-]){_LEADING_NOUNS_PATTERN}(?:{_NOUN_AND_ITS_VERB_PATTERN}|{_REPORTED_AND_ITS_VERB_PATTERN})"
)
_INSTRUCTION_WORD_PATTERN = (
    r"(?:please|slow|retry|try|wait|reduce|pause|stop|lower|limit|cut|throttle|decrease|increase|upgrade|spread"
    r"|back\s+off)\b"
)
_AMOUNT_OR_TIME_PATTERN = (
    rf"{_APPROXIMATION_PATTERN}(?:{_STATED_TIME_PATTERN}"
    rf"|half\b(?!\s+(?:of\s+)?(?:our|the)\b)|an?\s+(?:factor|quarter|half)\b"
    rf"|a\s+third\b(?![\s-]+party)|a\s+few\s+{_PERIOD_PATTERN})"
)
_WAY_OF_SENDING_PATTERN = (
    rf"[a-z]+ing(?:{_END_OF_STATEMENT_PATTERN}|\s+(?:\d|(?:{_DETERMINER_PATTERN}|again|all|and|at|each|every|for|from|in"
    r"|it|less|more|on|or|so|them|to|too|with|without|your|[a-z]+ly)\b))"
)
_SENT_BY_A_NAMED_SENDER_PATTERN = (
    rf"(?<=requests)\s+(?:(?:is|was|has|gets?|got){_NEGATION_PATTERN}|{_PLURAL_AUXILIARY_PATTERN})"
    r"(?:\s+(?:be|been|being|not|also|still|now|often|[a-z]+ly)){0,3}"
    r"\s+(?:sent|made|issued|fired|triggered|generated|caused|produced|started|submitted)"
    rf"(?:\s+(?!{_INSTRUCTION_WORD_PATTERN})[\w'\u2019./-]*\w){{0,6}}?\s+by\s+"
    rf"(?!{_AMOUNT_OR_TIME_PATTERN}|{_WAY_OF_SENDING_PATTERN})\w"
)
# why: a sentence about a limit goes on behind the wording, either with a noun for code and its verb (the quota exceeded
# why: branch is untested) or with a passive that names who sent the requests; a message that states a limit does not.
_SENTENCE_ABOUT_A_LIMIT_RE = re.compile(
    rf"(?i:{_FURTHER_LIMIT_WORDS_PATTERN}(?:{_NOUN_WITH_ITS_VERB_PATTERN}|{_SENT_BY_A_NAMED_SENDER_PATTERN}))"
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


def only_mentions_a_limit(statement: str, wording: re.Match[str]) -> bool:
    lead_in = statement[: wording.start()]
    # why: "separate limit" and "corporate limit" hold the letters of a rate limit without naming one.
    if lead_in.endswith(_PATH_SEPARATORS) or (wording.group().startswith("rate") and re.search(r"[a-z]$", lead_in)):
        return True
    is_longer_name = _NAME_TAIL_RE.match(statement, wording.end()) is None
    is_sentence = _SENTENCE_ABOUT_A_LIMIT_RE.match(statement, wording.end()) is not None
    return is_longer_name or is_sentence or has_words_of_a_mention(lead_in)


def is_copied_line(line: str) -> bool:
    return _COPIED_LINE_RE.match(line) is not None


# why: a payload behind a mention, a diff mark or a piece of code is data that a test or a log line prints.
def introduces_printed_data(label: str) -> bool:
    is_code = _CODE_BEFORE_PAYLOAD_RE.search(label) is not None
    return is_code or is_copied_line(label) or has_words_of_a_mention(label)
