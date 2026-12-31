from __future__ import annotations

import functools
import posixpath
import re
import shlex
from bisect import bisect_left
from collections.abc import Sequence

from sandbox_executor import review_full_suite_command as _suite
from sandbox_executor.redaction import REDACTION_MARKER, _is_secret_flag, is_secret_env_name, redact_text
from sandbox_executor.review_command_words import program_index
from sandbox_executor.review_scoped_guard import REMOVED_GUARD, _removes_guard
from sandbox_executor.review_test_selection import SELECTION_FLAGS, narrows_tests

COMMAND_KEYS = ("command", "cmd", "CommandLine", "command_line")
# why: a long text is masked in small steps and read after each, so its split texts and judged commands are remembered.
_REMEMBERED_TEXTS, _REMEMBERED_COMMANDS = 16, 4096
_MAX_NESTED_EVALS = 10
QUOTED = r"""(?:'[^']*'|"(?:\\.|[^"\\])*"|\\"(?:(?!\\").)*\\")"""
# why: quotes, operators and the signs of a comment or a substitution stay readable, so masking moves no word border.
_MASKABLE = re.compile(r"""[^\s;&|()<>'"\\#$`]+""")
# why: the flag after a flag (`--auth-token --dry-run`) is not its value.
_KEY = re.compile(r"""(?<![\w-])([\w-]++)["']?(?:([ \t]*:[ \t]*|=)|[ \t]++(?!--?[\w-]+(?:\s|$)))""")
_VALUE_START = re.compile(rf"""\(?\\?["']*({_MASKABLE.pattern})""")
# why: the number of parts is limited, because in a text full of keys each value would else be read to the end.
_WHOLE_VALUE = re.compile(rf"""(?s)\((?:{QUOTED}|[^()'"])*\)|(?:{QUOTED}|\\.|[^\s;&|()<>'"\\]+){{1,16}}+""")
# why: the start of a value as the shared sweep reads it, so the sweep can be asked whether it leaves the pair readable.
_SWEPT_VALUE = re.compile(r"""(["']).*?\1|[^&\s'"{}\[\],]{1,256}""")
_JOINED_QUOTE = re.compile(r"""\\?["'](?=[^\s;&|()<>])""")
# why: only the text up to the next quote is surely the value, because in a script given as one quoted word
# why: (`sh -c 'API_KEY='"'"'x'"'"'; make test'`) the commands after the value are joined to it by the same quotes.
_JOINED_VALUE = re.compile(r"""\\?["'](?:\\?["'])*?(["'])[^'";&|\n]*\1""")
# why: the first mask also reads a value behind a line break and behind a scheme name (`Bearer -kx`).
SCHEME = r"""(?:(?<![^\s"'])Bearer|(?i:authorization:|:\s+)(?i:bearer))"""
# why: it only looks ahead, because the word after a key can itself name the next value (`password:`, `Bearer -kx`).
_LATE_VALUE = re.compile(
    rf"""(?=(?:({SCHEME})[ \t]+|(?i:bearer)\s+|(?<![\w-])([\w-]++)["']?[ \t]*(?::[ \t]*\n\s*|=[ \t]+))"""
    r"""[\\"'(]*((?:\\[^\s"']|[^\s;&|()<>'"\\])+))"""
)
_DASHED = re.compile(r"""(?<![\w-])(?=([\w-]++)["']?[ \t]*[:=][ \t]+[\\"'(]*(-(?:["']*(?:\\.|[^\s;&|()<>'"\\]))+))""")
_BEFORE_SCRIPT = re.compile(r"(?:^|[\s/])(?:ba|z)?sh -[A-Za-z]*c[A-Za-z]*$")
# why: an option can hold an assignment of its own (`--env=API_KEY=x`), but a flag in a setting starts a new argument.
_ASSIGNED_NAME = re.compile(r"""(?:^[\w.-]+|(?<=[=,])\w[\w.-]*|(?<=[=,]["'])\w[\w.-]*)(?==)""")
_ASSIGNMENTS = re.compile(r"[\w.-]+=\S*")
_KEY_NAME = re.compile(r"""(?<![\w-])([\w-]++)["']?(?=\s*[:=])""")
_WORD = re.compile(r"[^\W_]{2,}")
# why: the scoped check reads these words or they name a key, so they may come back when the first mask has taken them.
_COMMON_WORD = re.compile(
    "(?i)uvx?|run|tool|env|xargs|timeout|nice|nohup|sudo|python3?|eval|py|(?:py)?tests?|make|task|p?npm|yarn|bun|(?:ba|z)?sh"
    "|unset|holon|scoped|guard|plugins|addopts|bin|usr|venv|api|key|token|password|passwd|pwd|secret|auth|bearer|pat|code"
    "|authorization|credentials?|apikey|access|private|public|session|client|gh|github|db|redacted"
)
Span = tuple[int, int]
# why: a comment line is skipped, because a quote in it (`# 5" wide`) pairs with nothing in the commands after it.
_QUOTE_TOKEN = rf"""(?<!\S)#[^\n]*\n|{QUOTED}|(\\?["'])|\\."""
_PROSE_APOSTROPHE = r"""(?<![^\s"(])[A-Za-z]+'(?!\S*')[A-Za-z]*"""
# why: an apostrophe in a word of prose (`don't`) can be text or an opening quote, so each word is read both ways.
_QUOTE_READINGS = (re.compile(rf"(?s){_QUOTE_TOKEN}"), re.compile(rf"(?s){_PROSE_APOSTROPHE}|{_QUOTE_TOKEN}"))
_HERE_DOCUMENT = re.compile(rf"""(?s)(?<!\S)\#[^\n]*|{QUOTED}|\\.|(?<!<)<<-?[ \t]*(['"]?)([A-Za-z_][\w.-]*+)\1""")
_CLOSING_LINE = re.compile(r"(?m)^[ \t]*([A-Za-z_][\w.-]*)[ \t]*$")


