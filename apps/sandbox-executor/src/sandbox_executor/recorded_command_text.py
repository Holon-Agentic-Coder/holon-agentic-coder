from __future__ import annotations

import contextlib
import functools
import re
import shlex
from bisect import bisect_left
from collections.abc import Callable, Sequence

from sandbox_executor import agy_tool_arguments as _agy_args
from sandbox_executor.agy_tool_arguments import Span
from sandbox_executor.redaction import (
    REDACTION_MARKER,
    _is_secret_flag,
    redact_command,
    redact_command_args,
    redact_credential_shapes,
    redact_text,
)
from sandbox_executor.review_command_words import program_index
from sandbox_executor.review_full_suite_command import _inline_script, _segments
from sandbox_executor.review_scoped_guard import REMOVED_GUARD
from sandbox_executor.review_test_selection import SELECTION_FLAGS

# why: the second mask reads a text once per key, which takes minutes for the longest commands a runner reports.
MAX_TWICE_MASKED_LENGTH = 50_000
# why: the scoped check reads about two million characters per second, so this keeps the second mask far below a second.
_MAX_READ_LENGTH = 250_000
# why: longer than the longest URL token the shared sweep reads and far below the length at which it shortens a text.
_PROBE_LENGTH = 4096
_WORD = re.compile(r"\w+")
_TEST_RUNNER = re.compile(r"(?<![\w.-])py\.?test(?![\w.-])")
_LINE_CONTINUATION = re.compile(r"\\\r?\n")
# why: without one of these signs only a token shape can be masked, and that is told faster than by the whole sweep.
_KEY_SIGN = re.compile(r"(?i)[:=@]|bearer|(?<![\w-])-|\\\r?\n")
_COMMAND_FLAG = re.compile(r"(?<![\w-])--?[\w-]+")
# why: a quote before a space or an operator ends the enclosing `sh -c "..."`; it does not open more of the value.
_FLAG_VALUE = rf"""(?=\S)(?:{_agy_args.QUOTED})?(?:(?!\\?["'][\s;&|)]){_agy_args.QUOTED}|\\.|\S)*"""
_AFTER_CLOSING_QUOTE = re.compile(r"[\s;&|)]")
_JOINED_START = re.compile(r"[^\s=:;&|]+$")
_COLON_KEY = re.compile(rf"(?::|{_agy_args.SCHEME})\s*$")


