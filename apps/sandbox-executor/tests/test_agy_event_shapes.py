from __future__ import annotations

import json
import shlex
import string
from typing import Any

import pytest
from sandbox_executor.agy_event_shapes import (
    MASKED_KEY,
    MAX_EVENT_KINDS,
    MAX_SAMPLE_KEYS,
    MAX_SHAPE_DEPTH,
    collect_agy_event_shapes,
)
from sandbox_executor.recorded_command_text import recorded_command
from sandbox_executor.redaction import REDACTION_MARKER

from tests import seeded_secrets


def _secret(seed: str) -> str:
    rng = seeded_secrets.generator(seed)
    return "".join(rng.choice(string.ascii_letters) for _ in range(24))


def _count_keys(node: Any) -> int:
    if isinstance(node, dict):
        return len(node) + sum(_count_keys(child) for child in node.values())
    if isinstance(node, list):
        return sum(_count_keys(item) for item in node)
    return 0


def _max_depth(node: Any) -> int:
    if isinstance(node, dict):
        return 1 + max((_max_depth(child) for child in node.values()), default=0)
    if isinstance(node, list):
        return 1 + max((_max_depth(item) for item in node), default=0)
    return 0


def test_event_shapes_record_keys_and_types_for_read_and_run_command() -> None:
    events = [
        {"event": "init", "session_id": "sess-1", "version": 2},
        {
            "event": "step_update",
            "step_update": {
                "step_index": 1,
                "step_type": "tool",
                "tool_name": "read_file",
                "state": "DONE",
                "is_error": False,
                "duration_seconds": 0.25,
                "error": None,
                "tags": ["a", "b"],
                "empty_list": [],
                "tool_info": {
                    "name": "read_file",
                    "parameters": {"Path": "src/app.py", "StartLine": 1, "EndLine": 40},
                },
            },
        },
        {
            "event": "step_update",
            "step_update": {
                "step_index": 2,
                "step_type": "tool",
                "tool_name": "run_command",
                "state": "DONE",
                "tool_info": {
                    "name": "run_command",
                    "parameters": {"CommandLine": "uv run pytest tests/test_app.py", "conversation_id": "conv-9"},
                },
            },
        },
        {"event": "result", "result": {"status": "OK", "response": "all good"}},
    ]
    samples = collect_agy_event_shapes(events)
    assert [(s["event"], s["step_type"], s["tool_name"]) for s in samples] == [
        ("init", "", ""),
        ("step_update", "tool", "read_file"),
        ("step_update", "tool", "run_command"),
        ("result", "", ""),
    ]
    read_shape = samples[1]["shape"]
    assert read_shape == {
        "event": "str",
        "step_update": {
            "step_index": "int",
            "step_type": "str",
            "tool_name": "str",
            "state": "str",
            "is_error": "bool",
            "duration_seconds": "float",
            "error": "null",
            "tags": ["str"],
            "empty_list": [],
            "tool_info": {
                "name": "str",
                "parameters": {"Path": "str", "StartLine": "int", "EndLine": "int"},
            },
        },
    }
    cmd_shape = samples[2]["shape"]
    assert cmd_shape["step_update"]["tool_info"]["parameters"] == {
        "CommandLine": "str",
        "conversation_id": "str",
    }


def test_event_shapes_strip_secrets_commands_paths_and_free_text() -> None:
    secret = _secret("agy-event-shapes:redaction")
    command = f"API_KEY={secret} curl https://example.invalid/token"
    file_path = "/workspace/private/credentials.env"
    free_text = "stdout containing private prompt and response body"
    event = {
        "event": "step_update",
        "step_update": {
            "step_index": 1,
            "step_type": "tool",
            "tool_name": "run_command",
            "output": free_text,
            "tool_info": {
                "name": "run_command",
                "parameters": {
                    "CommandLine": command,
                    "Path": file_path,
                    "token": secret,
                    "prompt": free_text,
                },
            },
        },
    }
    samples = collect_agy_event_shapes([event])
    serialised = json.dumps(samples)
    for forbidden in (secret, command, file_path, free_text):
        assert forbidden not in serialised


def test_non_identifier_keys_including_file_paths_are_masked() -> None:
    event = {
        "event": "step_update",
        "step_update": {
            "step_index": 1,
            "step_type": "tool",
            "tool_name": "edit_file",
            "changes": {
                "/etc/passwd": "secret-content",
                "src/secret/file.py": "other-content",
                "key with spaces": 1,
                "123_starts_with_digit": True,
                "valid_key_1": "ok",
            },
        },
    }
    samples = collect_agy_event_shapes([event])
    changes_shape = samples[0]["shape"]["step_update"]["changes"]
    assert changes_shape == {MASKED_KEY: "str", "valid_key_1": "str"}
    serialised = json.dumps(samples)
    for leaked in ("/etc/passwd", "passwd", "src/secret/file.py", "key with spaces", "123_starts_with_digit"):
        assert leaked not in serialised


