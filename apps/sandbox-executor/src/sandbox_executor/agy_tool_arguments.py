from __future__ import annotations

import contextlib
import json
from collections.abc import Callable, Mapping, Sequence
from typing import Any

COMMAND_KEYS = ("command", "cmd", "CommandLine", "command_line")
FILE_KEYS = ("path", "Path", "file_path", "target_file", "TargetFile", "AbsolutePath", "filename")
_FILE_COLLECTIONS = ("files", "paths", "changes")
_ARG_CONTAINERS = ("input", "parameters", "arguments", "args", "params", "tool_input")
_NESTED_ENVELOPES = ("tool_info", "function", "tool_call", "call")
_METADATA_KEYS = frozenset(
    {
        "event",
        "type",
        "id",
        "step_index",
        "step_type",
        "step_id",
        "call_id",
        "tool_name",
        "name",
        "state",
        "status",
        "duration_seconds",
        "elapsed_seconds",
        "duration_ms",
        "started_at",
        "start_time",
        "ended_at",
        "end_time",
        "exit_code",
        "returncode",
        "is_error",
        "passed",
        "output",
        "result",
        "content",
        "text_delta",
        "usage",
        "error",
        *_ARG_CONTAINERS,
        *_NESTED_ENVELOPES,
    }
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


def argument_mappings(raw: Mapping[str, Any]) -> tuple[Mapping[str, Any], ...]:
    envelopes = [mapping for key in _NESTED_ENVELOPES if (mapping := _mapping_or_json(raw.get(key)))]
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


def extract_tool_command(raw: Mapping[str, Any], extra: Mapping[str, Any] | None = None) -> str:
    sources = (*argument_mappings(raw), extra) if extra else argument_mappings(raw)
    for mapping in sources:
        for key in COMMAND_KEYS:
            value = mapping.get(key)
            if isinstance(value, str) and value.strip():
                return value
    return ""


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
    # why: only key names are collected so unreadable steps expose the unknown spelling without ever leaking values.
    keys: set[str] = set()
    envelopes = [mapping for key in _NESTED_ENVELOPES if (mapping := _mapping_or_json(raw.get(key)))]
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
    classify_kind: Callable[[str, str], str] | None,
) -> Any:
    if classify_kind is not None and (merged["command"] or merged["tool"]):
        return classify_kind(merged["tool"] or "shell", merged["command"])
    retained_command = not current.get("command") and bool(previous.get("command"))
    retained_tool = not current.get("tool") and bool(previous.get("tool"))
    return previous.get("kind", current.get("kind")) if retained_command or retained_tool else current.get("kind")


def merge_step_tool_call(
    previous: Mapping[str, Any] | None,
    current: dict[str, Any],
    classify_kind: Callable[[str, str], str] | None = None,
) -> dict[str, Any]:
    if previous is None:
        return current
    merged = dict(current)
    merged["tool"] = current["tool"] or str(previous.get("tool") or "")
    merged["command"] = current["command"] or str(previous.get("command") or "")
    merged["files"] = current["files"] or list(previous.get("files") or ())
    merged["argument_keys"] = sorted({*(previous.get("argument_keys") or ()), *(current.get("argument_keys") or ())})
    _retain_measured_metrics(previous, current, merged)
    merged["kind"] = _merged_kind(previous, current, merged, classify_kind)
    return merged