def recorded_command(command: str | Sequence[str]) -> str:
    if not isinstance(command, str):
        return shlex.join(_masked_words(command))
    masked = _masked_text(command)
    # why: a refusal of the first mask stands, because the second one could turn it into a harmless text.
    if len(command) > MAX_TWICE_MASKED_LENGTH or _agy_args.refusal_reason(judged_texts(masked)):
        return masked
    recorded = _masked_twice(command, masked, _MAX_READ_LENGTH // max(len(command), 1))
    # why: a credential can be the only word that narrows a run, so its mask alone could make a refused text of it.
    # why: the first mask stands in only when it shows no part of a value; else the test runner is masked too.
    refused, was_refused = (_agy_args.refusal_reason(judged_texts(text)) for text in (recorded, command))
    if refused and not was_refused:
        return _TEST_RUNNER.sub(REDACTION_MARKER, recorded) if _shows_masked(command, recorded, masked) else masked
    return recorded


# why: the first mask can cover only a part of a value (`Alpha,Beta`), so the words of a value are looked up one by one.
def _shows_masked(command: str, recorded: str, masked: str) -> bool:
    text, shown = _LINE_CONTINUATION.sub("", command), set(_WORD.findall(masked))
    spans = _agy_args.covered_spans(text, recorded)
    return any(word in shown for start, end in spans for word in _WORD.findall(text, start, end))


# why: a text with an open quote runs nothing that can be judged, so the stricter reading of its mask stands, unless
# why: that mask took one value and missed another.
def _masked_twice(command: str, masked: str, readings: int) -> str:
    text = _LINE_CONTINUATION.sub("", command)
    named = {text[start:end] for start, end in _agy_args.values_and_programs(text, readings)[0]}
    misses_value = any(value in masked for value in {*map(_agy_args.behind_last_key, named)} - {REDACTION_MARKER})
    if _agy_args.has_open_quote(text):
        keeps_mask = not misses_value or REDACTION_MARKER not in masked
    else:
        escaped = [span for span in _agy_args.late_values(text) if text[span[0] - 1] == "\\"]
        reading, without_escaped = map(_agy_args.scoped_reading, (text, _agy_args.with_masks(text, escaped)))
        # why: a value behind a backslash whose mask moves the reading leaves it unclear how the text reads.
        is_unclear = without_escaped != reading
        keeps_mask = not misses_value and (is_unclear or _agy_args.scoped_reading(masked) == reading)
    return masked if keeps_mask else _text_masked_like(text, masked, readings)


# why: the first mask can take a closing quote, an operator or a program with a value and miss the value of a later key,
# why: so all it covers and every named value is masked again in the text itself. The quote after a key can also close
# why: a search text (`grep "token=" f`), so only the start of a named value is masked whatever the scoped check reads.
def _text_masked_like(text: str, masked: str, readings: int) -> str:
    named, programs = _agy_args.values_and_programs(text, readings)
    whole, joined = _agy_args.whole_values(text)
    shapes = _agy_args.covered_spans(text, redact_credential_shapes(text))
    # why: a credential is masked whatever the scoped check reads; the bisection is only for what else was covered.
    held = _agy_args.pieces(text, [*whole, *_agy_args.late_values(text), *shapes])
    values = sorted(({*named, *held} - {*programs}) | _agy_args.pieces(text, _agy_args.dash_values(text)))
    covered = _agy_args.pieces(text, [*joined, *_agy_args.covered_spans(text, masked)])
    return _agy_args.with_masks(text, _maskable_spans(text, values, sorted(covered - {*values, *programs}), readings))


# why: every part that changes the reading is halved and read again, which takes minutes for a long text full of them,
# why: so the parts that are left after the given number of readings are only checked for the refusal of the text.
def _maskable_spans(text: str, values: list[Span], covered: list[Span], readings: int) -> list[Span]:
    shown = _agy_args.with_masks(text, values)
    reading = _agy_args.scoped_reading(shown)
    spans, parts = [*values], [covered] if covered else []
    while parts and readings > 0:
        part, readings = parts.pop(), readings - 1
        if _agy_args.scoped_reading(_agy_args.with_masks(text, [*spans, *part])) == reading:
            spans.extend(part)
        elif len(part) > 1:
            middle = len(part) // 2
            parts.extend((part[middle:], part[:middle]))
        else:
            parts.extend([end] for end in _value_ends(text, part))
    left = sorted(span for part in parts for span in part)
    if not left or (refusal := _agy_args.refusal_reason(judged_texts(shown))) is None:
        return [*spans, *left]

    def keeps_refusal(masked: list[Span]) -> bool:
        shown = _agy_args.with_masks(text, [*spans, *masked])
        return _agy_args.refusal_reason([shown] if refusal == reading[0] else judged_texts(shown)) == refusal

    return [*spans, *_spans_beside_refusal(text, left, keeps_refusal)]


# why: an assignment before the program (`API_KEY=x uv run ...`) or a test id can still have its end masked.
def _value_ends(text: str, parts: Sequence[Span]) -> list[Span]:
    named = _agy_args.NAMED_PART.search
    return [(name.end(), end) for at, end in parts if (name := named(text, at, end)) and name.end() < end]


# why: one refused command is enough, so two binary searches find the first and the last part it needs readable; that
# why: takes some thirty readings for the longest text, while a look at each part takes minutes. Of the value ends
# why: between them only one can count, because just the last selection setting (`PYTEST_ADDOPTS=x`) of a run is read.
def _spans_beside_refusal(text: str, parts: list[Span], keeps_refusal: Callable[[list[Span]], bool]) -> list[Span]:
    if keeps_refusal(parts):
        return parts
    end = bisect_left(range(len(parts)), True, key=lambda at: keeps_refusal(parts[at:]))
    # why: a command seldom has more parts than this, so the search for its first one mostly stays in a short range.
    near = max(end - 64, 0)
    low, high = (near, end) if keeps_refusal([*parts[:near], *parts[end:]]) else (0, near)
    start = low + bisect_left(range(low + 1, high), True, key=lambda at: not keeps_refusal([*parts[:at], *parts[end:]]))
    beside = [*parts[:start], *parts[end:]]
    ends = _value_ends(text, parts[start:end])
    if not keeps_refusal([*beside, *ends]):
        read = bisect_left(range(1, len(ends)), True, key=lambda at: not keeps_refusal([*beside, *ends[:at]]))
        others = [*ends[:read], *ends[read + 1 :]]
        ends = others if keeps_refusal([*beside, *others]) else ends[:read]
    return [*beside, *ends]


# why: the values are masked before the shared sweep, which reads one word at a time and would keep the rest of a
# why: quoted value; the search is not a shell parse, so an apostrophe in a comment cannot hide a later flag.
def _masked_text(command: str) -> str:
    text = _LINE_CONTINUATION.sub("", command)
    if flags := {flag for flag in _COMMAND_FLAG.findall(text) if _is_secret_flag(flag)}:
        names = "|".join(map(re.escape, sorted(flags)))
        # why: a stray backslash with a space after it is not the value, and neither is the next flag.
        gap = r"(?:=|\s+(?:\\\s+)*(?!--?[\w-]+(?:\s|$)))"
        text = re.sub(rf"(?s)(?<![\w-])({names})({gap}){_FLAG_VALUE}", rf"\1\2{REDACTION_MARKER}", text)
    swept = redact_command_args([text])[0]
    # why: the full-suite check splits a script at its newlines, so each line is joined on its own and kept apart.
    return "\n".join(redact_command(line.split()) for line in swept.split("\n"))


# why: the words are masked before they are quoted, because a mask over the joined text can take a closing quote with it
# why: and the full-suite check cannot read what is left; each word is masked as text first, because the sweep across
# why: the words would mask only the start of a value with an escaped space and leave its rest without the flag.
def _masked_words(words: Sequence[str]) -> list[str]:
    whole = _mask_split_quotes(words)
    length = sum(map(len, words))
    readings = 0 if length > MAX_TWICE_MASKED_LENGTH else _MAX_READ_LENGTH // max(length, 1)
    texts = _words_masked_alone(words, whole, readings)
    holds_value = functools.cache(_holds_value_of)
    recorded: list[str] = []
    for word, swept in zip(texts, redact_command_args(texts), strict=True):
        keys = [head for head in _heads_before(whole, recorded) if holds_value(head, word)]
        is_value = swept == REDACTION_MARKER
        if keys and not is_value:
            # why: a claim reads the whole list twice; without readings left, the word behind a key counts as its value.
            readings -= 2
            is_value = readings < 0 or _claims_word(keys, texts, recorded)
        recorded.append(REDACTION_MARKER if is_value else word)
    return recorded


# why: the word after a flag is its value even when it starts with a dash, which the shared sweep takes for a flag; the
# why: flag is looked up in the unmasked words, so a flag that is masked as a value itself still names the next word.
def _words_masked_alone(words: Sequence[str], whole: Sequence[str], readings: int) -> list[str]:
    @functools.cache
    def masked_alone(word: str) -> str:
        masked = _masked_text(word)
        return _masked_twice(word, masked, readings) if readings else masked

    script, eval_at = _agy_args.shell_script(whole), _agy_args.eval_index(whole)
    texts: list[str] = []
    for at, (word, swept) in enumerate(zip(whole, redact_command_args(whole), strict=True)):
        if at and _is_secret_flag(words[at - 1]):
            texts.append(REDACTION_MARKER)
        elif swept == REDACTION_MARKER or _is_secret_flag(word.partition("=")[0]):
            texts.append(swept)
        elif at > eval_at or _agy_args.is_script(whole, at, script):
            texts.append(masked_alone(word))
        else:
            texts.append(_agy_args.with_whole_value_masked(masked_alone(word)))
    return texts


# why: a key masked as a value itself still names the next word, so the words before are also probed unmasked.
def _heads_before(whole: Sequence[str], recorded: Sequence[str]) -> set[str]:
    at = len(recorded)
    return {" ".join(recorded[-2:]), " ".join(whole[max(at - 2, 0) : at]), *whole[at - 1 : at]}


# why: up to the program, or without a colon, the word before (`X=auth:`, `apps/bearer`) may wait for no value; but
# why: a word like `-kx` is no program and no path, so behind any key it is the value.
def _claims_word(keys: Sequence[str], words: Sequence[str], recorded: Sequence[str]) -> bool:
    at = len(recorded)
    program = program_index(words) or 0
    is_flag_shaped = words[at].lstrip("\\\"'(").startswith("-") and words[at] not in SELECTION_FLAGS
    if is_flag_shaped or (at > program and any(map(_COLON_KEY.search, keys))):
        return True
    shapes = (shlex.join([*recorded, shape, *words[at + 1 :]]) for shape in (words[at], REDACTION_MARKER))
    shown, hidden = map(_agy_args.scoped_reading, shapes)
    return at != program and shown == hidden


# why: the shared sweep reads a text that starts with `--flag=` as one value up to its end, but the word ends the value.
def _text_before(words: Sequence[str], at: int) -> str:
    parts = ((word, *word.partition("=")) for word in words[max(0, at - 2) : at])
    return " ".join(value if value and _is_secret_flag(flag) else word for word, flag, _, value in parts)


# why: a quoted value can open in one word and close in a later one, and each word alone shows no complete value.
def _mask_split_quotes(words: Sequence[str]) -> list[str]:
    masked, script = list(words), _agy_args.shell_script(words)
    gaps = " \n" if any("\n" in word for word in words) else " "
    opens_value = functools.cache(_opens_masked_value)
    open_quotes: frozenset[str] = frozenset()
    read_quotes = functools.cache(_agy_args.opened_quotes)
    passed: dict[str, int] = {}
    for at in range(len(masked)):
        word, before = masked[at], _text_before(masked, at)
        starts_new = bool(open_quotes) and _agy_args.is_script(masked, at, script)
        opened, open_quotes = read_quotes(word, frozenset() if starts_new else open_quotes)
        for match, certain in opened:
            # why: most quotes close in no later word, and that is told without a masking of the text before them.
            end, closing = _agy_args.closing_quote(masked, at + 1, match[1], passed)
            if closing is None:
                continue
            head = f"{before} {word[: match.start()]}"[-_PROBE_LENGTH:]
            first = word[match.end() :][:1] or " "
            if not any(opens_value(head, match[1], f"{first}X{gap}X", certain) for gap in gaps):
                continue
            value = " ".join([word[match.end() :], *masked[at + 1 : end], closing.string[: closing.start()]])
            if _opens_masked_value(head, match[1], value, certain):
                masked[at] = f"{word[: match.start()]}{match[1]}{REDACTION_MARKER}{match[1]}"
                end, rest = _end_and_rest(masked, end, closing, value, passed)
                masked[at + 1 : end + 1] = [REDACTION_MARKER] * (end - at)
                masked[end] += rest
                open_quotes, script = frozenset(), _agy_args.shell_script(masked)
                break
    return masked


# why: an apostrophe of prose (`don't`) can seem to close at the quote that opens a later value. Behind a key name the
# why: whole closing word is masked, and so are the words up to the end of a value that starts there.
def _end_and_rest(
    words: Sequence[str], end: int, closing: re.Match[str], value: str, passed: dict[str, int]
) -> tuple[int, str]:
    quote, rest = closing[0], closing.string[closing.end() :]
    if REDACTION_MARKER not in _masked_text(f"{value}X"):
        return end, _agy_args.text_after_value(rest)
    while quote not in rest and _opens_masked_value(value, quote, "X", True):
        later, found = _agy_args.closing_quote(words, end + 1, quote, passed)
        if found is None:
            break
        value = " ".join([rest, *words[end + 1 : later], found.string[: found.start()]])
        end, rest = later, found.string[found.end() :]
    return min(end + _holds_value_of(rest, "x"), len(words) - 1), ""


# why: a short stand-in with the same line break is probed, because the masking rules differ only in that and the
# why: shared sweep shortens a long text. A quote that may as well close a value opens one only when text follows it
# why: directly and no quote is joined to it, and behind other text only when the whole stand-in is masked.
def _opens_masked_value(head: str, quote: str, value: str, certain: bool) -> bool:
    text = head[-_PROBE_LENGTH:]
    if not _KEY_SIGN.search(text) and redact_command_args([text]) == [text]:
        return False
    joined = match[0] if (match := _JOINED_START.search(text)) else ""
    if not certain and (_AFTER_CLOSING_QUOTE.match(value) or {"'", '"'} & set(joined)):
        return False
    gap = "\n" if "\n" in _LINE_CONTINUATION.sub("", value) else " "
    probe = f"{quote}X{gap}X{quote}"
    if REDACTION_MARKER not in (masked := _masked_text(f"{text}{probe}")):
        return False
    # why: a quote joined to a masked start (`API_KEY=a'b c'`) holds more of that value.
    if joined and _masked_text(text).endswith(REDACTION_MARKER):
        return True
    return not masked.endswith(f"X{quote}" if joined and not certain else probe)


# why: a key can end one word and its value fill the next (`password:` then the value); the plain word also finds such a
# why: key when the value itself starts with a quote, which the sweep does not read. Only the text around the border is
# why: probed, because the shared sweep shortens a long text, and that is no masked value.
def _holds_value_of(before: str, word: str) -> bool:
    tail = before[-_PROBE_LENGTH:]
    probes = (probe for probe in (word[:_PROBE_LENGTH], "x") if before and _KEY_SIGN.search(f"{tail} {probe}"))
    swept = ((probe, f"{tail} {probe}", redact_text(f"{tail} {probe}")) for probe in probes)
    return any(text != whole and not text.endswith(f" {redact_text(probe)}") for probe, whole, text in swept)


# why: the scoped check drops here-document lines before it reads quotes, so it can lose the script of a recorded list;
# why: such a script is judged on its own and only its shell stays in the other text, so one run is not counted twice.
# why: a script with an open quote cannot be read on its own, so a refusal that only the whole text gives stands.
def judged_texts(command: str) -> list[str]:
    texts = _texts_with_script(command)
    if texts == [command]:
        return texts
    whole, split = map(_agy_args.refusal_reason, ([command], texts))
    return texts if whole in (None, split) or split == REMOVED_GUARD else [command]


def _texts_with_script(command: str) -> list[str]:
    with contextlib.suppress(ValueError):
        words = shlex.split(command)
        # why: only a recorded list is one single command; in other text the words of a later command could be mixed in.
        script = _agy_args.shell_script(words) if shlex.join(words) == command else None
        if script and (program := program_index(words)) is not None and _hides_script(command, script):
            return [shlex.join(words[: program + 1]), *_script_texts(script)]
    return [command]


# why: a script that the check surely reads from the whole command is not read once more on its own.
def _hides_script(command: str, script: str) -> bool:
    read = _segments(command) if "<<" not in command else None
    if any(segment.words and _inline_script(segment.words) == script for segment in read or ()):
        return False
    shown = _agy_args.segments_of(command)
    return "<<" in script or any(segment not in shown for segment in _agy_args.segments_of(script))


# why: the check would drop the lines of a here-document in the script of an inner shell too, so that one is taken out.
def _script_texts(script: str) -> list[str]:
    inner_scripts = []
    for segment in _segments(_agy_args.without_here_documents(script)) or ():
        inner = _agy_args.shell_script(segment.words)
        if inner and inner in segment.words:
            shell = r"\s+".join(map(re.escape, segment.raw[: (at := segment.words.index(inner))]))
            script = re.sub(rf"({shell}\s+){re.escape(segment.raw[at])}", r"\1:", script, count=1)
            inner_scripts.append(inner)
    return [script, *(text for inner in inner_scripts for text in _script_texts(inner))]
