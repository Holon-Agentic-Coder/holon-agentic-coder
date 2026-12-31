from __future__ import annotations

import contextlib
import json
import re
import shlex
from collections.abc import Callable, Mapping, Sequence
from typing import Any, TypeGuard

from sandbox_executor.agy_tool_arguments import COMMAND_KEYS, refusal_reason
from sandbox_executor.recorded_command_text import judged_texts
from sandbox_executor.redaction import redact_command_args
from sandbox_executor.review_full_suite_command import FULL_SUITE
from sandbox_executor.review_scoped_guard import REMOVED_GUARD

FILE_KEYS = ("path", "Path", "file_path", "target_file", "TargetFile", "AbsolutePath", "filename")
_ARG_CONTAINERS = ("input", "parameters", "arguments", "args", "params", "tool_input")
_NESTED_ENVELOPES = ("tool_info", "function", "tool_call", "call")
UNMASKED_CHECK = "unmasked_check"
FULL_SUITE_WORD, REMOVED_GUARD_WORD, NEITHER_WORD = "full_suite", "removed_guard", "neither"
_CHECK_WORDS = {FULL_SUITE: FULL_SUITE_WORD, REMOVED_GUARD: REMOVED_GUARD_WORD, None: NEITHER_WORD}
MASKED_KEY = "<masked>"
_METADATA_KEYS = frozenset(
    {"event", "type", "id", "step_index", "step_type", "step_id", "call_id", "tool_name", "name", "state", "status"}
    | {"duration_seconds", "elapsed_seconds", "duration_ms", "started_at", "start_time", "ended_at", "end_time"}
    | {"exit_code", "returncode", "is_error", "passed", "output", "result", "content", "text_delta", "usage", "error"}
    | {*_ARG_CONTAINERS, *_NESTED_ENVELOPES}
)
_CONVERSATION_KEY = "conversation_id"
_EMPTY_CONTAINER_TEXTS = frozenset({"", "{}", "[]", "null", '""'})
MAX_EVENT_KINDS = 32
MAX_SHAPE_DEPTH = 6
MAX_SAMPLE_KEYS = 64
_FILE_COLLECTIONS = ("files", "paths", "changes")
_PLAIN_IDENTIFIER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")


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
    return "null" if value is None else type(value).__name__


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


def call_commands(call: Mapping[str, Any]) -> list[str]:
    further = call.get("further_commands")
    recorded = (call.get("command"), *(further if isinstance(further, list) else ()))
    return [command for command in recorded if isinstance(command, str) and command.strip()]


# why: a masked word of a list can hide or invent a full-suite run, so the verdict on the real words is kept as one
# why: fixed word where it differs; the unmasked text itself never leaves this function.
def check_of_unmasked_words(commands: Sequence[str | Sequence[str]], recorded: Sequence[str]) -> str | None:
    pairs = zip(commands, recorded, strict=True)
    unmasked = [text if isinstance(command, str) else shlex.join(command) for command, text in pairs]
    if unmasked == list(recorded):
        return None
    judged = ([text for command in texts for text in judged_texts(command)] for texts in (unmasked, recorded))
    reason, shown_reason = map(refusal_reason, judged)
    return None if reason == shown_reason else _CHECK_WORDS[reason]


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


# why: a later update of one step must not hide a command an earlier update reported, so only a repeat of its commands
# why: or an update without arguments of its own continues the earlier call. A call without a command may be an unread
# why: one, so an update of another tool never replaces it; only a call that named no tool can still get its name. Two
# why: lists can have the same masked text and only differ in the check of their words, and then neither is a repeat.
def _continues_call(previous: Mapping[str, Any], current: Mapping[str, Any]) -> bool:
    same_tool = current["tool"] in ("", previous["tool"])
    if commands := call_commands(previous):
        same_check = previous.get(UNMASKED_CHECK) == current.get(UNMASKED_CHECK)
        repeats = same_check and set(commands) <= set(call_commands(current))
        return repeats or (same_tool and not current["_carries_arguments"])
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
        retained = ("command", "further_commands", UNMASKED_CHECK)
        merged.update({key: previous[key] for key in retained if key in previous})
    merged["files"] = current["files"] or list(previous.get("files") or ())
    merged["argument_keys"] = sorted({*(previous.get("argument_keys") or ()), *(current.get("argument_keys") or ())})
    merged["_carries_arguments"] = bool(previous.get("_carries_arguments") or current.get("_carries_arguments"))
    _retain_measured_metrics(previous, current, merged)
    merged["kind"] = _merged_kind(previous, current, merged, classify_kind)
    return merged