# why: whether a word starts inside a quote of an earlier word cannot be told for sure, so it is read from each state;
# why: a quote is certain only when every reading leaves it open, and a complete quoted text leaves none open.
def opened_quotes(word: str, open_quotes: frozenset[str]) -> tuple[list[tuple[re.Match[str], bool]], frozenset[str]]:
    closings = {quote: re.search(_closing_pattern(quote), word) for quote in open_quotes}
    starts = [0, *(closing.end() if closing else len(word) for closing in closings.values())]
    readings = [_lone_quotes(reading, word, start) for start in starts for reading in _QUOTE_READINGS]
    opened = sorted({at: match for lone in readings for at, match in lone.items()}.items())
    still_open = frozenset(quote for quote, closing in closings.items() if closing is None)
    left_open = {lone[max(lone)][1] for lone in readings if lone}
    return [(match, all(at in lone for lone in readings)) for at, match in opened], still_open | left_open


# why: the scoped check cannot read a quoted `)` in a substitution, so a text it finds no command in, not even the
# why: harmless one put before it, is open only when a quote is. The line break ends a last comment and its apostrophe.
def has_open_quote(text: str) -> bool:
    opened = () if segments_of(f":\n{text}") else opened_quotes(f"{text}\n", frozenset())[0]
    return any(certain and match[1] in ("'", '"') for match, certain in opened)


# why: an eval or inline shell script is read once more, so depth is bounded per segment instead of dropping the rest.
@functools.lru_cache(maxsize=_REMEMBERED_TEXTS)
def segments_of(text: str) -> list[list[str]]:
    acting: list[list[str]] = []

    def collect(script: str, depth: int) -> None:
        segments = None if depth > _MAX_NESTED_EVALS else _suite._segments(_suite._without_heredoc_bodies(script))
        for segment, read_only in zip(segments or (), _suite._read_only_flags(segments or []), strict=True):
            if not read_only and segment.words:
                acting.append(segment.words)
                if inner := _suite._inline_script(segment.words):
                    collect(inner, depth + 1)

    collect(text, 0)
    return acting


def _lone_quotes(reading: re.Pattern[str], word: str, start: int) -> dict[int, re.Match[str]]:
    return {match.start(): match for match in reading.finditer(word, start) if match[1]}


def _closing_pattern(quote: str) -> str:
    return r'(?<!\\)"' if quote == '"' else re.escape(quote)


