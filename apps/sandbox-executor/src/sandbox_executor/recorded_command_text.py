from __future__ import annotations

import contextlib
import re
import shlex
from collections.abc import Sequence

from sandbox_executor import agy_tool_arguments as _agy_args
from sandbox_executor.redaction import (
    REDACTION_MARKER,
    _is_secret_flag,
    is_secret_env_name,
    redact_command,
    redact_command_args,
    redact_text,
)
from sandbox_executor.review_command_words import program_index
from sandbox_executor.review_full_suite_command import FULL_SUITE, _segments, acting_segments
from sandbox_executor.review_scoped_guard import REMOVED_GUARD, judge_scoped_turn
from sandbox_executor.review_test_selection import SELECTION_FLAGS

# why: the second mask reads a text once per key, which takes minutes for the longest commands a runner reports.
MAX_TWICE_MASKED_LENGTH = 50_000
UNMASKED_CHECK = "unmasked_check"
FULL_SUITE_WORD, REMOVED_GUARD_WORD, NEITHER_WORD = "full_suite", "removed_guard", "neither"
_CHECK_WORDS = {FULL_SUITE: FULL_SUITE_WORD, REMOVED_GUARD: REMOVED_GUARD_WORD, None: NEITHER_WORD}
# why: longer than the longest URL token the shared sweep reads and far below the length at which it shortens a text.
_PROBE_LENGTH = 4096
_WORD = re.compile(r"\w+")
_TEST_RUNNER = re.compile(r"(?<![\w.-])py\.?test(?![\w.-])")
_LINE_CONTINUATION = re.compile(r"\\\r?\n")
_COMMAND_FLAG = re.compile(r"(?<![\w-])--?[\w-]+")
# why: a quote before a space or an operator ends the enclosing `sh -c "..."`; it does not open more of the value.
_FLAG_VALUE = rf"""(?=\S)(?:{_agy_args.QUOTED})?(?:(?!\\?["'][\s;&|)]){_agy_args.QUOTED}|\\.|\S)*"""
_AFTER_CLOSING_QUOTE = re.compile(r"[\s;&|)]")
_JOINED_START = re.compile(r"[^\s=:;&|]+$")
_COLON_KEY = re.compile(rf"(?::|{_agy_args.SCHEME})\s*$")
_FLAG_VALUE_KEY = re.compile(r"(?::|(?i:bearer))\s*$")
_VALUE_REST = re.compile(r"[^\s;&|]*")
_KEY_NAME = re.compile(r"""(?<![\w-])([\w-]++)["']?(?=\s*[:=])""")
_HERE_DOCUMENT_SIGN = "<<"
_HERE_DOCUMENT = re.compile(
    rf"""(?sm)(?<!\S)\#[^\n]*|{_agy_args.QUOTED}|\\.|(?<!<)<<-?[ \t]*(['"]?)([A-Za-z_][\w.-]*)\1([^\n]*)\n"""
    r"(?:.*?\n)??[ \t]*\2[ \t]*$"
)


def recorded_command(command: str | Sequence[str]) -> str:
    if not isinstance(command, str):
        return shlex.join(_masked_words(command))
    masked = _masked_text(command)
    # why: a refusal of the first mask stands, because the second one could turn it into a harmless text.
    if len(command) > MAX_TWICE_MASKED_LENGTH or _is_refused(masked):
        return masked
    recorded = _masked_twice(command, masked)
    # why: a credential can be the only word that narrows a run, so its mask alone could make a refused text of it.
    # why: the first mask stands in only when it shows no part of a value; else the test runner is masked too.
    if _is_refused(recorded) and not _is_refused(command):
        return _TEST_RUNNER.sub(REDACTION_MARKER, recorded) if _shows_masked(command, recorded, masked) else masked
    return recorded


# why: the first mask can cover only a part of a value (`Alpha,Beta`), so the words of a value are looked up one by one.
def _shows_masked(command: str, recorded: str, masked: str) -> bool:
    text, shown = _LINE_CONTINUATION.sub("", command), set(_WORD.findall(masked))
    spans = _agy_args.covered_spans(text, recorded)
    return any(word in shown for start, end in spans for word in _WORD.findall(text, start, end))


def _is_refused(command: str) -> bool:
    return judge_scoped_turn(judged_texts(command), ()).reason is not None


# why: a masked word of a list can hide or invent a full-suite run, so the verdict on the real words is kept as one
# why: fixed word where it differs; the unmasked text itself never leaves this function.
def check_of_unmasked_words(commands: Sequence[str | Sequence[str]], recorded: Sequence[str]) -> str | None:
    pairs = zip(commands, recorded, strict=True)
    unmasked = [text if isinstance(command, str) else shlex.join(command) for command, text in pairs]
    if unmasked == list(recorded):
        return None
    judged = ([text for command in texts for text in judged_texts(command)] for texts in (unmasked, recorded))
    reason, shown_reason = (judge_scoped_turn(texts, ()).reason for texts in judged)
    return None if reason == shown_reason else _CHECK_WORDS[reason]


