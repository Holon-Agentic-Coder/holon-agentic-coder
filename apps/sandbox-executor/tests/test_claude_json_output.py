from __future__ import annotations

import json

import pytest
from sandbox_executor.claude_json_output import DecodedClaudeOutput, decode_claude_json_output
from sandbox_executor.turn_telemetry import TokenUsage

CLAUDE_RESULT_STDOUT = (
    '{"type":"result","subtype":"success","is_error":false,"result":"OK","stop_reason":"end_turn",'
    '"num_turns":1,"session_id":"00000000-0000-0000-0000-000000000000",'
    '"usage":{"input_tokens":2,"cache_creation_input_tokens":10929,"cache_read_input_tokens":11950,'
    '"output_tokens":4},"modelUsage":{"claude-haiku-5-5":{"inputTokens":2,"outputTokens":4,'
    '"cacheReadInputTokens":11950,"cacheCreationInputTokens":10929}}}'
)
FIXTURE_USAGE = TokenUsage(
    input_tokens=2, output_tokens=4, cached_tokens=11950, total_tokens=22885, cache_write_tokens=10929
)


def test_success_object_decodes_text_usage_and_stop_reason() -> None:
    decoded = decode_claude_json_output(CLAUDE_RESULT_STDOUT + "\n")
    assert decoded == DecodedClaudeOutput(text="OK", usage=FIXTURE_USAGE, stop_reason="end_turn", error=None)


def test_model_usage_sums_across_models_and_wins_over_usage_block() -> None:
    payload = json.loads(CLAUDE_RESULT_STDOUT)
    payload["modelUsage"]["claude-opus-5-5"] = {
        "inputTokens": 100,
        "outputTokens": 50,
        "cacheReadInputTokens": 0,
        "cacheCreationInputTokens": 20,
    }
    decoded = decode_claude_json_output(json.dumps(payload))
    assert decoded is not None
    assert decoded.usage == TokenUsage(
        input_tokens=102, output_tokens=54, cached_tokens=11950, total_tokens=23055, cache_write_tokens=10949
    )


def test_usage_only_object_decodes_empty_text_and_usage_block() -> None:
    stdout = json.dumps(
        {"type": "result", "is_error": False, "usage": {"input_tokens": 7, "output_tokens": 3}},
    )
    decoded = decode_claude_json_output(stdout)
    assert decoded == DecodedClaudeOutput(
        text="", usage=TokenUsage(input_tokens=7, output_tokens=3, total_tokens=10), stop_reason=None, error=None
    )


def test_error_result_keeps_text_and_reports_it_as_error() -> None:
    stdout = json.dumps(
        {
            "type": "result",
            "subtype": "success",
            "is_error": True,
            "result": "Claude AI usage limit reached|1765000000",
        }
    )
    decoded = decode_claude_json_output(stdout)
    assert decoded is not None
    assert decoded.text == "Claude AI usage limit reached|1765000000"
    assert decoded.error == "Claude AI usage limit reached|1765000000"
    assert decoded.usage is None


def test_error_result_without_text_reports_subtype() -> None:
    stdout = json.dumps({"type": "result", "subtype": "error_max_turns", "is_error": True})
    decoded = decode_claude_json_output(stdout)
    assert decoded is not None
    assert decoded.error == "error_max_turns"


@pytest.mark.parametrize(
    "stdout",
    [
        "plain answer\n",
        "",
        '{"event":"init","init":{}}\n{"event":"result","result":{"status":"OK","response":"OK"}}\n',
        '{"status":"OK","response":"OK","usage":{"input_tokens":1,"output_tokens":1}}',
        '{"result":"OK","is_error":false}',
        '{"type":"result","usage":{"input_tokens":30,"output_tokens":4}}',
        '[{"type":"result","result":"OK"}]',
        '{"type":"result","result":"OK",}',
        CLAUDE_RESULT_STDOUT[: len(CLAUDE_RESULT_STDOUT) // 2],
    ],
)
def test_non_claude_result_stdout_is_not_decoded(stdout: str) -> None:
    assert decode_claude_json_output(stdout) is None


INIT_EVENT = {"type": "system", "subtype": "init", "session_id": "s-1"}
FILE_CONTENT_EVENT = {
    "type": "user",
    "session_id": "s-1",
    "message": {"content": [{"type": "tool_result", "tool_use_id": "t1", "content": "usage limit reached"}]},
}


def _assistant_event(*blocks: dict[str, str]) -> dict[str, object]:
    return {"type": "assistant", "session_id": "s-1", "message": {"content": list(blocks)}}


def _stream(*events: dict[str, object]) -> str:
    return "".join(json.dumps(event, ensure_ascii=False) + "\n" for event in events)


def test_event_stream_decodes_to_the_same_output_as_the_single_object() -> None:
    stream = _stream(INIT_EVENT, _assistant_event({"type": "text", "text": "Working."}), FILE_CONTENT_EVENT)
    decoded = decode_claude_json_output(stream + CLAUDE_RESULT_STDOUT + "\n")
    assert decoded == decode_claude_json_output(CLAUDE_RESULT_STDOUT)
    assert decoded == DecodedClaudeOutput(text="OK", usage=FIXTURE_USAGE, stop_reason="end_turn", error=None)


def test_event_stream_error_result_keeps_its_error() -> None:
    result = {"type": "result", "is_error": True, "result": "Claude AI usage limit reached|1765000000"}
    decoded = decode_claude_json_output(_stream(INIT_EVENT, result))
    assert decoded is not None
    assert decoded.error == "Claude AI usage limit reached|1765000000"


def test_event_stream_after_a_session_start_hook_is_decoded() -> None:
    hook = {"type": "system", "subtype": "hook_started", "session_id": "s-1"}
    decoded = decode_claude_json_output(_stream(hook, INIT_EVENT) + CLAUDE_RESULT_STDOUT)
    assert decoded == decode_claude_json_output(CLAUDE_RESULT_STDOUT)


def test_event_stream_without_a_result_gives_only_the_assistant_text() -> None:
    first = _assistant_event({"type": "text", "text": "Reading\u2028the diff."}, {"type": "tool_use", "id": "t1"})
    second = _assistant_event({"type": "text", "text": "Still reading."})
    decoded = decode_claude_json_output(_stream(INIT_EVENT, first, FILE_CONTENT_EVENT, second) + '{"type":"assis')
    assert decoded == DecodedClaudeOutput(text="Reading\u2028the diff.\nStill reading.")


@pytest.mark.parametrize("opening", ["The run printed:\n", '{"type":"message"}\n', '{"type":"system"}\n'])
def test_result_line_outside_an_event_stream_is_not_decoded(opening: str) -> None:
    assert decode_claude_json_output(opening + CLAUDE_RESULT_STDOUT) is None


def test_decoded_output_does_not_carry_session_id() -> None:
    decoded = decode_claude_json_output(CLAUDE_RESULT_STDOUT)
    assert decoded is not None
    assert not hasattr(decoded, "session_id")
    assert "session_id" not in repr(decoded)
