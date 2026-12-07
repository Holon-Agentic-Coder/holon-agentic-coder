import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

_TOKEN_KEY_GROUPS = (
    ("input_tokens", "prompt_tokens", "promptTokenCount", "prompt_token_count"),
    ("output_tokens", "completion_tokens", "candidatesTokenCount", "candidates_token_count"),
    (
        "cached_tokens",
        "cache_read_input_tokens",
        "cache_read_tokens",
        "cached_input_tokens",
        "cachedContentTokenCount",
        "cached_content_token_count",
    ),
    ("total_tokens", "totalTokenCount", "total_token_count"),
    ("cache_write_tokens", "cache_creation_input_tokens"),
)
_USAGE_CONTAINER_KEYS = ("usage", "token_usage", "usageMetadata", "usage_metadata")
_TOKEN_KV_PATTERN = re.compile(r"\b(" + "|".join(k for g in _TOKEN_KEY_GROUPS for k in g) + r")\s*[:=]\s*([^\s,;}\]]+)")

_TOOL_CALL_KEY_GROUPS = (
    ("tool_call_count", "tool_calls", "toolCalls", "toolCallCount", "num_tool_calls"),
    (
        "tool_call_failure_count",
        "tool_call_failures",
        "failed_tool_calls",
        "toolCallFailureCount",
        "toolCallFailures",
        "failedToolCalls",
        "tool_errors",
        "toolErrors",
    ),
)
_TOOL_CALL_CONTAINER_KEYS = (
    "tool_call_stats",
    "tool_stats",
    "toolStats",
    "stats",
    "telemetry",
    "metrics",
    "usage",
    "summary",
)
_TOOL_CALL_KV_PATTERN = re.compile(
    r"\b(" + "|".join(k for g in _TOOL_CALL_KEY_GROUPS for k in g) + r")\s*[:=]\s*([^\s,;}\]]+)"
)

_AGY_TOOL_STEP_TYPES = frozenset(
    {"tool", "tool_call", "tool_use", "function_call", "mcp_tool_use", "command_execution"}
)
_AGY_TERMINAL_STATES = frozenset({"DONE", "COMPLETED", "ERROR", "FAILED", "CANCELLED"})
_FAILURE_STATES = frozenset({"ERROR", "FAILED"})
_CLAUDE_TOOL_CALL_TYPES = frozenset({"tool_use", "mcp_tool_use", "server_tool_use"})
_CLAUDE_TOOL_RESULT_TYPES = frozenset({"tool_result", "mcp_tool_result"})
_CODEX_TOOL_ITEM_TYPES = frozenset({"command_execution", "mcp_tool_call", "function_call", "tool_call"})


@dataclass(frozen=True)
class TokenUsage:
    input_tokens: int | None = None
    output_tokens: int | None = None
    cached_tokens: int | None = None
    total_tokens: int | None = None
    cache_write_tokens: int | None = None


@dataclass(frozen=True)
class ToolCallStats:
    tool_call_count: int | None = None
    tool_call_failure_count: int | None = None


def _non_negative_int(value: Any) -> int | None:
    return None if isinstance(value, bool) or not isinstance(value, int) or value < 0 else value


def _sum_optional_ints(values: Iterable[int | None]) -> int | None:
    present = [value for value in values if value is not None]
    return sum(present) if present else None


def token_usage_from_mapping(mapping: Mapping[str, Any]) -> TokenUsage | None:
    vals = tuple(
        next((v for k in group if (v := _non_negative_int(mapping.get(k))) is not None), None)
        for group in _TOKEN_KEY_GROUPS
    )
    return TokenUsage(*vals) if any(v is not None for v in vals) else None


def _decode_json_usage(raw: str) -> TokenUsage | None:
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, Mapping):
        return None
    for key in _USAGE_CONTAINER_KEYS:
        nested = payload.get(key)
        if isinstance(nested, Mapping) and (usage := token_usage_from_mapping(nested)) is not None:
            return usage
    return token_usage_from_mapping(payload)


def _usage_from_line(line: str) -> TokenUsage | None:
    stripped = line.strip()
    if not stripped:
        return None
    if stripped.startswith("{"):
        return _decode_json_usage(stripped)
    start, end = stripped.find("{"), stripped.rfind("}")
    if 0 <= start < end and (usage := _decode_json_usage(stripped[start : end + 1])) is not None:
        return usage
    values = {
        m.group(1): int(m.group(2))
        for m in _TOKEN_KV_PATTERN.finditer(stripped)
        if m.group(2).isascii() and m.group(2).isdigit()
    }
    return token_usage_from_mapping(values) if values else None


