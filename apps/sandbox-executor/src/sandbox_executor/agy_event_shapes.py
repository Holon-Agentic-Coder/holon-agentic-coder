from __future__ import annotations

import re
import shlex
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from sandbox_executor import agy_tool_arguments as _agy_args
from sandbox_executor.agy_tool_arguments import FILE_KEYS, argument_mappings, call_commands
from sandbox_executor.redaction import (
    REDACTION_MARKER,
    _is_secret_flag,
    redact_command,
    redact_command_args,
    redact_text,
)
from sandbox_executor.review_command_words import program_index
from sandbox_executor.review_full_suite_command import acting_segments

MASKED_KEY = "<masked>"
MAX_EVENT_KINDS = 32
MAX_SHAPE_DEPTH = 6
MAX_SAMPLE_KEYS = 64
_FILE_COLLECTIONS = ("files", "paths", "changes")
_PLAIN_IDENTIFIER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
# why: longer than the longest URL token the shared sweep reads and far below the length at which it shortens a text.
_PROBE_LENGTH = 4096
_LINE_CONTINUATION = re.compile(r"\\\r?\n")
_COMMAND_FLAG = re.compile(r"(?<![\w-])--?[\w-]+")
# why: a quote before a space or an operator ends the enclosing `sh -c "..."`; it does not open more of the value.
_FLAG_VALUE = rf"""(?=\S)(?:{_agy_args.QUOTED})?(?:(?!\\?["'][\s;&|)]){_agy_args.QUOTED}|\\.|\S)*"""
_AFTER_CLOSING_QUOTE = re.compile(r"[\s;&|)]")
_JOINED_START = re.compile(r"[^\s=:;&|]+$")
_COLON_KEY = re.compile(r"(?i)(?::|(?:authorization:|:\s+)bearer)\s*$")


def _step_tool_name(step: Mapping[str, Any]) -> str:
    candidates = [step.get("tool_name"), step.get("name")]
    if isinstance(tool_info := step.get("tool_info"), Mapping):
        candidates.extend((tool_info.get("tool_name"), tool_info.get("name")))
    if isinstance(function := step.get("function"), Mapping):
        candidates.append(function.get("name"))
    return next((name for name in candidates if isinstance(name, str) and name), "")


def _event_kind(event: Any) -> tuple[str, str, str] | None:
    if not isinstance(event, Mapping):
        return None
    event_type = event.get("event")
    if not isinstance(event_type, str) or not event_type:
        return None
    if event_type != "step_update":
        return (event_type, "", "")
    step = event.get("step_update")
    if not isinstance(step, Mapping):
        return (event_type, "", "")
    raw_step_type = step.get("step_type")
    step_type = raw_step_type if isinstance(raw_step_type, str) else ""
    return (event_type, step_type, _step_tool_name(step))


def _safe_key(key: Any) -> str:
    plain = isinstance(key, str) and _PLAIN_IDENTIFIER_RE.fullmatch(key) is not None
    return key if plain and redact_command_args([key]) == [key] else MASKED_KEY


def _scalar_type_name(value: Any) -> str:
    if value is None:
        return "null"
    for typ, label in ((bool, "bool"), (int, "int"), (float, "float"), (str, "str")):
        if isinstance(value, typ):
            return label
    return type(value).__name__


def _mapping_shape(mapping: Mapping[Any, Any], depth: int, budget: list[int]) -> dict[str, Any] | str:
    if depth >= MAX_SHAPE_DEPTH:
        return "object"
    shaped: dict[str, Any] = {}
    for raw_key, item in mapping.items():
        safe_key = _safe_key(raw_key)
        if safe_key in shaped:
            continue
        if budget[0] <= 0:
            break
        budget[0] -= 1
        shaped[safe_key] = _shape_of(item, depth + 1, budget)
    return shaped


def _shape_of(value: Any, depth: int, budget: list[int]) -> Any:
    if isinstance(value, Mapping):
        return _mapping_shape(value, depth, budget)
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        if depth >= MAX_SHAPE_DEPTH:
            return "list"
        return [_shape_of(value[0], depth + 1, budget)] if value else []
    return _scalar_type_name(value)


