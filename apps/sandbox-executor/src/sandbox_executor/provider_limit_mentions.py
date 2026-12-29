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
# why: a short quote names a file, a sender or a time, and a long one holds a text that somebody else wrote.
_SHORT_QUOTE_RE = re.compile(r"""(?<!\w)(["'`])([^\s"'`]+(?: [^\s"'`]+){0,4})\1(?!\w)""")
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
    r"|exception))?(?![\w/\\-]|\.\w|[:;,)\]]*\s+#\s(?!\s*\d))(?!\s+(?:(?:error|exceeded|hit|reached)\s+)?(?:tests?(?:\b"
    r"|_)|(?:handling|handler|parser|parsing|checks?|rules?|detection|(?:response\s+)?headers?|patterns?|classifier"
    r"|logic|wording|sentence|text)\b|messages?\b(?!\s*:)|wait(?:s|ing)?\b(?!\s+(?:time\b|until\b|for\b|and\b"
    r"|an?\b|\d))|(?:is|are|was|were)\s+(?:not|never|the|an?|what|missing|wrong|(?!exceed|reach|exhaust)[a-z]+ed)\b))"
)
_MESSAGE_NOUN = r"(?:error|exception|response|backoff|fallback|retr(?:y|ie(?=s))|event|counter)"
_CODE_NOUN = (
    r"(?:path|case|scenario|behaviou?r|flow|function|method|module|clause|guard|callback|loop|helper|hook|wrapper"
    r"|branch|class|line|statement|step|variable|constant|flag|argument|parameter|middleware|decorator|implementation"
    r"|feature|handler|functionality|config(?:uration)?|component|job|script|worker)"
)
_NOUN_FOLLOWS = (
    rf"(?=[\s_-]+(?!jobs\b)(?:{_MESSAGE_NOUN}|{_CODE_NOUN}|alert|block|code|condition|failure|handling|header|logic"
    r"|metric|state|status|telemetry|warning)(?:e?s)?(?![^\W_]))"
)
# why: "and" also opens a clause about the stop, as in "and 450 steps were skipped", so a loose word needs a noun there.
_FURTHER_LIMIT_WORDS = (
    r"(?:ed|s|ing)?(?:(?:[\s_:-]+(?:too\s+many|requests?|quota|rate|usage|limit(?:s|ed)?|insufficient"
    r"|exceeded|reached|exhausted|hit|http\s+[45]\d\d)|(?:\s*/\s*|\s+(?:and|or|and/or)\s+)(?:(?:rate|usage|request"
    r"|session|daily|weekly|spend(?:ing)?|billing(?:\s+hard)?)[\s_-]limit(?:s|ed|ing)?|quota[\s_](?:exceeded|exhausted"
    r"|limit)|insufficient[\s_-]quota|(?:quota|too\s+many\s+requests|exceeded|exhausted|hit|reached|rate|usage"
    rf"|spend(?:ing)?|(?:session|daily|weekly)(?!\s+(?:job|metric|script|state|step|telemetry|worker))){_NOUN_FOLLOWS}"
    r"|(?:http\s+|(?<=\d\d\d\sand\s)|(?<=\d\d\d\sor\s)|(?<=\d\d\d/))[45](?:\d\d|xx)(?!\s+(?:jobs|requests?)\b))"
    r"|(?:[\s_:-]+|\s*/\s*|\s+(?:and|or|and/or)\s+)(?:http|429|50[1-4]|[45](?:xx|\d\d(?!\s+(?:case|class|component"
    rf"|flow|function|job|line|method|module|scenario|script|statement|step|worker)e?s\b))){_NOUN_FOLLOWS})(?![^\W_]))*"
)
_DETERMINER = r"(?:an?|the|this|that|its|our)"
_ASIDE = r"\s*\((?:[^()\n]|\(\)){1,120}\)"
_INSERTS = (
    r"(?:\s+(?:(?:raised|returned|thrown)\s+by|at|during"
    rf"|each|every|for|from|in(?:side)?|of|on|per|through|to|via|with(?:in|out)?)(?:\s+{_DETERMINER})?+(?:\s+(?!(?:ends"
    rf"|expires|lasts|please|resets|you)\b)[\w./:-]*\w(?:\(\))?){{0,3}}?(?=\s)|{_ASIDE}){{1,3}}?"
)
_PASSIVE_LEAD = r"(?:\s+(?:be|been|being|not|never|always|also|still|now|often|[a-z]+ly)){0,3}\s+"
_ADVERB = r"\s+(?:(?:never|always|still|also|now|often|sometimes|only|just|then|[a-z]+ly)\s+)?"
_NEGATION = r"(?:n['\u2019]?t)?"
_MODAL = rf"(?:(?:can|could|will|would|should|might|must|ca|wo){_NEGATION}|may|cannot)"
_AUXILIARY = rf"(?:(?:are|did|do|does|had|has|have|is|was|were){_NEGATION}|{_MODAL})"
_FUNCTION_WORD = (
    rf"(?:(?:{_DETERMINER}|{_AUXILIARY}|after|and|as|at|be"
    r"|because|been|before|but|by|due|during|each|every|for|from|if|in|into|it|my|no|not|of|on|once|or|over|per|please"
    r"|since|so|than|their|then|these|they|those|to|until|via|we|when|which|while|with|within|without|your?)(?![\w-]))"
)
_WORDS_BEFORE_A_NOUN = rf"(?:(?!{_FUNCTION_WORD}|payment\b)(?-i:[a-z]+)[\s_-]+){{0,3}}?"
_VERB_THAT_IS_NO_NOUN = (
    r"(?:appear|assume|become|come|corrupt|depend|disappear|expect|fail|go"
    r"|happen|hide|ignore|keep|lack|lose|occur|overwrite|prevent|propagate|raise|seem|swallow|terminate|throw|vanish)"
)
_VERB = (
    rf"(?:{_VERB_THAT_IS_NO_NOUN}|abort|block|break|bubble|bypass|call|cancel|catch|cause|change|crash"
    r"|create|delay|delete|disable|drop|end|enter|escape|exit|fall|fire|flood|force|get|give|handle|hang|interrupt|kill"
    r"|lead|leak|leave|let|log|look|make|mask|match|miss|need|open|pass|poison|print|produce|reach|remain|remove|reset"
    r"|return|run|send|set|show|skip|slip|spam|stall|start|stay|stop|surface|take|trigger|turn|use|wake|work|write)"
)
_WORD_ABOUT_CODE = (
    r"(?:(?:un)?(?:caught|checked|covered|documented|handled|tested"
    r"|used)|broken|buggy|discarded|dropped|flaky|hard-?coded|hidden|ignored|in(?:complete|correct)|leaked|logged"
    r"|lost|masked|mishandled|missing|overwritten|refactored|skipped|suppressed|swallowed|thrown|unreachable|wrong)\b"
)
_THIRD_PERSON_VERB = (
    r"(?!(?:its|(?:attempt|day|detail|hour|limit|minute|model|request|second|time|token)s)\b)[a-z]+(?<![aisu])s"
)
_END_OF_STATEMENT = r"\s*(?:$|[^\w\s'\u2019-]|-(?!\w))"
_NUMBER = r"\d++(?:[.,:]\d++)*+"
_WEEKDAY = r"(?:mon|tues?|wed(?:nes)?|thu(?:rs?)?|fri|sat(?:ur)?|sun)(?:days?)?"
_MONTH = r"(?:jan|feb|mar|apr|may|june?|july?|aug|sept?|oct|nov|dec)(?:r?uary|ch|il|ust|ember|ober)?\b"
_DATE = rf"(?:\d{{4}}-\d\d-\d\d(?!\d)|{_MONTH}\.?\s+\d|\d{{1,2}}(?:st|nd|rd|th)?\s+{_MONTH})"
# why: a digit may follow a unit at once, as in 28m42s.
_PERIOD = r"(?:ms|[smhdw]|(?:(?:milli)?second|sec|min(?:ute)?|hr|hour|day|week|month|year)s?)(?:\b|(?=\d))"
_CLOCK_OR_DATE = (
    rf"(?:{_NUMBER}\s*(?:{_PERIOD}|(?:[ap]\.?m"
    rf"|utc|gmt|today|tomorrow|tonight|o['\u2019]?clock)\b)|\d{{1,2}}:\d\d|{_DATE}|(?:noon|midnight|today|tomorrow"
    rf"|tonight|{_WEEKDAY})\b(?!['\u2019])|(?:the\s+)?next\s+(?:\d|{_PERIOD}|(?:reset|window|morning|{_WEEKDAY})\b))"
)
_TIME_LEAD = (
    r"(?:~\s*|(?:about|almost|another|approx\.|around|exactly|fewer|just|less|local|nearly|over|some|the|under|utc|gmt"
    r"|pacific|at\s+(?:least|most)|(?:more|no\s+(?:later|more)|later)(?=\s+than)|than|up\s+to|approx|[a-z]+ly)\s+){0,5}"
)
_STATED_TIME = (
    rf"(?:{_TIME_LEAD}(?:{_CLOCK_OR_DATE}|{_NUMBER}(?:{_END_OF_STATEMENT}"
    rf"|\s*(?:x|times|percent|per|requests?|tokens?)\b))|(?:the\s+)?end(?:\s+of\b|{_END_OF_STATEMENT}))"
)
_TIME_WORD = r"(?:after|at|before|by|for|in|on|till|through|until|within)"
# why: "the second step" and "the month view" name a thing and no time, so no noun may follow the word for a period.
_NO_NOUN_BEHIND = rf"(?!-?\w|\s+(?!{_FUNCTION_WORD}|(?:re(?:try|maining)|try|unless|utc|wait|[a-z]+ly)\b)[a-z])"
_SPAN = (
    rf"(?:{_PERIOD}|(?:cool-?down"
    rf"|cycle|(?<=billing\s)date|(?<=reset\s)date|moment|morning|night|period|reset|while|window)\b){_NO_NOUN_BEHIND}"
)
_COUNT = (
    r"(?:(?:\d+|an?|another|brief|couple|few|half|last|more|next|of"
    r"|other|past|several|short|this|one|two|three|four|five|six|seven|eight|nine|ten|twelve|[a-z]+t(?:een|y))[\s-]+)"
)
# why: a bare "last week" is history, and a limit that a message states ends in the future.
_WHEN = (
    rf"(?:(?:{_TIME_WORD}\s+|(?!(?:the\s+)?(?:last|past)\s)){_TIME_LEAD}(?:{_CLOCK_OR_DATE}"
    rf"|{_COUNT}{{1,4}}{_SPAN}|\d{{1,2}}(?:st|nd|rd|th)\b{_NO_NOUN_BEHIND})|{_TIME_WORD}\s+(?:(?:its"
    r"|the|this|your)\s+(?!second))?(?:(?:end|first|rest|start|top)\s+of\s+(?:[a-z]+\s+){1,3}|(?:(?:billing"
    rf"|current|limit|next|quota|rate|reset|rolling|session|usage|(?:dai|hour|month|week)ly)\s+){{0,3}}){_SPAN}"
    rf"|{_TIME_WORD}\s+(?:{_TIME_LEAD}{_NUMBER}{_END_OF_STATEMENT}|(?!may){_MONTH})|until\s+further\s+notice\b|(?:once"
    r"|till|until|when)\s+(?:(?:[a-z]+\s+){0,3}?(?:block|cool-?down|cycle|hour|day|it|limit|month|period|quota|week"
    r"|window)s?\s+(?:(?:has|have|is|will)\s+)?(?:elapse|end|expire|over|pass|refill|renew|reset)(?:e?[ds])?\b|you\b))"
)
_SOON_OR_WHEN = rf"(?:(?:soon|shortly)\b|{_WHEN})"
_OUR_CODE = (
    rf"(?:[\w/.-]+(?:\(\)|\.(?:go|py|r[bs]|sh|[jt]sx?)\b)|(?:(?!case){_CODE_NOUN}|build|cache|caller|ci|client|code"
    r"|constructor|fake|mock|parser|pipeline|poller|restart|runner|startup|stub|suite|test)e?s?\b)"
)
# why: a provider names no file, helper or test of ours, so a time or an event beside one is about our code.
_BESIDE_OUR_CODE = (
    rf"(?:[\w:,]*[\w,]\s+){{0,8}}?(?:{_WORD_ABOUT_CODE}|(?:after|at|but|by|during|from|in(?:side)?|on|until|when|while"
    r"|within)\s+(?:(?!(?:and|at|before|for|if|in|on|or|please|so|to|try|until|when|your)\b)[a-z]+\s+){0,4}?(?:(?:"
    rf"each|every|a\s+(?:failed|new|successful))\s+(?:attempt|call|failure|request|retry|run|success)\b|{_OUR_CODE}))"
)
# why: a verb is part of the sentence only in running text: a capital opens an instruction, a colon makes a label.
_IN_RUNNING_TEXT = r"(?-i:(?=[a-z]))"
_VERB_END = r"(?![\w'\u2019-]|\s*[:=])"
_RESET_CONTINUATION = (
    rf"(?:(?:\s+{_TIME_WORD})?{_END_OF_STATEMENT}|\s+(?:(?:again|automatically"
    rf"|later|soon|shortly|daily|hourly|weekly|monthly)\b|(?:(?:each|every)\s+)?{_WHEN}|(?:each|every)\s+{_SPAN}))"
)
_STATED_RESET = rf"(?:resets?|expires?|lasts?){_RESET_CONTINUATION}"
# why: a long quote is cut out before a line is judged, so a statement may end behind the verb.
_STATED_VALUE = (
    r"(?:is|are|was|were)(?:\s+(?:[a-z\d]+_\w|(?:(?=[a-z-]*\d)[\w.,-]*\w|(?:[a-z]+-)*(?:limit|quota"
    r"|rate|request|resource)s?-[a-z-]*[a-z]|(?-i:(?:[A-Z][a-z]+){2,}(?<!Error)(?<!Errors)(?<!Exception)(?<!Exceptions)"
    rf"|[A-Z][a-z]+Limit\w*))(?=\s*(?:$|[^\w\s])))|\s*(?:$|[.,;:!?]))|{_AUXILIARY}\s+(?:re)?try\b"
)
_STRUCK_LIMIT = (
    rf"(?![a-z]+no?['\u2019]?t\b){_AUXILIARY}\s+(?:be(?:en)?\s+)?(?:exceed|exhaust|reach)\w*(?:{_END_OF_STATEMENT}"
    r"|\s+(?:\d|(?:again|at|by|for|in|on|per|please|until|your|today|(?:[a-z]+\s+){0,2}(?:limit|quota))\b))"
)
_COURSE_ADVERBS = r"(?:\s+(?:be|been|being|just|now|still|[a-z]+ly)){0,3}"
_PRESENT_COURSE = (
    rf"(?:(?:is|are|do|does){_NEGATION}|{_MODAL}|stays?|remains?)(?:\s+not(?=(?:\s+[a-z]+){{1,5}}\s+(?:before"
    rf"|until)\b))?{_COURSE_ADVERBS}(?:\s+(?:about|due|expected|going|scheduled|set|supposed)\s+to{_COURSE_ADVERBS})?"
)
_END = r"(?:reset|expired?|last|end|lift(?:ed)?|clear|finish|over)"
_IN_FORCE = (
    rf"(?:{_PRESENT_COURSE}(?:\s+(?:remain|stay))?|(?:has|have)\s+been{_COURSE_ADVERBS})\s+(?:active"
    r"|enforced|extended(?:\s+to)?|imposed|valid|in\s+(?:effect|force|place))"
)
# why: a second clause behind "and" or "but" tells what our code did with the message.
_ARRIVAL_CONTINUATION = (
    r"(?!(?:[^.;:!?]|\.(?=\w))*?\b(?:but\s+(?!(?:can|may|please|re?try|should|will|your?)\b)|and\s+(?:(?:are|has|have"
    r"|is|never|not|then|was|we|were)\b|(?:(?:an?|its|our|the)\s+)?(?!(?:access|account|limit|quota|requests?)\b)[a-z]+"
    rf"\s+[a-z]+(?:ed|(?<!s)s)\b|[a-z]+ed(?:{_END_OF_STATEMENT}|\s+(?:again|as|by|in|on|to|twice)\b))))(?:\s+[a-z]+ly)?"
    rf"(?:{_END_OF_STATEMENT}|\s+(?:{_WHEN}|again\b|\d+\s+times\b|(?:after|and|at|because|but|by|due\s+to|for|from"
    r"|since|via|when|while|with)\s|(?:during|in|on)\s+(?:(?:the\s+(?:current|last|past|same)|this|your)\b|[a-z]+://)))"
)
_IN_FORCE_NOW = rf"{_IN_FORCE}(?:{_END_OF_STATEMENT}|\s+and\s+(?:will\s+)?(?:end|expire|reset)s?\b)"
_STATED_CODE = (
    rf"(?:is|was)\s+\d{{3,}}\b(?!\s+lines)|(?:{_AUXILIARY}{_COURSE_ADVERBS}\s+(?:detected|encountered|included|occurred"
    rf"|raised|received|reported|returned|sent|set(?:\s+to\s+\d+)?)|appears|comes|occurs|persists|remains)"
    rf"{_ARRIVAL_CONTINUATION}|(?:applies\s+to|denotes|indicates|means|says|signals|stands\s+for)\s+"
    r"(?!(?:no|some)thing\b)\w"
)
# why: behind an auxiliary these say when the limit ends or that it has struck, which a message states about itself.
_STATED_BY_A_MESSAGE = (
    rf"ends?\s+{_SOON_OR_WHEN}|[a-z]+\s+(?:(?:per|until)\b"
    rf"|(?:at|in|on|after|for|within)\s+{_STATED_TIME}|{_NUMBER}\s*(?:{_PERIOD}|(?:[ap]\.?m|per)\b))"
    rf"|(?:{_PRESENT_COURSE}\s+(?:{_END}|remain|stay|continue|persist|retr(?:y|ied|yable)|tried|allowed|attempted"
    rf"|available|permitted|possible|resumed?|scheduled|start(?:ed)?)(?:\s+again)?|{_IN_FORCE})\s+{_WHEN}|(?:(?:will"
    rf"|wo){_NEGATION}{_COURSE_ADVERBS}|{_PRESENT_COURSE}(?<=\sto))\s+{_END}{_RESET_CONTINUATION}|(?:is|are|was|were"
    rf"|has|have|had){_COURSE_ADVERBS}\s+(?:occurred|received)\b{_ARRIVAL_CONTINUATION}|{_IN_FORCE_NOW}"
)
# why: a block is the limit itself, so it can be removed or set, while a retry or a counter is removed from our code.
_STATED_BY_A_BLOCK = (
    rf"{_STATED_BY_A_MESSAGE}|{_PRESENT_COURSE}\s+(?:cleared|dropped|released|removed|revoked|waived)\s+{_SOON_OR_WHEN}"
    rf"|(?:{_PRESENT_COURSE}|(?:(?:has|have)\s+been|was|were){_COURSE_ADVERBS})\s+(?:activated|applied|kept|placed|set"
    rf"|triggered)\s+{_WHEN}"
)
_STATEMENT_OF_A_LIMIT_RES = {
    noun: re.compile(rf"(?i:{_STATED_VALUE}|(?!{_BESIDE_OUR_CODE})(?:{_STATED_RESET}|{_STRUCK_LIMIT}|{stated}))")
    for noun, stated in (("code", _STATED_CODE), ("message", _STATED_BY_A_MESSAGE), ("block", _STATED_BY_A_BLOCK))
}
# why: behind a status number or the word error the code is the provider's own, so only a word about code decides there.
_SINGULAR_CODE = r"(?<!\b[45]\d\d[\s_-])(?<!\d\d\d\sstatus\s)(?<!error[\s_-])(?<!response[\s_-])(?P<code>code)"
# why: a bare participle such as "disabled" may state the limit, and so may "received" behind the noun for a message.
_PAST = (
    r"(?:(?!(?:activated|applied|blocked|closed|denied|detected|disabled|encountered|enforced|exceeded|exhausted"
    r"|expired|imposed|limited|occurred|paused|reached|rejected|suspended|throttled|triggered)\b)[a-z]+(?<!e)ed"
    r"|became|broke|came|caught|fell|gave|got|hid|kept|left|lost|made|put|ran|sent|shut|threw|took|went|woke|wrote)"
)
_PAST_OF_A_MESSAGE = (
    rf"(?:crashed|leaked|ran|vanished|(?:reached|(?!re(?:ceived|ported|turned)\b){_PAST})(?=\s+(?:{_OUR_CODE}"
    rf"|{_WORD_ABOUT_CODE}|(?:{_DETERMINER}|all|each|every|no|\d+)\s+(?!(?:[a-z]+\s+){{0,3}}?(?:access"
    rf"|accounts?|cap|last|limits?|maximum|quota|requests?|threshold|times?|{_PERIOD}){_NO_NOUN_BEHIND})[a-z])))"
)
_NOUN_AND_ITS_VERB = "|".join(
    rf"{noun}(?:{_INSERTS}{_ADVERB}{_IN_RUNNING_TEXT}(?=(?:{_AUXILIARY}|{past}|{_VERB_THAT_IS_NO_NOUN}"
    rf"(?:e?s)?){_VERB_END})|(?:{_ASIDE})?{_ADVERB}{_IN_RUNNING_TEXT}(?=(?:{_AUXILIARY}|{past}|{verb}){_VERB_END}))"
    for noun, past, verb in (
        (_CODE_NOUN, _PAST, _THIRD_PERSON_VERB),
        (f"{_CODE_NOUN}e?s", _PAST, _VERB),
        (_SINGULAR_CODE, _PAST_OF_A_MESSAGE, _THIRD_PERSON_VERB),
        (rf"(?:(?P<message>{_MESSAGE_NOUN})|(?P<block>block|condition))", _PAST_OF_A_MESSAGE, f"{_VERB}e?s"),
        (rf"(?:(?P<messages>{_MESSAGE_NOUN}s)|(?P<blocks>blocks|conditions))", _PAST_OF_A_MESSAGE, _VERB),
    )
)
# why: a provider reports a failure or a state of the limit itself, so behind these only a word about code decides.
_REPORTED_AND_ITS_VERB = (
    rf"(?:failure|state|code)s?(?:{_INSERTS})??{_ADVERB}{_IN_RUNNING_TEXT}(?:{_PAST_OF_A_MESSAGE}\b"
    r"|(?:(?<=s\s)|(?=[a-z]+s\b))(?:abort|break|bubble|corrupt|crash|disappear"
    rf"|drop|escape|hide|ignore|kill|leak|lose|mask|overwrite|poison|propagate|skip|swallow|vanish)(?:e?s)?{_VERB_END})"
)
# why: a provider says of its own things that they are used up, dropped or missing, so those are no nouns for code.
_ANY_NOUN_AND_A_WORD_ABOUT_CODE = (
    rf"(?!{_FUNCTION_WORD}|(?:access|account|allowance|balance|billing|block|budget|call|condition|connect(?:ion)?"
    r"|credential|credit|exceeded|exhausted|hit|key|limit|message|output|period|plan|prompt|quota|reached|request"
    rf"|packet|session|subscription|token|traffic|turn|usage|window)s?\b)[a-z][\w-]{{0,80}}(?![\w-])(?:{_INSERTS})??\s+"
    rf"{_IN_RUNNING_TEXT}{_AUXILIARY}{_PASSIVE_LEAD}(?!used\b){_WORD_ABOUT_CODE}(?!\s+un?til\b)"
)
_SENT_BY_A_NAMED_SENDER = (
    rf"(?<=requests)(?:{_INSERTS}|\s+an?\s+[a-z]+)??\s+(?:gets?|got|{_AUXILIARY}){_PASSIVE_LEAD}"
    r"(?:sent|made|issued|fired|triggered|generated|caused|produced|started|submitted)(?:\s+(?!(?:please|slow|retry"
    r"|try|wait|reduce|pause|stop|lower|limit|cut|throttle|decrease|increase|upgrade|spread|back\s+off)\b)"
    rf"[\w'\u2019./-]*\w){{0,6}}?\s+by\s+(?!{_STATED_TIME}|half\b(?!\s+(?:of\s+)?(?:our|the)\b)"
    rf"|an?\s+(?:factor|quarter|half)\b|a\s+third\b(?![\s-]+party)|a\s+few\s+{_PERIOD}"
    rf"|[a-z]+ing(?:{_END_OF_STATEMENT}|\s+(?:\d|{_FUNCTION_WORD}|(?:again|all|less|more|them|too|[a-z]+ly)\b)))\w"
)
# why: a sentence about a limit names our code or who sent the requests; a block on a client is the provider's own.
_SENTENCE_ABOUT_A_LIMIT_RE = re.compile(
    rf"(?i:{_FURTHER_LIMIT_WORDS}(?:(?:(?:{_ASIDE})?\s+|[_-]){_WORDS_BEFORE_A_NOUN}(?:(?:(?:backoff|fallback)s?"
    rf"(?:{_ASIDE})?(?=\s+(?:(?:for|of)\s+(?:[a-z]+\s+){{0,4}}?{_OUR_CODE}|{_BESIDE_OUR_CODE}))|(?:error|block"
    rf"|condition)s?(?:{_ASIDE})?(?=\s+(?!on\b){_BESIDE_OUR_CODE})){_INSERTS}{_ADVERB}{_IN_FORCE_NOW}|(?:response|event"
    rf"|exception|counter|retry|retries)s?(?:{_INSERTS})??{_ADVERB}{_IN_FORCE}{_END_OF_STATEMENT}(?!\W*{_STATED_RESET})"
    rf"|{_NOUN_AND_ITS_VERB}|{_REPORTED_AND_ITS_VERB}|{_ANY_NOUN_AND_A_WORD_ABOUT_CODE})|{_SENT_BY_A_NAMED_SENDER}))"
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
    if opens_like_a_provider_message(opening):
        words = _ERROR_LABEL_RE.sub(_without_failed_work, labels + colon) + opening
    attached = _ATTACHED_NAME_RE.search(words)
    if attached and not all(map(_ATTACHED_WORD_RE.fullmatch, re.findall(r"[^\W_]+", attached.group().lower()))):
        return True
    return _MENTION_RE.search(words) is not None


def _goes_on_as_a_sentence(words: str, wording_end: int) -> bool:
    sentence = _SENTENCE_ABOUT_A_LIMIT_RE.match(words, wording_end)
    if sentence is None or sentence.lastgroup is None:
        return sentence is not None
    return _STATEMENT_OF_A_LIMIT_RES[sentence.lastgroup.removesuffix("s")].match(words, sentence.end()) is None


def only_mentions_a_limit(statement: str, wording: re.Match[str]) -> bool:
    lead_in = wording.string[: wording.start()]
    # why: "separate limit" and "corporate limit" hold the letters of a rate limit without naming one.
    if lead_in.endswith(("/", "\\", ".")) or (wording.group().startswith("rate") and re.search(r"[a-z]$", lead_in)):
        return True
    if _NAME_TAIL_RE.match(wording.string, wording.end()) is None or has_words_of_a_mention(lead_in):
        return True
    words = strip_quoted_spans(_SHORT_QUOTE_RE.sub(r" \2 ", statement), keep_length=True)
    return _goes_on_as_a_sentence(words, wording.end())


def is_copied_line(line: str) -> bool:
    return _COPIED_LINE_RE.match(line) is not None


# why: a payload behind a mention, a diff mark or a piece of code is data that a test or a log line prints.
def introduces_printed_data(label: str) -> bool:
    is_code = _CODE_BEFORE_PAYLOAD_RE.search(label) is not None
    return is_code or is_copied_line(label) or has_words_of_a_mention(label)