# why: the lines that can close a here-document are found once, because each opened one would else read the whole rest.
def without_here_documents(script: str) -> str:
    closings: dict[str, list[Span]] = {}
    for line in _CLOSING_LINE.finditer(script):
        closings.setdefault(line[1], []).append(line.span())
    kept, start, at = "", 0, 0
    while opened := _HERE_DOCUMENT.search(script, at):
        at = opened.start() + 2 if opened[2] else opened.end()
        if ends := closings.get(opened[2]):
            body = script.find("\n", opened.end()) + 1 or len(script) + 1
            if (closing := bisect_left(ends, (body, 0))) < len(ends):
                kept += script[start : opened.start()] + script[opened.end() : body - 1]
                start = at = ends[closing][1]
    return kept + script[start:]


# why: a value whose own closing quote never comes still ends at the next quote of its kind, escaped or not.
# why: the start only moves on from call to call, so the words that an earlier search has passed are not read again.
def closing_quote(
    words: Sequence[str], start: int, quote: str, passed: dict[str, int]
) -> tuple[int, re.Match[str] | None]:
    for pattern in (_closing_pattern(quote), quote[-1]):
        for at in range(max(start, passed.get(pattern, 0)), len(words)):
            passed[pattern] = at
            if closing := re.search(pattern, words[at]):
                return at, closing
        passed[pattern] = len(words)
    return len(words), None


def shell_script(words: Sequence[str]) -> str | None:
    at = program_index(words)
    return None if at is None else _suite._inline_script(words[at:])


# why: the script of a shell is one whole argument, so it never starts inside a quote that an earlier word left open,
# why: and only in it can a command follow the value of an assignment.
def is_script(words: Sequence[str], at: int, script: str | None) -> bool:
    before = " ".join(words[max(0, at - 2) : at])
    return _BEFORE_SCRIPT.search(before) is not None or words[at] == script


# why: eval runs all of its words as one script.
def eval_index(words: Sequence[str]) -> int:
    program = program_index(words)
    return len(words) if program is None or posixpath.basename(words[program]) != "eval" else program


# why: the shared sweep reads a text that starts with `--flag=` as one value up to its end, but the word ends the value.
def text_before(words: Sequence[str], at: int) -> str:
    parts = ((word, *word.partition("=")) for word in words[max(0, at - 2) : at])
    return " ".join(value if value and _is_secret_flag(flag) else word for word, flag, _, value in parts)


# why: the value of any other argument ends with its word, while the shared sweep stops at a space or a comma.
def with_whole_value_masked(text: str) -> str:
    assignments = _ASSIGNMENTS.match(text)
    names = _ASSIGNED_NAME.finditer(assignments[0]) if assignments else ()
    end = next((name.end() + 1 for name in names if is_secret_env_name(name[0])), len(text))
    return text if text[end:].strip("\"'") in ("", REDACTION_MARKER) else f"{text[:end]}{REDACTION_MARKER}"


# why: text joined to the closing quote is still the value; of a key name in it only the part that makes it a key is
# why: kept, because without it the value of that key would be recorded and the rest can be the end of the first value.
def text_after_value(rest: str) -> str:
    joined = re.match(r"[^\s;&|]*", rest)
    end = joined.end() if joined else 0
    keys = (match for match in _KEY_NAME.finditer(rest) if match.start() < end and is_secret_env_name(match[1]))
    if (key := next(keys, None)) is None:
        return rest[end:]
    suffixes = (key[1][at:] for at in range(len(key[1]) - 1, -1, -1))
    return f"{next(filter(is_secret_env_name, suffixes))}{rest[key.end() :]}"


# why: a mask may neither hide nor invent a test run, a removed test guard or a word that narrows a run; the text of
# why: such a word is not compared, because a test id (`test_x[<value>]`) still narrows it when its value is masked.
def scoped_reading(command: str) -> tuple[str | None, list[bool], list[str | bool]]:
    segments = segments_of(command)
    runs = [run for words in segments if (run := _judged_command(tuple(words))[1]) is not None]
    kinds = [kind for words in segments for word in words if (kind := _selection_kind(word))]
    return refusal_reason([command]), runs, kinds


def refusal_reason(texts: Sequence[str]) -> str | None:
    judged = {_judged_command(tuple(words))[0] for text in texts for words in segments_of(text)}
    return next((reason for reason in (REMOVED_GUARD, _suite.FULL_SUITE) if reason in judged), None)