def collect_agy_event_shapes(events: Sequence[Any]) -> list[dict[str, Any]]:
    seen: set[tuple[str, str, str]] = set()
    samples: list[dict[str, Any]] = []
    for event in events:
        if len(samples) >= MAX_EVENT_KINDS:
            break
        kind = _event_kind(event)
        if kind is None or kind in seen:
            continue
        seen.add(kind)
        event_type, step_type, tool_name = kind
        samples.append(
            {
                "event": event_type,
                "step_type": step_type,
                "tool_name": tool_name,
                "shape": _shape_of(event, 0, [MAX_SAMPLE_KEYS]),
            }
        )
    return samples


def _mapping_files(mapping: Mapping[str, Any]) -> list[str]:
    found = [val for key in FILE_KEYS if isinstance(val := mapping.get(key), str) and val.strip()]
    for key in _FILE_COLLECTIONS:
        raw_items = mapping.get(key)
        if isinstance(raw_items, (str, Mapping)):
            items: Sequence[Any] = (raw_items,)
        elif isinstance(raw_items, Sequence) and not isinstance(raw_items, (bytes, bytearray)):
            items = raw_items
        else:
            items = ()
        for item in items:
            if isinstance(item, str) and item.strip():
                found.append(item)
            elif isinstance(item, Mapping):
                found.extend(val for fk in FILE_KEYS if isinstance(val := item.get(fk), str) and val.strip())
    return found


def extract_tool_files(raw: Mapping[str, Any], extra: Mapping[str, Any] | None = None) -> list[str]:
    sources = (*argument_mappings(raw), extra) if extra else argument_mappings(raw)
    found = [path for mapping in sources for path in _mapping_files(mapping)]
    return list(dict.fromkeys(found))


def agy_step_key(step: Mapping[str, Any], fallback: int) -> str:
    if not isinstance(idx := step.get("step_index"), bool) and isinstance(idx, int):
        return str(idx)
    return str(next((v for k in ("step_id", "call_id") if (v := step.get(k)) is not None and v != ""), fallback))


def _retain_measured_metrics(previous: Mapping[str, Any], current: Mapping[str, Any], merged: dict[str, Any]) -> None:
    if not isinstance(current.get("duration_seconds"), (int, float)):
        merged["duration_seconds"] = previous.get("duration_seconds", current.get("duration_seconds"))
    if isinstance(current.get("_lines"), bool) or not isinstance(current.get("_lines"), int):
        merged["_lines"] = previous.get("_lines", current.get("_lines"))
    if not isinstance(current.get("_passed"), bool):
        merged["_passed"] = previous.get("_passed", current.get("_passed"))


def _merged_kind(
    previous: Mapping[str, Any],
    current: Mapping[str, Any],
    merged: Mapping[str, Any],
    classify_kind: Callable[[str, Sequence[str]], str] | None,
) -> Any:
    if classify_kind is not None and (merged["command"] or merged["tool"]):
        return classify_kind(merged["tool"] or "shell", call_commands(merged))
    retained_command = not current.get("command") and bool(previous.get("command"))
    retained_tool = not current.get("tool") and bool(previous.get("tool"))
    return previous.get("kind", current.get("kind")) if retained_command or retained_tool else current.get("kind")


# why: a later update of one step must not hide a command an earlier update reported, so only a repeat of its commands
# why: or an update without arguments of its own continues the earlier call. A call without a command may be an unread
# why: one, so an update of another tool never replaces it; only a call that named no tool can still get its name.
def _continues_call(previous: Mapping[str, Any], current: Mapping[str, Any]) -> bool:
    same_tool = current["tool"] in ("", previous["tool"])
    if commands := call_commands(previous):
        return set(commands) <= set(call_commands(current)) or (same_tool and not current["_carries_arguments"])
    both_carry = previous["_carries_arguments"] and current["_carries_arguments"]
    return same_tool or (not previous["tool"] and not both_carry)