# why: a text with an open quote runs nothing that can be judged, so the stricter reading of its mask stands, unless
# why: that mask took one value and missed another.
def _masked_twice(command: str, masked: str) -> str:
    text = _LINE_CONTINUATION.sub("", command)
    values = {text[start:end] for start, end in _agy_args.values_and_programs(text)[0]} - {REDACTION_MARKER}
    misses_value = any(value in masked for value in values)
    if _has_open_quote(text):
        keeps_mask = not misses_value or REDACTION_MARKER not in masked
    else:
        keeps_mask = not misses_value and _agy_args.scoped_reading(masked) == _agy_args.scoped_reading(text)
    return masked if keeps_mask else _agy_args.text_masked_like(text, masked)


# why: the scoped check cannot read a quoted `)` in a substitution, so a text it finds no command in, not even the
# why: harmless one put before it, is open only when a quote is. The line break ends a last comment and its apostrophe.
def _has_open_quote(text: str) -> bool:
    opened = () if acting_segments(f":\n{text}") else _agy_args.opened_quotes(f"{text}\n", set())[0]
    return any(certain and match[1] in ("'", '"') for match, certain in opened)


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
    is_long = sum(map(len, words)) > MAX_TWICE_MASKED_LENGTH
    texts = _words_masked_alone(words, whole, is_long)
    recorded: list[str] = []
    for word, swept in zip(texts, redact_command_args(texts), strict=True):
        keys = _keys_before(whole, recorded, word)
        is_value = swept == REDACTION_MARKER or (keys and (is_long or _claims_word(keys, texts, recorded)))
        recorded.append(REDACTION_MARKER if is_value else word)
    return recorded


# why: the word after a flag is its value even when it starts with a dash, which the shared sweep takes for a flag; the
# why: flag is looked up in the unmasked words, so a flag that is masked as a value itself still names the next word.
def _words_masked_alone(words: Sequence[str], whole: Sequence[str], is_long: bool) -> list[str]:
    texts: list[str] = []
    for at, (word, swept) in enumerate(zip(whole, redact_command_args(whole), strict=True)):
        if at and _is_secret_flag(words[at - 1]):
            texts.append(REDACTION_MARKER)
        elif swept == REDACTION_MARKER or _is_secret_flag(word.partition("=")[0]):
            texts.append(swept)
        else:
            masked = _masked_text(word)
            text = masked if is_long else _masked_twice(word, masked)
            texts.append(_agy_args.with_whole_value_masked(text, whole, at))
    return texts


def _keys_before(whole: Sequence[str], recorded: Sequence[str], word: str) -> list[str]:
    at = len(recorded)
    # why: a key masked as a value itself still names the next word, so the words before are also probed unmasked.
    heads = {" ".join(recorded[-2:]), " ".join(whole[max(at - 2, 0) : at]), *whole[at - 1 : at]}
    return [head for head in heads if _holds_value_of(head, word)]


# why: up to the program, or without a colon, the word before (`X=auth:`, `apps/bearer`) may wait for no value; but
# why: a word like `-kx` behind a scheme name in any spelling is no program and no path.
def _claims_word(keys: Sequence[str], words: Sequence[str], recorded: Sequence[str]) -> bool:
    at = len(recorded)
    program = program_index(words) or 0
    is_flag_shaped = words[at].startswith("-") and words[at] not in SELECTION_FLAGS
    key_shape = _FLAG_VALUE_KEY if is_flag_shaped else _COLON_KEY
    if at > program and any(map(key_shape.search, keys)):
        return True
    shapes = (shlex.join([*recorded, shape, *words[at + 1 :]]) for shape in (words[at], REDACTION_MARKER))
    shown, hidden = map(_agy_args.scoped_reading, shapes)
    return at != program and shown == hidden


def _quotes_before(words: Sequence[str], at: int, open_quotes: set[str]) -> set[str]:
    return set() if open_quotes and _agy_args.is_script(words, at) else open_quotes


# why: the shared sweep reads a text that starts with `--flag=` as one value up to its end, but the word ends the value.
def _text_before(words: Sequence[str], at: int) -> str:
    parts = ((word, *word.partition("=")) for word in words[max(0, at - 2) : at])
    return " ".join(value if value and _is_secret_flag(flag) else word for word, flag, _, value in parts)


# why: text joined to the closing quote is still the value; of a key name in it only the part that makes it a key is
# why: kept, because without it the value of that key would be recorded and the rest can be the end of the first value.
def _text_after_value(rest: str) -> str:
    joined = _VALUE_REST.match(rest)
    end = joined.end() if joined else 0
    keys = (match for match in _KEY_NAME.finditer(rest) if match.start() < end and is_secret_env_name(match[1]))
    if (key := next(keys, None)) is None:
        return rest[end:]
    suffixes = (key[1][at:] for at in range(len(key[1]) - 1, -1, -1))
    return f"{next(filter(is_secret_env_name, suffixes))}{rest[key.end() :]}"


