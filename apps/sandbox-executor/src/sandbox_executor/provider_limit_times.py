from __future__ import annotations

DETERMINER = r"(?:an?|the|this|that|its|our)"
NEGATION = r"(?:n['\u2019]?t)?"
MODAL = rf"(?:(?:can|could|will|would|should|might|must|ca|wo){NEGATION}|may|cannot)"
AUXILIARY = rf"(?:(?:are|did|do|does|had|has|have|is|was|were){NEGATION}|{MODAL})"
FUNCTION_WORD = (
    rf"(?:(?:{DETERMINER}|{AUXILIARY}|after|and|as|at|be"
    r"|because|been|before|but|by|due|during|each|every|for|from|if|in|into|it|my|no|not|of|on|once|or|over|per|please"
    r"|since|so|than|their|then|these|they|those|to|until|via|we|when|which|while|with|within|without|your?)(?![\w-]))"
)
END_OF_STATEMENT = r"\s*(?:$|[^\w\s'\u2019-]|-(?!\w))"
NUMBER = r"\d++(?:[.,:]\d++)*+"
_WEEKDAY = r"(?:mon|tues?|wed(?:nes)?|thu(?:rs?)?|fri|sat(?:ur)?|sun)(?:days?)?"
_MONTH = r"(?:jan|feb|mar|apr|may|june?|july?|aug|sept?|oct|nov|dec)(?:r?uary|ch|il|ust|ember|ober)?\b"
_DATE = rf"(?:\d{{4}}-\d\d-\d\d(?!\d)|{_MONTH}\.?\s+\d|\d{{1,2}}(?:st|nd|rd|th)?\s+{_MONTH})"
# why: a digit may follow a unit at once, as in 28m42s.
PERIOD = r"(?:ms|[smhdw]|(?:(?:milli)?second|sec|min(?:ute)?|hr|hour|day|week|month|year)s?)(?:\b|(?=\d))"
_CLOCK_OR_DATE = (
    rf"(?:{NUMBER}\s*(?:{PERIOD}|(?:[ap]\.?m"
    rf"|utc|gmt|today|tomorrow|tonight|o['\u2019]?clock)\b)|\d{{1,2}}:\d\d|{_DATE}|(?:noon|midnight|today|tomorrow"
    rf"|tonight|{_WEEKDAY})\b(?!['\u2019])|(?:the\s+)?next\s+(?:\d|{PERIOD}|(?:reset|window|morning|{_WEEKDAY})\b))"
)
_TIME_LEAD = (
    r"(?:~\s*|(?:about|almost|another|approx\.|around|exactly|fewer|just|less|local|nearly|over|some|the|under|utc|gmt"
    r"|pacific|at\s+(?:least|most)|(?:more|no\s+(?:later|more)|later)(?=\s+than)|than|up\s+to|approx|[a-z]+ly)\s+){0,5}"
)
STATED_TIME = (
    rf"(?:{_TIME_LEAD}(?:{_CLOCK_OR_DATE}|{NUMBER}(?:{END_OF_STATEMENT}"
    rf"|\s*(?:x|times|percent|per|requests?|tokens?)\b))|(?:the\s+)?end(?:\s+of\b|{END_OF_STATEMENT}))"
)
TIME_WORD = r"(?:after|at|before|by|for|in|on|till|through|until|within)"
# why: "the second step" and "the month view" name a thing and no time, so no noun may follow the word for a period.
NO_NOUN_BEHIND = rf"(?!-?\w|\s+(?!{FUNCTION_WORD}|(?:re(?:try|maining)|try|unless|utc|wait|[a-z]+ly)\b)[a-z])"
SPAN = (
    rf"(?:{PERIOD}|(?:cool-?down"
    rf"|cycle|(?<=billing\s)date|(?<=reset\s)date|moment|morning|night|period|reset|while|window)\b){NO_NOUN_BEHIND}"
)
_COUNT = (
    r"(?:(?:\d+|an?|another|brief|couple|few|half|last|more|next|of"
    r"|other|past|several|short|this|one|two|three|four|five|six|seven|eight|nine|ten|twelve|[a-z]+t(?:een|y))[\s-]+)"
)
# why: a bare "last week" is history, and a limit that a message states ends in the future.
WHEN = (
    rf"(?:(?:{TIME_WORD}\s+|(?!(?:the\s+)?(?:last|past)\s)){_TIME_LEAD}(?:{_CLOCK_OR_DATE}"
    rf"|{_COUNT}{{1,4}}{SPAN}|\d{{1,2}}(?:st|nd|rd|th)\b{NO_NOUN_BEHIND})|{TIME_WORD}\s+(?:(?:its"
    r"|the|this|your)\s+(?!second))?(?:(?:end|first|rest|start|top)\s+of\s+(?:[a-z]+\s+){1,3}|(?:(?:billing"
    rf"|current|limit|next|quota|rate|reset|rolling|session|usage|(?:dai|hour|month|week)ly)\s+){{0,3}}){SPAN}"
    rf"|{TIME_WORD}\s+(?:{_TIME_LEAD}{NUMBER}{END_OF_STATEMENT}|(?!may){_MONTH})|until\s+further\s+notice\b|(?:once"
    r"|till|until|when)\s+(?:(?:[a-z]+\s+){0,3}?(?:block|cool-?down|cycle|hour|day|it|limit|month|period|quota|week"
    r"|window)s?\s+(?:(?:has|have|is|will)\s+)?(?:elapse|end|expire|over|pass|refill|renew|reset)(?:e?[ds])?\b|you\b))"
)
SOON_OR_WHEN = rf"(?:(?:soon|shortly)\b|{WHEN})"
