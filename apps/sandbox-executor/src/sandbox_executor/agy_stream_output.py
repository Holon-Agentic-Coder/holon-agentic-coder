import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from sandbox_executor.turn_telemetry import (
    TokenUsage,
    ToolCallStats,
    aggregate_token_usage,
    token_usage_from_mapping,
    tool_call_stats_from_agy_steps,
    tool_call_stats_from_mapping,
)

_AGY_EVENTS = frozenset({"init", "step_update", "result"})
_SINGLE_RESULT_KEYS = ("status", "response", "usage")


@dataclass(frozen=True)
class DecodedAgyOutput:
    text: str
    usage: TokenUsage | None = None
    error: str | None = None
    tool_call_stats: ToolCallStats | None = None


def _usage_of(container: Mapping[str, Any]) -> TokenUsage | None:
    usage = container.get("usage")
    return token_usage_from_mapping(usage) if isinstance(usage, Mapping) else None


def _extract_result_error(result: Mapping[str, Any]) -> str | None:
    error = result.get("error")
    if str(result.get("status", "")).upper() != "ERROR" or not isinstance(error, str) or not error.strip():
        return None
    return error.strip()


def _decode_result(result: Mapping[str, Any], fallback: DecodedAgyOutput) -> DecodedAgyOutput:
    response = result.get("response")
    usage = _usage_of(result)
    result_stats = tool_call_stats_from_mapping(result)
    return DecodedAgyOutput(
        text=response if isinstance(response, str) else fallback.text,
        usage=usage if usage is not None else fallback.usage,
        error=_extract_result_error(result),
        tool_call_stats=result_stats if result_stats is not None else fallback.tool_call_stats,
    )


def _decode_single_result_object(payload: Mapping[str, Any]) -> DecodedAgyOutput | None:
    if "event" in payload or not all(key in payload for key in _SINGLE_RESULT_KEYS):
        return None
    return _decode_result(payload, DecodedAgyOutput(text=""))


def _load_json_object(line: str) -> Mapping[str, Any] | None:
    try:
        payload = json.loads(line)
    except json.JSONDecodeError:
        return None
    return payload if isinstance(payload, Mapping) else None


def _parse_agy_ndjson_lines(stdout: str) -> list[Mapping[str, Any]] | None:
    events: list[Mapping[str, Any]] = []
    for line in filter(None, (raw.strip() for raw in stdout.splitlines())):
        event = _load_json_object(line)
        if event is None or event.get("event") not in _AGY_EVENTS:
            return None
        events.append(event)
    return events or None


def _payload_of(event: Mapping[str, Any]) -> Mapping[str, Any]:
    payload = event.get(event["event"])
    return payload if isinstance(payload, Mapping) else {}


def _response_delta(step: Mapping[str, Any]) -> str:
    delta = step.get("text_delta")
    return delta if step.get("step_type") == "agent_response" and isinstance(delta, str) else ""


def _done_step_usage(step: Mapping[str, Any]) -> TokenUsage | None:
    return _usage_of(step) if step.get("state") == "DONE" else None


def _decode_agy_events(events: list[Mapping[str, Any]]) -> DecodedAgyOutput:
    steps = [_payload_of(event) for event in events if event["event"] == "step_update"]
    results = [_payload_of(event) for event in events if event["event"] == "result"]
    streamed = DecodedAgyOutput(
        text="".join(_response_delta(step) for step in steps),
        usage=aggregate_token_usage(_done_step_usage(step) for step in steps),
        tool_call_stats=tool_call_stats_from_agy_steps(steps),
    )
    return _decode_result(results[-1], streamed) if results else streamed


def _decode_single_object(stripped: str) -> DecodedAgyOutput | None:
    if not (stripped.startswith("{") and stripped.endswith("}")):
        return None
    payload = _load_json_object(stripped)
    return _decode_single_result_object(payload) if payload is not None else None


def decode_agy_output(stdout: str) -> DecodedAgyOutput:
    stripped = stdout.strip()
    if not stripped:
        return DecodedAgyOutput(text=stdout)
    if (single := _decode_single_object(stripped)) is not None:
        return single
    if (events := _parse_agy_ndjson_lines(stdout)) is not None:
        return _decode_agy_events(events)
    return DecodedAgyOutput(text=stdout)


def stderr_with_agy_error(stderr: str, error: str | None) -> str:
    if not error or error in stderr:
        return stderr
    separator = "\n" if stderr and not stderr.endswith("\n") else ""
    return f"{stderr}{separator}{error}"