def test_a_key_name_that_is_a_provider_token_is_masked() -> None:
    token_key = f"ghp_{_secret('agy-event-shapes:key-name')}"
    event = {"event": "init", "payload": {token_key: "x", "CommandLine": "ls", "api_key": "y"}}
    (sample,) = collect_agy_event_shapes([event])
    assert sample["shape"]["payload"] == {MASKED_KEY: "str", "CommandLine": "str", "api_key": "str"}


def test_repeated_kinds_event_kind_limit_depth_limit_and_key_limit_are_bounded() -> None:
    repeated = [
        {
            "event": "step_update",
            "step_update": {
                "step_index": idx,
                "step_type": "tool",
                "tool_name": "read_file",
                "Path": f"src/file_{idx}.py",
            },
        }
        for idx in range(200)
    ]
    assert len(collect_agy_event_shapes(repeated)) == 1

    many_kinds = [
        {
            "event": "step_update",
            "step_update": {"step_index": idx, "step_type": "tool", "tool_name": f"tool_{idx}"},
        }
        for idx in range(MAX_EVENT_KINDS + 20)
    ]
    assert len(collect_agy_event_shapes(many_kinds)) == MAX_EVENT_KINDS

    nested: dict[str, Any] = {"leaf": "value"}
    for _ in range(20):
        nested = {"child": nested}
    deep_samples = collect_agy_event_shapes([{"event": "init", "payload": nested}])
    assert _max_depth(deep_samples[0]["shape"]) <= MAX_SHAPE_DEPTH

    wide_payload = {f"key_{idx}": idx for idx in range(MAX_SAMPLE_KEYS + 150)}
    wide_samples = collect_agy_event_shapes([{"event": "init", "payload": wide_payload}])
    assert _count_keys(wide_samples[0]["shape"]) <= MAX_SAMPLE_KEYS


def test_non_mappings_and_non_agy_events_are_skipped() -> None:
    events: list[Any] = [
        "plain line",
        123,
        None,
        ["list", "event"],
        {"type": "assistant", "message": {"content": []}},
        {"type": "item.completed", "item": {"type": "command_execution"}},
        {"event": ""},
        {"event": 42},
    ]
    assert collect_agy_event_shapes(events) == []


def test_tool_name_is_never_read_from_argument_containers() -> None:
    event = {
        "event": "step_update",
        "step_update": {
            "step_index": 1,
            "step_type": "tool",
            "input": {"name": "spoofed_tool", "tool_name": "spoofed_tool"},
        },
    }
    (sample,) = collect_agy_event_shapes([event])
    assert sample["tool_name"] == ""
    assert "spoofed_tool" not in json.dumps(sample)


@pytest.mark.parametrize("before", [["--token=a", "x"], ["--token=a"], ["--token"], ["API_KEY="], ["password:"]])
@pytest.mark.parametrize("prose", ["don't", "isn't it", "--msg=don't"])
@pytest.mark.parametrize(
    "later",
    [
        ["API_KEY='{value} {value}'"],
        ["--password='{value} {value}'", "url"],
        ["--password", "'{value} {value}'"],
        ["--password", "'{value}", "{value}", "{value}'"],
        ["bash", "-c", "curl --token '{value} {value}' url"],
    ],
)
def test_an_apostrophe_after_a_key_leaves_no_later_quoted_value_readable(
    before: list[str], prose: str, later: list[str]
) -> None:
    value = _secret("value after an apostrophe")
    command = recorded_command(["curl", *before, prose, *(word.replace("{value}", value) for word in later)])
    assert value not in command and REDACTION_MARKER in command


@pytest.mark.parametrize("between", [[], ["x"], ["commit", "-m"]])
def test_an_apostrophe_after_a_completed_flag_value_opens_no_value(between: list[str]) -> None:
    value = _secret("completed flag value")
    rest = [*between, "don't", "uv", "run", "task", "test", "it's me"]
    masked = shlex.join(["curl", f"--token={REDACTION_MARKER}", *rest])
    assert recorded_command(["curl", f"--token={value}", *rest]) == masked


def test_a_key_behind_the_quoted_value_after_an_apostrophe_still_names_the_next_word() -> None:
    value = _secret("value after a second key")
    words = ["curl", "--token", "don't", "--password", f"'{value}' password:", value, "url"]
    assert recorded_command(words) == shlex.join(["curl", "--token", *[REDACTION_MARKER] * 4, "url"])