def parse_token_usage(*texts: str) -> TokenUsage | None:
    found: TokenUsage | None = None
    for text in texts:
        for line in (text or "").splitlines():
            if (usage := _usage_from_line(line)) is not None:
                found = usage
    return found


def aggregate_token_usage(usages: Iterable[TokenUsage | None]) -> TokenUsage | None:
    present = [usage for usage in usages if usage is not None]
    if not present:
        return None
    fields = (
        _sum_optional_ints(usage.input_tokens for usage in present),
        _sum_optional_ints(usage.output_tokens for usage in present),
        _sum_optional_ints(usage.cached_tokens for usage in present),
        _sum_optional_ints(usage.total_tokens for usage in present),
        _sum_optional_ints(usage.cache_write_tokens for usage in present),
    )
    return TokenUsage(*fields) if any(value is not None for value in fields) else None


def _tool_call_stats_from_mapping(mapping: Mapping[str, Any]) -> ToolCallStats | None:
    vals = tuple(
        next((v for k in group if (v := _non_negative_int(mapping.get(k))) is not None), None)
        for group in _TOOL_CALL_KEY_GROUPS
    )
    return ToolCallStats(*vals) if any(v is not None for v in vals) else None


def _direct_or_container_tool_call_stats(mapping: Mapping[str, Any]) -> ToolCallStats | None:
    for key in _TOOL_CALL_CONTAINER_KEYS:
        nested = mapping.get(key)
        if isinstance(nested, Mapping) and (stats := _tool_call_stats_from_mapping(nested)) is not None:
            return stats
    return _tool_call_stats_from_mapping(mapping)


def tool_call_stats_from_mapping(mapping: Mapping[str, Any]) -> ToolCallStats | None:
    if (stats := _direct_or_container_tool_call_stats(mapping)) is not None:
        return stats
    result = mapping.get("result")
    return _direct_or_container_tool_call_stats(result) if isinstance(result, Mapping) else None


def _load_json_mapping(raw: str) -> Mapping[str, Any] | None:
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return None
    return payload if isinstance(payload, Mapping) else None


def _decode_json_tool_call_stats(raw: str) -> ToolCallStats | None:
    payload = _load_json_mapping(raw)
    return tool_call_stats_from_mapping(payload) if payload is not None else None


def _tool_call_stats_from_line(line: str) -> ToolCallStats | None:
    stripped = line.strip()
    if not stripped:
        return None
    if stripped.startswith("{"):
        return _decode_json_tool_call_stats(stripped)
    start, end = stripped.find("{"), stripped.rfind("}")
    if 0 <= start < end and (stats := _decode_json_tool_call_stats(stripped[start : end + 1])) is not None:
        return stats
    values = {
        m.group(1): int(m.group(2))
        for m in _TOOL_CALL_KV_PATTERN.finditer(stripped)
        if m.group(2).isascii() and m.group(2).isdigit()
    }
    return _tool_call_stats_from_mapping(values) if values else None


def _has_error_value(value: Any) -> bool:
    return bool(value.strip()) if isinstance(value, str) else bool(value)


def _is_tool_failure(mapping: Mapping[str, Any]) -> bool:
    if mapping.get("is_error") is True or _has_error_value(mapping.get("error")):
        return True
    for key in ("state", "status"):
        label = mapping.get(key)
        if isinstance(label, str) and label.upper() in _FAILURE_STATES:
            return True
    for key in ("exit_code", "returncode"):
        code = mapping.get(key)
        if not isinstance(code, bool) and isinstance(code, int) and code != 0:
            return True
    return False


def _agy_step_key(step: Mapping[str, Any]) -> tuple[str, int | str] | None:
    step_index = step.get("step_index")
    if not isinstance(step_index, bool) and isinstance(step_index, int):
        return ("index", step_index)
    for field in ("step_id", "call_id"):
        ident = step.get(field)
        if isinstance(ident, str) and ident:
            return (field, ident)
    return None


def _is_countable_unkeyed_agy_step(step: Mapping[str, Any]) -> bool:
    state = step.get("state")
    return state in (None, "") or (isinstance(state, str) and state.upper() in _AGY_TERMINAL_STATES)


def _is_agy_tool_step(step: Mapping[str, Any]) -> bool:
    if (step_type := step.get("step_type")) not in (None, ""):
        return isinstance(step_type, str) and step_type in _AGY_TOOL_STEP_TYPES
    name = step.get("tool_name")
    return isinstance(step.get("tool_info"), Mapping) or (isinstance(name, str) and bool(name.strip()))


