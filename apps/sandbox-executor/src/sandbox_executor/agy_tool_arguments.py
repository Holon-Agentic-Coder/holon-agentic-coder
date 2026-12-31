from __future__ import annotations

import contextlib
import json
import posixpath
import re
import shlex
from collections.abc import Mapping, Sequence
from typing import Any, TypeGuard

from sandbox_executor.redaction import (
    REDACTION_MARKER,
    _is_secret_flag,
    is_secret_env_name,
    redact_credential_shapes,
    redact_text,
)
from sandbox_executor.review_command_words import program_index
from sandbox_executor.review_full_suite_command import (
    _inline_script,
    acting_segments,
    kind_of_test_run,
    runs_full_suite,
)
from sandbox_executor.review_scoped_guard import judge_scoped_turn
from sandbox_executor.review_test_selection import SELECTION_FLAGS, narrows_tests

COMMAND_KEYS = ("command", "cmd", "CommandLine", "command_line")
FILE_KEYS = ("path", "Path", "file_path", "target_file", "TargetFile", "AbsolutePath", "filename")
_ARG_CONTAINERS = ("input", "parameters", "arguments", "args", "params", "tool_input")
_NESTED_ENVELOPES = ("tool_info", "function", "tool_call", "call")
_CONVERSATION_KEY = "conversation_id"
_EMPTY_CONTAINER_TEXTS = frozenset({"", "{}", "[]", "null", '""'})
QUOTED = r"""(?:'[^']*'|"(?:\\.|[^"\\])*"|\\"(?:(?!\\").)*\\")"""
# why: quotes, operators and the signs of a comment or a substitution stay readable, so masking moves no word border.
_MASKABLE = re.compile(r"""[^\s;&|()<>'"\\#$`]+""")
# why: the flag after a flag (`--auth-token --dry-run`) is not its value.
_KEY = re.compile(r"""(?<![\w-])([\w-]++)["']?(?:([ \t]*:[ \t]*|=)|[ \t]++(?!--?[\w-]+(?:\s|$)))""")
_VALUE_START = re.compile(rf"""\(?\\?["']*({_MASKABLE.pattern})""")
# why: the number of parts is limited, because in a text full of keys each value would else be read to the end.
_WHOLE_VALUE = re.compile(rf"""(?s)\((?:{QUOTED}|[^()'"])*\)|(?:{QUOTED}|\\.|[^\s;&|()<>'"\\]+){{1,16}}+""")
# why: the value as the shared sweep reads it, so the sweep can be asked whether it leaves the pair readable.
_SWEPT_VALUE = re.compile(r"""(["']).*?\1|[^&\s'"{}\[\],]+""")
_QUOTE_SIGN = re.compile(r"""\\?["']""")
_JOINED_QUOTE = re.compile(r"""\\?["'](?=[^\s;&|()<>])""")
# why: only the text up to the next quote is surely the value, because in a script given as one quoted word
# why: (`sh -c 'API_KEY='"'"'x'"'"'; make test'`) the commands after the value are joined to it by the same quotes.
_JOINED_VALUE = re.compile(r"""\\?["'](?:\\?["'])*?(["'])[^'";&|\n]*\1""")
# why: the first mask also reads a value behind a line break and behind a scheme name (`Bearer -kx`).
SCHEME = r"""(?:(?<![^\s"'])Bearer|(?i:authorization:|:\s+)(?i:bearer))"""
_LATE_VALUE = re.compile(
    rf"""(?:({SCHEME})[ \t]+|(?i:bearer)\s+|(?<![\w-])([\w-]++)["']?[ \t]*:[ \t]*\n\s*)"""
    r"""(?:\\?["'])*([^\s;&|()<>'"\\]+)"""
)
_NAMED_PART = re.compile("=|::")
_BEFORE_SCRIPT = re.compile(r"(?:^|[\s/])(?:ba|z)?sh -[A-Za-z]*c[A-Za-z]*$")
# why: an option can hold an assignment of its own (`--env=API_KEY=x`), but a flag in a setting starts a new argument.
_ASSIGNED_NAME = re.compile(r"""(?:^[\w.-]+|(?<=[=,])\w[\w.-]*|(?<=[=,]["'])\w[\w.-]*)(?==)""")
_ASSIGNMENTS = re.compile(r"[\w.-]+=\S*")
_SPACED_COLON = re.compile(r":(?=[ \t])")
_COLON_MARK = re.compile(r"\0(\d{1,9})\0\Z")
_Span = tuple[int, int]
# why: a comment line is skipped, because a quote in it (`# 5" wide`) pairs with nothing in the commands after it.
_QUOTE_TOKEN = rf"""(?<!\S)#[^\n]*\n|{QUOTED}|(\\?["'])|\\."""
_PROSE_APOSTROPHE = r"""(?<![^\s"(])[A-Za-z]+'(?!\S*')[A-Za-z]*"""
# why: an apostrophe in a word of prose (`don't`) can be text or an opening quote, so each word is read both ways.
_QUOTE_READINGS = (re.compile(rf"(?s){_QUOTE_TOKEN}"), re.compile(rf"(?s){_PROSE_APOSTROPHE}|{_QUOTE_TOKEN}"))
_METADATA_KEYS = frozenset(
    {"event", "type", "id", "step_index", "step_type", "step_id", "call_id", "tool_name", "name", "state", "status"}
    | {"duration_seconds", "elapsed_seconds", "duration_ms", "started_at", "start_time", "ended_at", "end_time"}
    | {"exit_code", "returncode", "is_error", "passed", "output", "result", "content", "text_delta", "usage", "error"}
    | {*_ARG_CONTAINERS, *_NESTED_ENVELOPES}
)