@functools.lru_cache(maxsize=_REMEMBERED_COMMANDS)
def _judged_command(command: tuple[str, ...]) -> tuple[str | None, bool | None]:
    words = list(command)
    run = _suite.runs_full_suite(words) if _suite.kind_of_test_run(words) else None
    return REMOVED_GUARD if _removes_guard(words) else _suite.FULL_SUITE if run else None, run


@functools.lru_cache(maxsize=_REMEMBERED_COMMANDS)
def _selection_kind(word: str) -> str | bool:
    return word if word in SELECTION_FLAGS else narrows_tests([word])


def pieces(text: str, spans: Sequence[Span]) -> set[Span]:
    return {match.span() for start, end in spans for match in _MASKABLE.finditer(text, start, end)}


# why: a program may follow there too (`echo password:` and then a new line), but no program looks like an argument.
def late_values(text: str) -> list[Span]:
    found = (match for match in _LATE_VALUE.finditer(text) if not match[2] or is_secret_env_name(match[2]))
    words = ((match, match[3].replace("\\", "")) for match in found if match[1] or match[3] not in SELECTION_FLAGS)
    return [match.span(3) for match, word in words if match[1] or word.startswith("-") or narrows_tests([word])]


# why: no program starts with a dash, so such a word directly behind its key is a value, however the text then reads.
def dash_values(text: str) -> list[Span]:
    found = (match for match in _DASHED.finditer(text) if match[2] not in SELECTION_FLAGS)
    return [match.span(2) for match in found if is_secret_env_name(match[1])]


def values_and_programs(text: str, readings: int) -> tuple[list[Span], list[Span]]:
    colons = _colons_before_programs(text, readings)
    found: tuple[list[Span], list[Span]] = ([], [])
    for at in _value_places(text):
        if match := _VALUE_START.match(text, at):
            found[bool(colons) and len(text[:at].rstrip(" \t")) in colons].append(match.span(1))
    return found


# why: a setting can end in a colon key (`PYTHONPATH=/src/auth: uv run ...`), and the program after it is no value. The
# why: colons are marked in the text, so the scoped check tells which stand before a program it reads: once for all that
# why: stand before an assignment, as its mask would be read as the program, and once for each of the last other ones.
def _colons_before_programs(text: str, readings: int) -> set[int]:
    marked = re.sub(r":(?=[ \t])", lambda colon: f":\0{colon.end()}\0", text)
    found: set[int] = set()
    for words in segments_of(marked) if marked != text else ():
        program = program_index(words)
        before = enumerate(words[: len(words) - 1 if program is None else program])
        marks = [(at, int(mark[1])) for at, word in before if (mark := re.search(r"\0(\d{1,9})\0\Z", word))]
        assigned = [mark for mark in marks if _ASSIGNMENTS.match(words[mark[0] + 1])]
        found.update(dict(assigned).values() if assigned and _is_read(words, assigned[-1][0] + 1) else ())
        found.update(colon for at, colon in marks[-readings:] if _is_read(words, at + 1))
    return found


# why: a word whose mask changes nothing for the scoped check stays a value.
def _is_read(words: Sequence[str], at: int) -> bool:
    masked = [*words[:at], REDACTION_MARKER, *words[at + 1 :]]
    return scoped_reading(shlex.join(words)) != scoped_reading(shlex.join(masked))


# why: a key inside a value that is joined to an earlier key (`token:token:x`) names only the rest of that value.
def _value_places(text: str) -> list[int]:
    places, value_end = [], 0
    for key in _KEY.finditer(text):
        if key.end() >= value_end and _names_value(key):
            places.append(key.end())
            value_end = value.end() if key[0][-1] in ":=" and (value := _MASKABLE.match(text, key.end())) else 0
    return places


# why: the first mask can take such a key as the value and leave what stands behind it (`auth=token={x}`).
def behind_last_key(value: str) -> str:
    keys = (key for key in reversed([*_KEY.finditer(value)]) if key.end() < len(value) and _names_value(key))
    return value[key.end() :] if (key := next(keys, None)) else value


