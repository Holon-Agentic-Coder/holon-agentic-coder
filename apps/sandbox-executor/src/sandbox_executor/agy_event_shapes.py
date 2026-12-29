from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Any

from sandbox_executor.redaction import redact_command_args

MASKED_KEY = "<masked>"
MAX_EVENT_KINDS = 32
MAX_SHAPE_DEPTH = 6
MAX_SAMPLE_KEYS = 64
_PLAIN_IDENTIFIER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")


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