def add_step_tool_call(
    calls: list[dict[str, Any]], current: dict[str, Any], classify_kind: Callable[[str, Sequence[str]], str]
) -> None:
    # why: the closing update of a tool can come after an update of another tool in the same step, but an update with
    # why: arguments of its own is then a new call, and would hide an earlier call whose arguments hold no command. Only
    # why: a tool name tells that it fills an earlier call without arguments, which may belong to an unrelated tool.
    last = len(calls) - 1
    reachable = (
        at
        for at in range(last, -1, -1)
        if at == last
        or not current["_carries_arguments"]
        or (current["tool"] and not calls[at]["_carries_arguments"])
        or call_commands(calls[at])
    )
    at = next((at for at in reachable if _continues_call(calls[at], current)), None)
    if at is None:
        calls.append(current)
    else:
        merged = merge_step_tool_call(calls.pop(at), current, classify_kind)
        # why: the next update may replace the arguments of the last call, so that has to be the call filled last.
        calls.insert(len(calls) if current["_carries_arguments"] else at, merged)


def merge_step_tool_call(
    previous: Mapping[str, Any],
    current: dict[str, Any],
    classify_kind: Callable[[str, Sequence[str]], str] | None = None,
) -> dict[str, Any]:
    merged = dict(current)
    merged["tool"] = current["tool"] or str(previous.get("tool") or "")
    if not current["command"]:
        merged.update({key: previous[key] for key in ("command", "further_commands") if key in previous})
    merged["files"] = current["files"] or list(previous.get("files") or ())
    merged["argument_keys"] = sorted({*(previous.get("argument_keys") or ()), *(current.get("argument_keys") or ())})
    merged["_carries_arguments"] = bool(previous.get("_carries_arguments") or current.get("_carries_arguments"))
    _retain_measured_metrics(previous, current, merged)
    merged["kind"] = _merged_kind(previous, current, merged, classify_kind)
    return merged


# why: a text with an open quote runs nothing that can be judged, so the stricter reading of its mask stands, unless
# why: that mask took one value and missed another.
def recorded_command(command: str | Sequence[str]) -> str:
    if not isinstance(command, str):
        return shlex.join(_masked_words(command))
    text, masked = _LINE_CONTINUATION.sub("", command), _masked_text(command)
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
    # why: the flag values are found before the text form strips a word, which would turn the value ` -x` into a flag.
    flag_swept = redact_command_args(whole)
    texts = [
        swept
        if swept == REDACTION_MARKER or _is_secret_flag(word.partition("=")[0])
        else _agy_args.with_whole_value_masked(recorded_command(word), whole, at)
        for at, (word, swept) in enumerate(zip(whole, flag_swept, strict=True))
    ]
    recorded: list[str] = []
    for at, (word, swept) in enumerate(zip(texts, redact_command_args(texts), strict=True)):
        # why: a key masked as a value itself still names the next word, so the word before is also probed unmasked.
        keys = [key for key in (" ".join(recorded[-2:]), *whole[at - 1 : at]) if _holds_value_of(key, word)]
        # why: up to the program, or without a colon, the word before (`X=auth:`, `apps/bearer`) may wait for no value.
        if keys and (at <= (program := program_index(words) or 0) or not any(map(_COLON_KEY.search, keys))):
            shapes = (shlex.join([*recorded, shape, *words[at + 1 :]]) for shape in (word, REDACTION_MARKER))
            shown, hidden = map(_agy_args.scoped_reading, shapes)
            keys = keys if at != program and shown == hidden else []
        recorded.append(REDACTION_MARKER if keys or swept == REDACTION_MARKER else word)
    return recorded


# why: a quoted value can open in one word and close in a later one, and each word alone shows no complete value.
def _mask_split_quotes(words: Sequence[str]) -> list[str]:
    masked = list(words)
    open_quotes: set[str] = set()
    for at in range(len(masked)):
        word, before = masked[at], _agy_args.text_before(masked, at)
        opened, open_quotes = _agy_args.opened_quotes(word, _agy_args.quotes_before(masked, at, open_quotes))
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
        return end, _agy_args.text_after_value(rest)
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
