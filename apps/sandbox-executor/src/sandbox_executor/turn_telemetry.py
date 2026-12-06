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


def _decode_json_tool_call_stats(raw: str) -> ToolCallStats | None:
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, Mapping):
        return None
    for key in _TOOL_CALL_CONTAINER_KEYS:
        nested = payload.get(key)
        if isinstance(nested, Mapping) and (stats := _tool_call_stats_from_mapping(nested)) is not None:
            return stats
    return _tool_call_stats_from_mapping(payload)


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


def parse_tool_call_stats(*texts: str) -> ToolCallStats | None:
    found: ToolCallStats | None = None
    for text in texts:
        for line in (text or "").splitlines():
            if (stats := _tool_call_stats_from_line(line)) is not None:
                found = stats
    return found


def aggregate_tool_call_stats(stats: Iterable[ToolCallStats | None]) -> ToolCallStats | None:
    present = [item for item in stats if item is not None]
    if not present:
        return None
    fields = (
        _sum_optional_ints(item.tool_call_count for item in present),
        _sum_optional_ints(item.tool_call_failure_count for item in present),
    )
    return ToolCallStats(*fields) if any(value is not None for value in fields) else None
