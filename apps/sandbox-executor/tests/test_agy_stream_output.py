from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from sandbox_executor.agy_stream_output import DecodedAgyOutput, decode_agy_output, stderr_with_agy_error
from sandbox_executor.flow_observability import build_turn_record
from sandbox_executor.turn_telemetry import TokenUsage, ToolCallStats
from sandbox_executor.turns import TurnResult

RECORDED_USAGE = {
    "input_tokens": 19195,
    "output_tokens": 21,
    "thinking_tokens": 19,
    "cache_read_tokens": 0,
    "total_tokens": 19216,
}


def _decoded(*events: dict[str, object]) -> DecodedAgyOutput:
    stdout = "".join(json.dumps(event) + "\n" for event in events)
    decoded = decode_agy_output(stdout)
    assert decoded.text != stdout, "the event stream passed through undecoded"
    return decoded


def _init_event() -> dict[str, object]:
    return {"event": "init", "init": {"conversation_id": "c-1"}}


def _step(state: str, step_type: str, text_delta: str = "", usage: dict[str, int] | None = None) -> dict[str, object]:
    step: dict[str, object] = {"step_index": 0, "state": state, "step_type": step_type, "text_delta": text_delta}
    if usage is not None:
        step["usage"] = usage
    return {"event": "step_update", "step_update": step}


def _result(status: str, response: str, usage: dict[str, int], error: str | None = None) -> dict[str, object]:
    result: dict[str, object] = {
        "conversation_id": "c-1",
        "status": status,
        "response": response,
        "duration_seconds": 3.29,
        "num_turns": 1,
        "usage": usage,
    }
    if error is not None:
        result["error"] = error
    return {"event": "result", "result": result}


def test_success_stream_returns_result_response_and_usage() -> None:
    decoded = _decoded(
        _init_event(),
        _step("ACTIVE", "agent_response", "OK"),
        _result("SUCCESS", "OK\n", RECORDED_USAGE),
    )
    assert decoded == DecodedAgyOutput(
        text="OK\n",
        usage=TokenUsage(input_tokens=19195, output_tokens=21, cached_tokens=0, total_tokens=19216),
    )


def test_success_stream_maps_cache_read_tokens_to_cached_tokens() -> None:
    decoded = _decoded(_result("SUCCESS", "done", {**RECORDED_USAGE, "cache_read_tokens": 4096}))
    assert decoded.usage is not None
    assert decoded.usage.cached_tokens == 4096
    assert decoded.error is None


def test_single_json_object_is_decoded() -> None:
    payload = {"status": "SUCCESS", "response": "answer", "usage": {**RECORDED_USAGE, "cache_read_tokens": 12}}
    decoded = decode_agy_output(json.dumps(payload, indent=2) + "\n")
    assert decoded == DecodedAgyOutput(
        text="answer",
        usage=TokenUsage(input_tokens=19195, output_tokens=21, cached_tokens=12, total_tokens=19216),
    )


def test_stopped_stream_concatenates_deltas_and_sums_done_step_usage() -> None:
    decoded = _decoded(
        _init_event(),
        _step("ACTIVE", "agent_response", "Hello, "),
        _step("ACTIVE", "tool_call", "ignored"),
        _step("DONE", "agent_response", "world", {"input_tokens": 100, "output_tokens": 5, "cache_read_tokens": 10}),
        _step("DONE", "tool_call", usage={"input_tokens": 50, "output_tokens": 3, "cache_read_tokens": 0}),
        _step("ACTIVE", "agent_response", "!", {"input_tokens": 999}),
    )
    assert decoded == DecodedAgyOutput(
        text="Hello, world!",
        usage=TokenUsage(input_tokens=150, output_tokens=8, cached_tokens=10),
        tool_call_stats=ToolCallStats(tool_call_count=1, tool_call_failure_count=0),
    )


def test_error_result_returns_error_text() -> None:
    decoded = _decoded(_init_event(), _result("ERROR", "", RECORDED_USAGE, error=" error: invalid model selection \n"))
    assert decoded.text == ""
    assert decoded.usage is not None
    assert decoded.error == "error: invalid model selection"