def tool_call_stats_from_agy_steps(steps: Iterable[Mapping[str, Any]]) -> ToolCallStats | None:
    keyed_failures: dict[tuple[str, int | str], bool] = {}
    unkeyed_calls, unkeyed_failures = 0, 0
    for step in steps:
        if not _is_agy_tool_step(step):
            continue
        tool_info = step.get("tool_info")
        failed = _is_tool_failure(step) or (isinstance(tool_info, Mapping) and _is_tool_failure(tool_info))
        if (key := _agy_step_key(step)) is not None:
            keyed_failures[key] = keyed_failures.get(key, False) or failed
        elif _is_countable_unkeyed_agy_step(step):
            unkeyed_calls += 1
            unkeyed_failures += int(failed)
    calls = len(keyed_failures) + unkeyed_calls
    failures = sum(1 for failed in keyed_failures.values() if failed) + unkeyed_failures
    return ToolCallStats(tool_call_count=calls, tool_call_failure_count=failures) if (calls or failures) else None


def _message_content_blocks(payload: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    message = payload.get("message")
    content = message.get("content") if isinstance(message, Mapping) else None
    if not isinstance(content, list):
        return []
    return [block for block in content if isinstance(block, Mapping)]


def _count_claude_tool_call(block: Mapping[str, Any], seen_ids: set[str]) -> int:
    if block.get("type") not in _CLAUDE_TOOL_CALL_TYPES:
        return 0
    call_id = block.get("id")
    if isinstance(call_id, str) and call_id:
        if call_id in seen_ids:
            return 0
        seen_ids.add(call_id)
    return 1


def _claude_event_delta(payload: Mapping[str, Any], seen_ids: set[str]) -> tuple[int, int]:
    event_type = payload.get("type")
    if event_type == "assistant":
        return (sum(_count_claude_tool_call(block, seen_ids) for block in _message_content_blocks(payload)), 0)
    if event_type == "user":
        failures = sum(
            1
            for block in _message_content_blocks(payload)
            if block.get("type") in _CLAUDE_TOOL_RESULT_TYPES and block.get("is_error") is True
        )
        return (0, failures)
    if event_type == "content_block_start":
        block = payload.get("content_block")
        return (_count_claude_tool_call(block, seen_ids), 0) if isinstance(block, Mapping) else (0, 0)
    if event_type in _CLAUDE_TOOL_CALL_TYPES:
        return (_count_claude_tool_call(payload, seen_ids), 0)
    if event_type in _CLAUDE_TOOL_RESULT_TYPES:
        return (0, 1 if payload.get("is_error") is True else 0)
    return (0, 0)


def _codex_event_delta(payload: Mapping[str, Any]) -> tuple[int, int]:
    if payload.get("type") != "item.completed":
        return (0, 0)
    item = payload.get("item")
    if not isinstance(item, Mapping) or item.get("type") not in _CODEX_TOOL_ITEM_TYPES:
        return (0, 0)
    return (1, int(_is_tool_failure(item)))


def _parse_stream_tool_call_stats(texts: tuple[str, ...]) -> ToolCallStats | None:
    agy_steps: list[Mapping[str, Any]] = []
    claude_seen_ids: set[str] = set()
    calls = 0
    failures = 0
    for text in texts:
        for raw_line in (text or "").splitlines():
            stripped = raw_line.strip()
            if not stripped.startswith("{") or (payload := _load_json_mapping(stripped)) is None:
                continue
            if payload.get("event") == "step_update" and isinstance(step := payload.get("step_update"), Mapping):
                agy_steps.append(step)
                continue
            claude_calls, claude_failures = _claude_event_delta(payload, claude_seen_ids)
            codex_calls, codex_failures = _codex_event_delta(payload)
            calls += claude_calls + codex_calls
            failures += claude_failures + codex_failures
    if (agy_stats := tool_call_stats_from_agy_steps(agy_steps)) is not None:
        calls += agy_stats.tool_call_count or 0
        failures += agy_stats.tool_call_failure_count or 0
    return ToolCallStats(tool_call_count=calls, tool_call_failure_count=failures) if (calls or failures) else None


def parse_tool_call_stats(*texts: str) -> ToolCallStats | None:
    found: ToolCallStats | None = None
    for text in texts:
        for line in (text or "").splitlines():
            if (stats := _tool_call_stats_from_line(line)) is not None:
                found = stats
    return found if found is not None else _parse_stream_tool_call_stats(texts)


def aggregate_tool_call_stats(stats: Iterable[ToolCallStats | None]) -> ToolCallStats | None:
    present = [item for item in stats if item is not None]
    if not present:
        return None
    fields = (
        _sum_optional_ints(item.tool_call_count for item in present),
        _sum_optional_ints(item.tool_call_failure_count for item in present),
    )
    return ToolCallStats(*fields) if any(value is not None for value in fields) else None