# why: the shared sweep leaves a bind mount, a path and the prose `key: 'init'` as they are, so they hold no value here.
def _names_value(key: re.Match[str]) -> bool:
    if _is_secret_flag(key[1]) or not key[2] or not is_secret_env_name(key[1]):
        return _is_secret_flag(key[1])
    value = _SWEPT_VALUE.match(key.string, key.end())
    return value is None or redact_text(pair := key.string[max(0, key.start() - 1) : value.end()]) != pair


# why: the quote that encloses a key also ends its value. Text joined to that quote is masked too: it is still the value
# why: (`"API_KEY="'x y'`), or an unclosed quote further up makes its own first quote look like an enclosing one.
def whole_values(text: str) -> tuple[list[Span], list[Span]]:
    limits, places = _value_limits(text), _value_places(text)
    ends = [(at, closing.end()) for at in places if at >= limits[at] and (closing := _JOINED_QUOTE.match(text, at))]
    whole = [_WHOLE_VALUE.match(text, at, limits[at]) for at in places if at < limits[at]]
    whole.extend(_JOINED_VALUE.match(text, at) for at, _ in ends)
    joined = [_WHOLE_VALUE.match(text, *span) for at, end in ends for span in ((at, len(text)), (end, limits[end]))]
    return [match.span() for match in whole if match], [match.span() for match in joined if match]


# why: the quote after a searched key (`grep "token=" f`) opens a value for the first mask, which takes the commands up
# why: to the next quote; what it leaves readable of them alone was never the value of that key.
def texts_behind_closed_keys(text: str) -> list[str]:
    limits = _value_limits(text)
    ends = [at for at in _value_places(text) if limits[at] <= at and re.match(r"""["'][\s;&|)]""", text[at : at + 2])]
    return [text[at:].split(text[at], 2)[1] for at in ends]


# why: where the two readings of an apostrophe disagree on the enclosing quote, the later end counts, so no part of a
# why: value is left out.
def _value_limits(text: str) -> list[int]:
    limits = []
    for reading in _QUOTE_READINGS:
        ends, regions = [len(text)] * (len(text) + 1), [(0, len(text))]
        for start, stop in regions:
            for quoted in reading.finditer(text, start, stop):
                if (sign := re.match(r"""\\?["']""", quoted[0])) and not quoted[1]:
                    first, last = quoted.start() + sign.end(), quoted.end() - sign.end()
                    ends[first : last + 1] = [last] * (last + 1 - first)
                    regions.append((first, last))
        limits.append(ends)
    return list(map(max, *limits))


# why: the first mask also changes white space, so both texts are compared without it; from a part that is not found
# why: again on, the whole rest counts as covered.
def covered_spans(text: str, masked: str) -> list[Span]:
    places = [at for at, char in enumerate(text) if not char.isspace()]
    packed = "".join(text.split())
    *readable, last = ("".join(part.split()) for part in masked.split(REDACTION_MARKER))
    spans, end = [], 0
    for part in readable:
        at = found if (found := packed.find(part, end)) >= 0 else len(packed)
        spans.append((end, at))
        end = min(at + len(part), len(packed))
    spans.append((end, max(end, len(packed) - len(last)) if packed.endswith(last) else len(packed)))
    return [(places[start], places[stop - 1] + 1) for start, stop in spans if start < stop]


# why: a mask can cover only a part of a value (`Alpha,Beta`), so the words of a value are looked up one by one.
def shows_hidden_word(text: str, *masked: str) -> bool:
    shown = {word for part in masked for word in _WORD.findall(part)}
    return any(word not in shown and not _COMMON_WORD.fullmatch(word) for word in _WORD.findall(text))


# why: an assignment before the program (`API_KEY=x uv run ...`) or a test id can still have its end masked.
def value_ends(text: str, parts: Sequence[Span]) -> list[Span]:
    named = re.compile("=|::").search
    return [(name.end(), end) for at, end in parts if (name := named(text, at, end)) and name.end() < end]


def with_masks(text: str, spans: Sequence[Span]) -> str:
    kept, end = "", -1
    for start, stop in sorted(spans):
        if start > end:
            kept += text[max(end, 0) : start] + REDACTION_MARKER
        end = max(end, stop)
    return kept + text[max(end, 0) :]