def test_single_json_error_object_returns_error_text() -> None:
    payload = {"status": "error", "response": None, "usage": {}, "error": "quota exhausted"}
    assert decode_agy_output(json.dumps(payload)) == DecodedAgyOutput(text="", error="quota exhausted")


@pytest.mark.parametrize(
    "stdout",
    [
        "plain assistant text\nsecond line\n",
        '{"type":"result","result":"done","usage":{"input_tokens":3}}\n',
        '{"type":"assistant","text":"hi"}\n{"type":"result","result":"hi"}\n',
        '{"status":"SUCCESS","response":"x"}',
        "",
        "   \n\t",
    ],
)
def test_non_agy_stdout_passes_through_unchanged(stdout: str) -> None:
    assert decode_agy_output(stdout) == DecodedAgyOutput(text=stdout)


@pytest.mark.parametrize(
    "stdout",
    [
        '{"event":"init","init":{}}\n{"event":"step_update","step_update":{"text_del',
        '{"event":"init","init":{}}\nnot json at all\n',
        '{"event":"init","init":{}}\n{"event":"unknown"}\n',
        '{"event":"step_update"}\n[1, 2]\n',
    ],
)
def test_malformed_or_partial_lines_pass_through_unchanged(stdout: str) -> None:
    assert decode_agy_output(stdout) == DecodedAgyOutput(text=stdout)


@pytest.mark.parametrize(
    ("stderr", "error", "expected"),
    [
        ("", "boom", "boom"),
        ("log line", "boom", "log line\nboom"),
        ("log line\n", "boom", "log line\nboom"),
        ("error: boom\n", "boom", "error: boom\n"),
        ("log line", None, "log line"),
    ],
)
def test_stderr_with_agy_error_appends_only_missing_error(stderr: str, error: str | None, expected: str) -> None:
    assert stderr_with_agy_error(stderr, error) == expected


def test_decode_agy_output_deduplicates_and_tallies_tool_step_failures() -> None:
    decoded = _decoded(
        _init_event(),
        {"event": "step_update", "step_update": {"step_index": 0, "state": "ACTIVE", "step_type": "tool_call"}},
        {"event": "step_update", "step_update": {"step_index": 0, "state": "DONE", "step_type": "tool_call"}},
        {"event": "step_update", "step_update": {"step_index": 1, "state": "ACTIVE", "step_type": "command_execution"}},
        {"event": "step_update", "step_update": {"step_index": 1, "state": "ERROR", "step_type": "command_execution"}},
        {
            "event": "step_update",
            "step_update": {"step_index": 2, "state": "DONE", "step_type": "mcp_tool_use", "status": "FAILED"},
        },
        {
            "event": "step_update",
            "step_update": {"step_index": 3, "state": "DONE", "step_type": "tool_use", "is_error": True},
        },
        {
            "event": "step_update",
            "step_update": {"step_index": 4, "state": "DONE", "step_type": "function_call", "exit_code": 2},
        },
        _result("SUCCESS", "done\n", RECORDED_USAGE),
    )
    assert decoded.text == "done\n"
    assert decoded.tool_call_stats == ToolCallStats(tool_call_count=5, tool_call_failure_count=4)


def test_decode_agy_output_returns_none_tool_call_stats_without_tool_steps() -> None:
    response_only = _decoded(
        _init_event(),
        _step("ACTIVE", "agent_response", "hi"),
        _step("DONE", "thinking", "hmm"),
        _result("SUCCESS", "hi\n", RECORDED_USAGE),
    )
    assert response_only.tool_call_stats is None
    assert decode_agy_output("plain text\n").tool_call_stats is None


def test_decode_agy_output_prefers_explicit_result_tool_call_stats() -> None:
    result_event = _result("SUCCESS", "done\n", RECORDED_USAGE)
    assert isinstance(result_event["result"], dict)
    result_event["result"]["tool_call_count"] = 9
    result_event["result"]["tool_call_failure_count"] = 2
    decoded = _decoded(
        _init_event(),
        {"event": "step_update", "step_update": {"step_index": 0, "state": "DONE", "step_type": "tool_call"}},
        result_event,
    )
    assert decoded.tool_call_stats == ToolCallStats(tool_call_count=9, tool_call_failure_count=2)