def _mapping_or_json(value: Any) -> Mapping[str, Any]:
    if isinstance(value, Mapping):
        return value
    if isinstance(value, str) and (stripped := value.strip()).startswith("{"):
        with contextlib.suppress(ValueError):
            parsed = json.loads(stripped)
            if isinstance(parsed, Mapping):
                return parsed
    return {}


def _containers_of(source: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    return [mapping for key in _ARG_CONTAINERS if (mapping := _mapping_or_json(source.get(key)))]


def _envelopes_of(raw: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    return [mapping for key in _NESTED_ENVELOPES if (mapping := _mapping_or_json(raw.get(key)))]


def argument_mappings(raw: Mapping[str, Any]) -> tuple[Mapping[str, Any], ...]:
    envelopes = _envelopes_of(raw)
    nested = [container for env in envelopes for container in _containers_of(env)]
    mappings: list[Mapping[str, Any]] = [*_containers_of(raw), *nested, *envelopes]
    if raw:
        mappings.append(raw)
    return tuple(mappings)


def merged_tool_fields(raw: Mapping[str, Any], extra: Mapping[str, Any] | None = None) -> dict[str, Any]:
    # why: containers are merged before envelopes and raw so caller-controlled arguments cannot override event fields.
    merged: dict[str, Any] = {}
    for mapping in argument_mappings(raw):
        merged.update(mapping)
    if extra:
        merged.update(extra)
    return merged


def _is_command(value: Any) -> TypeGuard[str | list[str]]:
    if isinstance(value, list):
        return all(isinstance(word, str) for word in value) and any(word.strip() for word in value)
    return isinstance(value, str) and bool(value.strip())


def extract_tool_commands(raw: Mapping[str, Any], extra: Mapping[str, Any] | None = None) -> list[str | list[str]]:
    sources = (*argument_mappings(raw), extra) if extra else argument_mappings(raw)
    return [value for mapping in sources for key in COMMAND_KEYS if _is_command(value := mapping.get(key))]


# why: whether a word starts inside a quote of an earlier word cannot be told for sure, so it is read from each state;
# why: a quote is certain only when every reading leaves it open, and a complete quoted text leaves none open.
def opened_quotes(word: str, open_quotes: set[str]) -> tuple[list[tuple[re.Match[str], bool]], set[str]]:
    closings = {quote: re.search(_closing_pattern(quote), word) for quote in open_quotes}
    starts = [0, *(closing.end() if closing else len(word) for closing in closings.values())]
    readings = [_lone_quotes(reading, word, start) for start in starts for reading in _QUOTE_READINGS]
    opened = sorted({at: match for lone in readings for at, match in lone.items()}.items())
    still_open = {quote for quote, closing in closings.items() if closing is None}
    left_open = {lone[max(lone)][1] for lone in readings if lone}
    return [(match, all(at in lone for lone in readings)) for at, match in opened], still_open | left_open


def _lone_quotes(reading: re.Pattern[str], word: str, start: int) -> dict[int, re.Match[str]]:
    return {match.start(): match for match in reading.finditer(word, start) if match[1]}


def _closing_pattern(quote: str) -> str:
    return r'(?<!\\)"' if quote == '"' else re.escape(quote)


# why: a value whose own closing quote never comes still ends at the next quote of its kind, escaped or not.
def closing_quote(words: Sequence[str], start: int, quote: str) -> tuple[int, re.Match[str] | None]:
    for pattern in (_closing_pattern(quote), quote[-1]):
        for at in range(start, len(words)):
            if closing := re.search(pattern, words[at]):
                return at, closing
    return len(words), None


def shell_script(words: Sequence[str]) -> str | None:
    at = program_index(words)
    return None if at is None else _inline_script(words[at:])


# why: the script of a shell is one whole argument, so it never starts inside a quote that an earlier word left open,
# why: and only in it can a command follow the value of an assignment.
def is_script(words: Sequence[str], at: int) -> bool:
    before = " ".join(words[max(0, at - 2) : at])
    return _BEFORE_SCRIPT.search(before) is not None or words[at] == shell_script(words)


def _runs_as_script(words: Sequence[str], at: int) -> bool:
    program = program_index(words[:at])
    # why: eval runs all of its words as one script.
    return is_script(words, at) or (program is not None and posixpath.basename(words[program]) == "eval")


# why: the value of any other argument ends with its word, while the shared sweep stops at a space or a comma.
def with_whole_value_masked(text: str, words: Sequence[str], at: int) -> str:
    assignments = _ASSIGNMENTS.match(text)
    names = _ASSIGNED_NAME.finditer(assignments[0]) if assignments else ()
    end = next((name.end() + 1 for name in names if is_secret_env_name(name[0])), len(text))
    if text[end:].strip("\"'") in ("", REDACTION_MARKER) or _runs_as_script(words, at):
        return text
    return f"{text[:end]}{REDACTION_MARKER}"


# why: a mask may neither hide nor invent a test run, a removed test guard or a word that narrows a run; the text of
# why: such a word is not compared, because a test id (`test_x[<value>]`) still narrows it when its value is masked.
def scoped_reading(command: str) -> tuple[str | None, list[bool], list[str | bool]]:
    segments = acting_segments(command)
    runs = [runs_full_suite(words) for words in segments if kind_of_test_run(words)]
    kinds = [word if word in SELECTION_FLAGS else narrows_tests([word]) for words in segments for word in words]
    return judge_scoped_turn([command], ()).reason, runs, [kind for kind in kinds if kind]


# why: the first mask can take a closing quote, an operator or a program with a value and miss the value of a later key,
# why: so all it covers and every named value is masked again in the text itself. The quote after a key can also close
# why: a search text (`grep "token=" f`), so only the start of a named value is masked whatever the scoped check reads.
def text_masked_like(text: str, masked: str) -> str:
    named, programs = values_and_programs(text)
    whole, joined = _whole_values(text)
    held = [*whole, *_late_values(text), *covered_spans(text, redact_credential_shapes(text))]
    # why: a credential is masked whatever the scoped check reads; the bisection is only for what else was covered.
    values = sorted({*named, *_pieces(text, held)} - {*programs})
    others = sorted(_pieces(text, [*joined, *covered_spans(text, masked)]) - {*values, *programs})
    return _with_masks(text, _maskable_spans(text, values, others, scoped_reading(_with_masks(text, values))))


def _pieces(text: str, spans: Sequence[_Span]) -> set[_Span]:
    return {match.span() for start, end in spans for match in _MASKABLE.finditer(text, start, end)}


# why: a program may follow there too (`echo password:` and then a new line), but no program looks like an argument.
def _late_values(text: str) -> list[_Span]:
    found = (match for match in _LATE_VALUE.finditer(text) if not match[2] or is_secret_env_name(match[2]))
    words = ((match, match[3]) for match in found if match[1] or match[3] not in SELECTION_FLAGS)
    return [match.span(3) for match, word in words if match[1] or word.startswith("-") or narrows_tests([word])]


def values_and_programs(text: str) -> tuple[list[_Span], list[_Span]]:
    colons = _colons_before_programs(text)
    found: tuple[list[_Span], list[_Span]] = ([], [])
    for at in _value_places(text):
        if match := _VALUE_START.match(text, at):
            found[bool(colons) and len(text[:at].rstrip(" \t")) in colons].append(match.span(1))
    return found


# why: a setting can end in a colon key (`PYTHONPATH=/src/auth: uv run ...`), and the program after it is no value. The
# why: colons are marked in the text, so the scoped check itself says which of them stand before a program it reads.
def _colons_before_programs(text: str) -> set[int]:
    marked = _SPACED_COLON.sub(lambda colon: f":\0{colon.end()}\0", text)
    found: set[int] = set()
    for words in acting_segments(marked) if marked != text else ():
        program = program_index(words)
        for at, word in enumerate(words[: len(words) - 1 if program is None else program]):
            if (mark := _COLON_MARK.search(word)) and _is_read(words, at + 1):
                found.add(int(mark[1]))
    return found


# why: a word whose mask changes nothing for the scoped check stays a value.
def _is_read(words: Sequence[str], at: int) -> bool:
    masked = [*words[:at], REDACTION_MARKER, *words[at + 1 :]]
    return scoped_reading(shlex.join(words)) != scoped_reading(shlex.join(masked))


def _value_places(text: str) -> list[int]:
    keys = _KEY.finditer(text)
    return [key.end() for key in keys if _is_secret_flag(key[1]) or (key[2] and _names_value(key))]


# why: the shared sweep leaves a bind mount, a path and the prose `key: 'init'` as they are, so they hold no value here.
def _names_value(key: re.Match[str]) -> bool:
    if not is_secret_env_name(key[1]) or (value := _SWEPT_VALUE.match(key.string, key.end())) is None:
        return is_secret_env_name(key[1])
    pair = key.string[max(0, key.start() - 1) : value.end()]
    return redact_text(pair) != pair


# why: the quote that encloses a key also ends its value. Text joined to that quote is masked too: it is still the value
# why: (`"API_KEY="'x y'`), or an unclosed quote further up makes its own first quote look like an enclosing one.
def _whole_values(text: str) -> tuple[list[_Span], list[_Span]]:
    limits, places = _value_limits(text), _value_places(text)
    ends = [(at, closing.end()) for at in places if at >= limits[at] and (closing := _JOINED_QUOTE.match(text, at))]
    whole = [_WHOLE_VALUE.match(text, at, limits[at]) for at in places if at < limits[at]]
    whole.extend(_JOINED_VALUE.match(text, at) for at, _ in ends)
    joined = [_WHOLE_VALUE.match(text, *span) for at, end in ends for span in ((at, len(text)), (end, limits[end]))]
    return [match.span() for match in whole if match], [match.span() for match in joined if match]


# why: where the two readings of an apostrophe disagree on the enclosing quote, the later end counts, so no part of a
# why: value is left out.
def _value_limits(text: str) -> list[int]:
    limits = []
    for reading in _QUOTE_READINGS:
        ends, regions = [len(text)] * (len(text) + 1), [(0, len(text))]
        for start, stop in regions:
            for quoted in reading.finditer(text, start, stop):
                if (sign := _QUOTE_SIGN.match(quoted[0])) and not quoted[1]:
                    first, last = quoted.start() + sign.end(), quoted.end() - sign.end()
                    ends[first : last + 1] = [last] * (last + 1 - first)
                    regions.append((first, last))
        limits.append(ends)
    return list(map(max, *limits))


# why: the first mask also changes white space, so both texts are compared without it; from a part that is not found
# why: again on, the whole rest counts as covered.
def covered_spans(text: str, masked: str) -> list[_Span]:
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


def _with_masks(text: str, spans: Sequence[_Span]) -> str:
    kept, end = "", -1
    for start, stop in sorted(spans):
        if start > end:
            kept += text[max(end, 0) : start] + REDACTION_MARKER
        end = max(end, stop)
    return kept + text[max(end, 0) :]


def _maskable_spans(text: str, masked: list[_Span], pieces: list[_Span], reading: tuple[Any, ...]) -> list[_Span]:
    if scoped_reading(_with_masks(text, [*masked, *pieces])) == reading:
        return [*masked, *pieces]
    if len(pieces) == 1:
        # why: an assignment before the program (`API_KEY=x uv run ...`) or a test id can still have its end masked.
        end = pieces[0][1]
        named = _NAMED_PART.search(text, *pieces[0])
        return _maskable_spans(text, masked, [(named.end(), end)], reading) if named and named.end() < end else masked
    middle = len(pieces) // 2
    return _maskable_spans(text, _maskable_spans(text, masked, pieces[:middle], reading), pieces[middle:], reading)


def call_commands(call: Mapping[str, Any]) -> list[str]:
    further = call.get("further_commands")
    recorded = (call.get("command"), *(further if isinstance(further, list) else ()))
    return [command for command in recorded if isinstance(command, str) and command.strip()]


def _is_filled_container(value: Any) -> bool:
    if isinstance(value, str) and "".join(value.split()) in _EMPTY_CONTAINER_TEXTS:
        return False
    # why: text that cannot be read, or a list with items, may hold a command, so it counts as filled.
    held = _mapping_or_json(value) or value
    return bool(held.keys() - {_CONVERSATION_KEY}) if isinstance(held, Mapping) else held not in (None, [])


def carries_arguments(raw: Mapping[str, Any]) -> bool:
    sources = (raw, *_envelopes_of(raw))
    if any(_is_filled_container(source.get(key)) for source in sources for key in _ARG_CONTAINERS):
        return True
    named = (source.get(key) for source in sources for key in (*COMMAND_KEYS, *FILE_KEYS))
    return any(value.strip() if isinstance(value, str) else value not in (None, []) for value in named)


def extract_argument_keys(raw: Mapping[str, Any]) -> list[str]:
    # why: only key names are collected so unreadable steps expose the unknown spelling without its value; a caller
    # why: chooses the names, so they can hold a credential and must be redacted before they are recorded.
    keys: set[str] = set()
    envelopes = _envelopes_of(raw)
    for container in (*_containers_of(raw), *(c for env in envelopes for c in _containers_of(env))):
        keys.update(key for key in container if isinstance(key, str))
    for source in (raw, *envelopes):
        keys.update(key for key in source if isinstance(key, str) and key not in _METADATA_KEYS)
    return sorted(keys)