# why: a quoted value can open in one word and close in a later one, and each word alone shows no complete value.
def _mask_split_quotes(words: Sequence[str]) -> list[str]:
    masked = list(words)
    open_quotes: set[str] = set()
    for at in range(len(masked)):
        word, before = masked[at], _text_before(masked, at)
        opened, open_quotes = _agy_args.opened_quotes(word, _quotes_before(masked, at, open_quotes))
        for match, certain in opened:
            end, closing = _agy_args.closing_quote(masked, at + 1, match[1])
            if closing is None:
                continue
            value = " ".join([word[match.end() :], *masked[at + 1 : end], closing.string[: closing.start()]])
            if _opens_masked_value(f"{before} {word[: match.start()]}", match[1], value, certain):
                masked[at] = f"{word[: match.start()]}{match[1]}{REDACTION_MARKER}{match[1]}"
                end, rest = _end_and_rest(masked, end, closing, value)
                masked[at + 1 : end + 1] = [REDACTION_MARKER] * (end - at)
                masked[end] += rest
                open_quotes = set()
                break
    return masked


# why: an apostrophe of prose (`don't`) can seem to close at the quote that opens a later value. Behind a key name the
# why: whole closing word is masked, and so are the words up to the end of a value that starts there.
def _end_and_rest(words: Sequence[str], end: int, closing: re.Match[str], value: str) -> tuple[int, str]:
    quote, rest = closing[0], closing.string[closing.end() :]
    if REDACTION_MARKER not in _masked_text(f"{value}X"):
        return end, _text_after_value(rest)
    while quote not in rest and _opens_masked_value(value, quote, "X", True):
        later, found = _agy_args.closing_quote(words, end + 1, quote)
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
    joined = match[0] if (match := _JOINED_START.search(text)) else ""
    if not certain and (_AFTER_CLOSING_QUOTE.match(value) or {"'", '"'} & set(joined)):
        return False
    # why: a quote joined to a masked start (`API_KEY=a'b c'`) holds more of that value.
    if joined and _masked_text(text).endswith(REDACTION_MARKER):
        return True
    gap = "\n" if "\n" in _LINE_CONTINUATION.sub("", value) else " "
    probe = f"{quote}X{gap}X{quote}"
    return not _masked_text(f"{text}{probe}").endswith(f"X{quote}" if joined and not certain else probe)


# why: a key can end one word and its value fill the next (`password:` then the value); the plain word also finds such a
# why: key when the value itself starts with a quote, which the sweep does not read. Only the text around the border is
# why: probed, because the shared sweep shortens a long text, and that is no masked value.
def _holds_value_of(before: str, word: str) -> bool:
    tail = before[-_PROBE_LENGTH:]
    probes = (word[:_PROBE_LENGTH], "x")
    return bool(before) and any(
        not redact_text(f"{tail} {probe}").endswith(f" {redact_text(probe)}") for probe in probes
    )


# why: the scoped check drops here-document lines before it reads quotes, so it can lose the script of a recorded list;
# why: such a script is judged on its own and only its shell stays in the other text, so one run is not counted twice.
# why: a script with an open quote cannot be read on its own, so a refusal that only the whole text gives stands.
def judged_texts(command: str) -> list[str]:
    texts = _texts_with_script(command)
    whole, split = (judge_scoped_turn(judged, ()).reason for judged in ([command], texts))
    return texts if whole in (None, split) or split == REMOVED_GUARD else [command]


def _texts_with_script(command: str) -> list[str]:
    with contextlib.suppress(ValueError):
        words = shlex.split(command)
        # why: only a recorded list is one single command; in other text the words of a later command could be mixed in.
        script = _agy_args.shell_script(words) if shlex.join(words) == command else None
        if script and (program := program_index(words)) is not None and _hides_script(command, script):
            return [shlex.join(words[: program + 1]), *_script_texts(script)]
    return [command]


def _hides_script(command: str, script: str) -> bool:
    shown = acting_segments(command)
    return _HERE_DOCUMENT_SIGN in script or any(segment not in shown for segment in acting_segments(script))


# why: the check would drop the lines of a here-document in the script of an inner shell too, so that one is taken out.
def _script_texts(script: str) -> list[str]:
    inner_scripts = []
    for segment in _segments(_HERE_DOCUMENT.sub(_without_document, script)) or ():
        inner = _agy_args.shell_script(segment.words)
        if inner and inner in segment.words:
            shell = r"\s+".join(map(re.escape, segment.raw[: (at := segment.words.index(inner))]))
            script = re.sub(rf"({shell}\s+){re.escape(segment.raw[at])}", r"\1:", script, count=1)
            inner_scripts.append(inner)
    return [script, *(text for inner in inner_scripts for text in _script_texts(inner))]


def _without_document(found: re.Match[str]) -> str:
    return found[3] if found[2] else found[0]