def _tool_step(
    step_index: int,
    state: str,
    tool_name: str,
    tool_info: dict[str, object],
    step_type: str | None = "tool",
) -> dict[str, object]:
    step: dict[str, object] = {
        "step_index": step_index,
        "state": state,
        "tool_name": tool_name,
        "tool_info": tool_info,
    }
    if step_type is not None:
        step["step_type"] = step_type
    return {"event": "step_update", "step_update": step}


def test_decode_agy_1_5_25_stream_counts_tool_steps_and_nested_tool_info_failures() -> None:
    decoded = _decoded(
        _init_event(),
        _step("DONE", "thinking", "inspecting workspace"),
        _tool_step(1, "ACTIVE", "read_file", {"name": "read_file", "parameters": {"path": "README.md"}}),
        _tool_step(
            1,
            "DONE",
            "read_file",
            {
                "name": "read_file",
                "parameters": {"path": "README.md"},
                "output": "ok",
                "error": "",
                "is_error": False,
                "exit_code": 0,
                "status": "OK",
            },
        ),
        _tool_step(2, "ACTIVE", "run_command", {"name": "run_command", "parameters": {"cmd": "false"}}),
        _tool_step(2, "ERROR", "run_command", {"name": "run_command", "output": ""}),
        _tool_step(3, "DONE", "read_file", {"name": "read_file", "error": "ENOENT"}),
        _tool_step(4, "DONE", "read_file", {"name": "read_file", "error": {"code": "EACCES"}}),
        _tool_step(5, "DONE", "edit_file", {"name": "edit_file", "is_error": True}),
        _tool_step(6, "DONE", "run_command", {"name": "run_command", "status": "FAILED"}),
        _tool_step(7, "DONE", "run_command", {"name": "run_command", "exit_code": 1}),
        _tool_step(8, "DONE", "run_command", {"name": "run_command", "returncode": 2}),
        _tool_step(9, "DONE", "list_dir", {"name": "list_dir", "output": "[]"}, step_type=None),
        _step("ACTIVE", "agent_response", "All checked."),
        _result("SUCCESS", "All checked.\n", RECORDED_USAGE),
    )
    assert decoded.text == "All checked.\n"
    assert decoded.usage == TokenUsage(input_tokens=19195, output_tokens=21, cached_tokens=0, total_tokens=19216)
    assert decoded.tool_call_stats == ToolCallStats(tool_call_count=9, tool_call_failure_count=7)


def test_decode_agy_1_5_25_benign_tool_info_and_non_tool_steps_not_counted_as_failures() -> None:
    decoded = _decoded(
        _init_event(),
        {"event": "step_update", "step_update": {"step_index": 0, "state": "DONE", "step_type": "thinking"}},
        _tool_step(
            1,
            "DONE",
            "read_file",
            {"name": "read_file", "error": None, "is_error": False, "exit_code": 0, "status": "OK"},
        ),
        {
            "event": "step_update",
            "step_update": {"step_index": 2, "state": "DONE", "step_type": "", "tool_name": "   "},
        },
        _result("SUCCESS", "ok\n", RECORDED_USAGE),
    )
    assert decoded.tool_call_stats == ToolCallStats(tool_call_count=1, tool_call_failure_count=0)


def test_recorded_zero_cached_read_stays_zero_on_the_turn_row() -> None:
    decoded = _decoded(_init_event(), _result("SUCCESS", "OK\n", RECORDED_USAGE))
    result = TurnResult(returncode=0, elapsed_seconds=1.0, token_usage=decoded.usage)
    row = build_turn_record(SimpleNamespace(stage="execute"), result, "", "2026-12-29T09:00:00+00:00")
    assert (row["tokens_cached_read"], type(row["tokens_cached_read"])) == (0, int)
    assert row["tokens_cache_write"] == "not_measured"
