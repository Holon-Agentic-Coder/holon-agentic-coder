import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from sandbox_executor.turn_telemetry import TokenUsage

_MODEL_USAGE_KEYS = ("inputTokens", "outputTokens", "cacheReadInputTokens", "cacheCreationInputTokens")
_USAGE_BLOCK_KEYS = ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
_HOOK_SUBTYPES = frozenset({"hook_started", "hook_progress", "hook_response"})


@dataclass(frozen=True)
class DecodedClaudeOutput:
    text: str
    usage: TokenUsage | None = None
    stop_reason: str | None = None
    error: str | None = None
    stated_error: str | None = None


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


def _json_object(text: str) -> Mapping[str, Any] | None:
    stripped = text.strip()
    if not (stripped.startswith("{") and stripped.endswith("}")):
        return None
    try:
        payload = json.loads(stripped)
    except json.JSONDecodeError:
        return None
    return payload if isinstance(payload, Mapping) else None


def _is_result(payload: Mapping[str, Any]) -> bool:
    return payload.get("type") == "result" and ("result" in payload or "is_error" in payload)


def _is_hook_event(event: Mapping[str, Any] | None) -> bool:
    return event is not None and event.get("type") == "system" and event.get("subtype") in _HOOK_SUBTYPES


def _event_stream(stdout: str) -> list[Mapping[str, Any]]:
    # why: JSON strings may hold a raw U+2028, which str.splitlines would take for the end of an event.
    lines = [line for line in stdout.split("\n") if line.strip()]
    # why: the CLI reports SessionStart hooks before its init event.
    opening = next((event for event in map(_json_object, lines) if not _is_hook_event(event)), None)
    if opening is None or (opening.get("type"), opening.get("subtype")) != ("system", "init"):
        return []
    return [event for event in map(_json_object, lines) if event is not None]


def _assistant_text(events: list[Mapping[str, Any]]) -> str:
    texts: list[str] = []
    for event in events:
        message = event.get("message")
        if event.get("type") != "assistant" or not isinstance(message, Mapping):
            continue
        content = message.get("content")
        blocks = [block for block in content if isinstance(block, Mapping)] if isinstance(content, list) else []
        texts.extend(str(block.get("text") or "") for block in blocks if block.get("type") == "text")
    return "\n".join(text for text in texts if text)


def _stated_error(payload: Mapping[str, Any], text: str) -> str | None:
    if payload.get("is_error") is not True:
        return None
    error = payload.get("error")
    if isinstance(error, str) and error.strip():
        return error.strip()
    return text.strip() or None


def _error_subtype(payload: Mapping[str, Any]) -> str | None:
    subtype = payload.get("subtype")
    return subtype if payload.get("is_error") is True and isinstance(subtype, str) and subtype else None


def extract_claude_error(text: str) -> str | None:
    decoded = decode_claude_json_output(text)
    if decoded is not None:
        return decoded.stated_error
    for line in reversed(text.splitlines()):
        decoded_line = decode_claude_json_output(line)
        if decoded_line is not None:
            return decoded_line.stated_error
    return None


def decode_claude_json_output(stdout: str) -> DecodedClaudeOutput | None:
    single = _json_object(stdout)
    if single is not None and _is_result(single):
        return _decoded_result(single)
    events = _event_stream(stdout)
    if not events:
        return None
    results = [event for event in events if _is_result(event)]
    return _decoded_result(results[-1]) if results else DecodedClaudeOutput(text=_assistant_text(events))


def _decoded_result(payload: Mapping[str, Any]) -> DecodedClaudeOutput:
    result = payload.get("result")
    text = result if isinstance(result, str) else ""
    stop_reason = payload.get("stop_reason")
    usage = _usage_from_model_usage(payload.get("modelUsage"))
    stated_error = _stated_error(payload, text)
    return DecodedClaudeOutput(
        text=text,
        usage=usage if usage is not None else _usage_from_usage_block(payload.get("usage")),
        stop_reason=stop_reason if isinstance(stop_reason, str) and stop_reason else None,
        # why: a result that states no message still failed, and its subtype is all that names the failure.
        error=stated_error or _error_subtype(payload),
        stated_error=stated_error,
    )
