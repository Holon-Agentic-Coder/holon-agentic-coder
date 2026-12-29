from __future__ import annotations

import contextlib
import json
import re
from collections.abc import Callable, Mapping, Sequence
from typing import Any, TypeGuard

from sandbox_executor.redaction import REDACTION_MARKER, _is_secret_flag, is_secret_env_name
from sandbox_executor.review_full_suite_command import acting_segments, kind_of_test_run, runs_full_suite
from sandbox_executor.review_scoped_guard import judge_scoped_turn
from sandbox_executor.review_test_selection import SELECTION_FLAGS, narrows_tests

COMMAND_KEYS = ("command", "cmd", "CommandLine", "command_line")
FILE_KEYS = ("path", "Path", "file_path", "target_file", "TargetFile", "AbsolutePath", "filename")
_FILE_COLLECTIONS = ("files", "paths", "changes")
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
_Span = tuple[int, int]
# why: a comment line is skipped, because a quote in it (`# 5" wide`) pairs with nothing in the commands after it.
_QUOTE_TOKEN = rf"""(?<!\S)#[^\n]*\n|{QUOTED}|(\\?["'])|\\."""
_PROSE_APOSTROPHE = r"""(?<![^\s"(])[A-Za-z]+'(?!\S*')[A-Za-z]*"""
# why: an apostrophe in a word of prose (`don't`) can be text or an opening quote, so each word is read both ways.
_QUOTE_READINGS = (re.compile(rf"(?s){_QUOTE_TOKEN}"), re.compile(rf"(?s){_PROSE_APOSTROPHE}|{_QUOTE_TOKEN}"))
_VALUE_REST = re.compile(r"[^\s;&|]*")
_KEY_NAME = re.compile(r"""(?<![\w-])([\w-]++)["']?(?=\s*[:=])""")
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


# why: text joined to the closing quote is still the value; of a key name in it only the part that makes it a key is
# why: kept, because without it the value of that key would be recorded and the rest can be the end of the first value.
def text_after_value(rest: str) -> str:
    joined = _VALUE_REST.match(rest)
    end = joined.end() if joined else 0
    keys = (match for match in _KEY_NAME.finditer(rest) if match.start() < end and is_secret_env_name(match[1]))
    if (key := next(keys, None)) is None:
        return rest[end:]
    suffixes = (key[1][at:] for at in range(len(key[1]) - 1, -1, -1))
    return f"{next(filter(is_secret_env_name, suffixes))}{rest[key.end() :]}"


# why: a mask may neither hide nor invent a test run, a removed test guard or the words that narrow a run.
def scoped_reading(command: str) -> tuple[str | None, list[bool], list[str]]:
    segments = acting_segments(command)
    runs = [runs_full_suite(words) for words in segments if kind_of_test_run(words)]
    narrowing = [word for words in segments for word in words if word in SELECTION_FLAGS or narrows_tests([word])]
    return judge_scoped_turn([command], ()).reason, runs, narrowing


# why: the first mask can take a closing quote, an operator or a program with a value and miss the value of a later key,
# why: so all it covers and every named value is masked again in the text itself. The quote after a key can also close
# why: a search text (`grep "token=" f`), so only the start of a named value is masked whatever the scoped check reads.
def text_masked_like(text: str, masked: str) -> str:
    values = named_values(text)
    whole = [match.span() for at in _value_places(text) if (match := _WHOLE_VALUE.match(text, at))]
    covered = [*whole, *_covered_spans(text, masked)]
    others = {match.span() for start, end in covered for match in _MASKABLE.finditer(text, start, end)} - {*values}
    return _with_masks(text, _maskable_spans(text, values, sorted(others), scoped_reading(_with_masks(text, values))))


def named_values(text: str) -> list[_Span]:
    return [match.span(1) for at in _value_places(text) if (match := _VALUE_START.match(text, at))]


def _value_places(text: str) -> list[int]:
    keys = _KEY.finditer(text)
    return [key.end() for key in keys if _is_secret_flag(key[1]) or (key[2] and is_secret_env_name(key[1]))]


# why: the first mask also changes white space, so both texts are compared without it; from a part that is not found
# why: again on, the whole rest counts as covered.
def _covered_spans(text: str, masked: str) -> list[_Span]:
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
        # why: an assignment before the program (`API_KEY=x uv run ...`) can still have its value masked.
        end = pieces[0][1]
        value = text.find("=", *pieces[0]) + 1
        return _maskable_spans(text, masked, [(value, end)], reading) if 0 < value < end else masked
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
