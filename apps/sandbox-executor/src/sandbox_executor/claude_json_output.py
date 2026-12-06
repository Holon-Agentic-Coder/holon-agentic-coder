import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from sandbox_executor.turn_telemetry import TokenUsage

_MODEL_USAGE_KEYS = ("inputTokens", "outputTokens", "cacheReadInputTokens", "cacheCreationInputTokens")
_USAGE_BLOCK_KEYS = ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")


@dataclass(frozen=True)
class DecodedClaudeOutput:
    text: str
    usage: TokenUsage | None = None
    stop_reason: str | None = None
    error: str | None = None


def _count(value: Any) -> int | None:
    return None if isinstance(value, bool) or not isinstance(value, int) or value < 0 else value


def _sum_counts(values: list[int | None]) -> int | None:
    present = [value for value in values if value is not None]
    return sum(present) if present else None


def _token_usage_of(counts: tuple[int | None, ...]) -> TokenUsage | None:
    if all(count is None for count in counts):
        return None
    input_tokens, output_tokens, cache_read, cache_write = counts
    return TokenUsage(
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cached_tokens=cache_read,
        total_tokens=_sum_counts(list(counts)),
        cache_write_tokens=cache_write,
    )


def _usage_from_model_usage(model_usage: Any) -> TokenUsage | None:
    if not isinstance(model_usage, Mapping):
        return None
    per_model = [usage for usage in model_usage.values() if isinstance(usage, Mapping)]
    if not per_model:
        return None
    counts = tuple(_sum_counts([_count(usage.get(key)) for usage in per_model]) for key in _MODEL_USAGE_KEYS)
    return _token_usage_of(counts)


def _usage_from_usage_block(usage: Any) -> TokenUsage | None:
    if not isinstance(usage, Mapping):
        return None
    counts = tuple(_count(usage.get(key)) for key in _USAGE_BLOCK_KEYS)
    return _token_usage_of(counts)


def _load_result_object(stdout: str) -> Mapping[str, Any] | None:
    stripped = stdout.strip()
    if not (stripped.startswith("{") and stripped.endswith("}")):
        return None
    try:
        payload = json.loads(stripped)
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, Mapping) or payload.get("type") != "result":
        return None
    return payload if "result" in payload or "is_error" in payload else None


def _error_text(payload: Mapping[str, Any], text: str) -> str | None:
    if payload.get("is_error") is not True:
        return None
    if text.strip():
        return text.strip()
    subtype = payload.get("subtype")
    return subtype if isinstance(subtype, str) and subtype else None


def decode_claude_json_output(stdout: str) -> DecodedClaudeOutput | None:
    payload = _load_result_object(stdout)
    if payload is None:
        return None
    result = payload.get("result")
    text = result if isinstance(result, str) else ""
    stop_reason = payload.get("stop_reason")
    usage = _usage_from_model_usage(payload.get("modelUsage"))
    return DecodedClaudeOutput(
        text=text,
        usage=usage if usage is not None else _usage_from_usage_block(payload.get("usage")),
        stop_reason=stop_reason if isinstance(stop_reason, str) and stop_reason else None,
        error=_error_text(payload, text),
    )
