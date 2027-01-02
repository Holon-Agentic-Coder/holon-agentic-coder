from __future__ import annotations

import json
import string
from typing import Any

import pytest
from sandbox_executor.agy_event_shapes import FILE_KEYS
from sandbox_executor.agy_tool_arguments import COMMAND_KEYS
from sandbox_executor.flow_observability import build_turn_record, summarise_flow_observability
from sandbox_executor.review_turn_trace import SCOPED_REVIEW, UNMEASURED_REFUSAL, full_suite_refusal
from sandbox_executor.turns import TurnConfig, TurnResult

from tests import seeded_secrets
from tests.review_scoped_fixtures import agy_step_event, recorded_calls, scoped_refusal

TARGETED = "uv run pytest tests/test_app.py"
FULL_SUITE = "uv run task test"
FULL_SUITE_REFUSAL = f"{SCOPED_REVIEW} ran the full test suite"
COMMAND_PLACES = (
    "tool_info.parameters",
    "tool_info.arguments",
    "tool_info.arguments_json",
    "tool_info",
    "step",
    "input",
    "arguments",
    "arguments_json",
    "parameters",
    "function.arguments",
)


def _secret(seed: str) -> str:
    rng = seeded_secrets.generator(seed)
    return "".join(rng.choice(string.ascii_letters) for _ in range(24))


@pytest.mark.parametrize("spelling", COMMAND_KEYS)
@pytest.mark.parametrize("place", COMMAND_PLACES)
def test_agy_command_is_recorded_under_every_spelling_and_place(spelling: str, place: str) -> None:
    targeted_event = agy_step_event(1, "run_command", place, {spelling: TARGETED})
    (call,) = recorded_calls(targeted_event)
    assert call["command"] == TARGETED
    assert call["kind"] == "test_run"
    assert spelling in call["argument_keys"]
    assert scoped_refusal(targeted_event) is None

    full_suite_event = agy_step_event(2, "run_command", place, {spelling: FULL_SUITE})
    (full_call,) = recorded_calls(full_suite_event)
    assert full_call["command"] == FULL_SUITE
    assert scoped_refusal(full_suite_event) == f"{FULL_SUITE_REFUSAL}: {FULL_SUITE}"


@pytest.mark.parametrize("spelling", FILE_KEYS)
@pytest.mark.parametrize("place", ("tool_info.parameters", "tool_info.arguments_json", "step"))
def test_agy_read_and_edit_files_are_recorded_under_every_spelling(spelling: str, place: str) -> None:
    read_event = agy_step_event(1, "view_file", place, {spelling: "src/reader.py"})
    (read_call,) = recorded_calls(read_event)
    assert (read_call["kind"], read_call["files"]) == ("read", ["src/reader.py"])

    edit_event = agy_step_event(2, "write_to_file", place, {spelling: "src/editor.py", "content": "x = 1\n"})
    stdout = json.dumps(edit_event)
    record = build_turn_record(TurnConfig(), TurnResult(0), stdout, "2026-12-25T00:00:00Z")
    assert record["tool_calls"][0]["kind"] == "edit"
    assert record["tool_calls"][0]["files"] == ["src/editor.py"]
    assert record["edits"] == [{"path": "src/editor.py", "lines_changed": 1}]


def test_unreadable_command_records_key_names_without_leaking_secret_values() -> None:
    secret = _secret("agy-tool-arguments:unknown-command-spelling")
    event = agy_step_event(1, "run_command", "tool_info.parameters", {"shell_script": f"API_KEY={secret} ls"})
    stdout = json.dumps(event)
    record = build_turn_record(TurnConfig(), TurnResult(0), stdout, "2026-12-25T00:00:00Z")
    (call,) = record["tool_calls"]
    assert call["command"] == ""
    assert call["argument_keys"] == ["shell_script"]
    assert secret not in json.dumps(record)

    reason = full_suite_refusal([TurnResult(0, tool_calls=tuple(record["tool_calls"]))])
    assert reason is not None
    assert reason.startswith(UNMEASURED_REFUSAL)
    assert "run_command" in reason
    assert "shell_script" in reason
    assert secret not in reason


def test_consecutive_step_updates_for_the_same_step_index_retain_command_and_duration() -> None:
    running = {
        "event": "step_update",
        "step_update": {
            "step_index": 4,
            "step_type": "tool",
            "tool_name": "run_command",
            "state": "RUNNING",
            "tool_info": {"name": "run_command", "parameters": {"CommandLine": TARGETED}},
        },
    }
    done = {
        "event": "step_update",
        "step_update": {
            "step_index": 4,
            "step_type": "tool",
            "tool_name": "run_command",
            "state": "DONE",
            "duration_seconds": 1.75,
        },
    }
    (call,) = recorded_calls(running, done)
    assert call["command"] == TARGETED
    assert call["kind"] == "test_run"
    assert call["duration_seconds"] == 1.75
    assert call["argument_keys"] == ["CommandLine"]
    assert scoped_refusal(running, done) is None


@pytest.mark.parametrize(
    "payload",
    [
        {"arguments": "{not valid json"},
        {"arguments": '["uv", "run", "task", "test"]'},
        {"tool_info": {"name": "run_command", "parameters": {"CommandLine": 42}}},
    ],
)
def test_malformed_json_arguments_and_non_string_commands_fail_closed(payload: dict[str, Any]) -> None:
    step = {"step_index": 1, "step_type": "tool", "tool_name": "run_command", "state": "DONE", **payload}
    event = {"event": "step_update", "step_update": step}
    (call,) = recorded_calls(event)
    assert call["command"] == ""
    reason = scoped_refusal(event)
    assert reason is not None and reason.startswith(UNMEASURED_REFUSAL)


def test_a_command_given_as_a_list_of_words_is_recorded() -> None:
    event = agy_step_event(1, "run_command", "tool_info.parameters", {"command": ["uv", "run", "pytest"]})
    (call,) = recorded_calls(event)
    assert (call["command"], call["kind"]) == ("uv run pytest", "test_run")


def test_older_turn_records_without_argument_keys_remain_readable() -> None:
    legacy_row = {
        "stage": "review",
        "wall_seconds": 2.0,
        "model_wait_seconds": 1.0,
        "idle_seconds": 0.5,
        "tokens_in": 10,
        "tokens_out": 5,
        "tool_calls": [{"kind": "shell", "duration_seconds": 0.5, "command": TARGETED, "files": []}],
        "edits": [],
        "test_runs": [],
    }
    summary = summarise_flow_observability([legacy_row])
    assert summary["stages"]["review"]["turns"] == 1
    assert summary["stages"]["review"]["tokens_by_model"] == {
        "not_measured": {
            "turns": 1,
            "tokens_in": "not_measured",
            "tokens_out": "not_measured",
            "tokens_cached_read": "not_measured",
            "tokens_cache_write": "not_measured",
        }
    }
    assert full_suite_refusal([TurnResult(0, tool_calls=tuple(legacy_row["tool_calls"]))]) is None


def test_read_step_with_path_start_line_and_end_line_records_only_the_file() -> None:
    event = agy_step_event(
        1,
        "read_file",
        "tool_info.parameters",
        {"Path": "apps/sandbox-executor/src/sandbox_executor/flow_observability.py", "StartLine": 1, "EndLine": 80},
    )
    (call,) = recorded_calls(event)
    assert call["kind"] == "read"
    assert call["files"] == ["apps/sandbox-executor/src/sandbox_executor/flow_observability.py"]
    assert call["argument_keys"] == ["EndLine", "Path", "StartLine"]


def test_edit_step_with_path_records_files_and_edits() -> None:
    event = agy_step_event(
        2,
        "edit_file",
        "tool_info.parameters",
        {"Path": "src/target.py", "old_string": "a = 1", "new_string": "a = 2"},
    )
    record = build_turn_record(TurnConfig(), TurnResult(0), json.dumps(event), "2026-12-26T00:00:00Z")
    (call,) = record["tool_calls"]
    assert call["kind"] == "edit"
    assert call["files"] == ["src/target.py"]
    assert record["edits"] == [{"path": "src/target.py", "lines_changed": 1}]


def test_run_command_with_command_line_and_conversation_id_records_command_and_enforces_scope() -> None:
    targeted_event = agy_step_event(
        1,
        "run_command",
        "tool_info.parameters",
        {"CommandLine": TARGETED, "conversation_id": "conv-123"},
    )
    (targeted_call,) = recorded_calls(targeted_event)
    assert targeted_call["command"] == TARGETED
    assert targeted_call["kind"] == "test_run"
    assert targeted_call["argument_keys"] == ["CommandLine", "conversation_id"]
    assert scoped_refusal(targeted_event) is None

    full_suite_event = agy_step_event(
        2,
        "run_command",
        "tool_info.parameters",
        {"CommandLine": FULL_SUITE, "conversation_id": "conv-123"},
    )
    (full_call,) = recorded_calls(full_suite_event)
    assert full_call["command"] == FULL_SUITE
    assert full_call["kind"] == "test_run"
    assert full_call["argument_keys"] == ["CommandLine", "conversation_id"]
    assert scoped_refusal(full_suite_event) == f"{FULL_SUITE_REFUSAL}: {FULL_SUITE}"


@pytest.mark.parametrize("blank", ["\\\n", " \\\n ", "\\\r\n"])
@pytest.mark.parametrize("tool", ["run_command", "custom_tool"])
def test_a_line_continuation_alone_never_hides_the_command_beside_it(tool: str, blank: str) -> None:
    event = agy_step_event(1, tool, "input", {"command": blank, "cmd": FULL_SUITE})
    (call,) = recorded_calls(event)
    assert call["command"] == FULL_SUITE
    assert "further_commands" not in call
    assert scoped_refusal(event) == f"{FULL_SUITE_REFUSAL}: {FULL_SUITE}"


UNREAD = agy_step_event(1, "run_command", "input", {"script": "x"})
VIEWED = agy_step_event(1, "view_file", "input", {"Path": "src/app.py"})
VIEW_CLOSED = agy_step_event(1, "view_file", "input", {})
RUN_CLOSED = agy_step_event(1, "run_command", "input", {})
MEASURED = agy_step_event(1, "run_command", "input", {"command": TARGETED})
NAMELESS_CLOSED = agy_step_event(1, None, "input", {})
NAMELESS_UNREAD = agy_step_event(1, None, "input", {"script": "x"})
WRITE_CLOSED = agy_step_event(1, "write_to_file", "input", {})
WROTE_A, WROTE_B = (
    agy_step_event(1, "write_to_file", "input", {"TargetFile": path, "content": "x = 1\n"})
    for path in ("src/a.py", "src/b.py")
)


@pytest.mark.parametrize(
    ("updates", "tools"),
    [
        ((UNREAD, VIEWED), ["run_command", "view_file"]),
        ((UNREAD, VIEW_CLOSED), ["run_command", "view_file"]),
        ((UNREAD, NAMELESS_CLOSED, VIEWED), ["run_command", "view_file"]),
        ((RUN_CLOSED, VIEWED), ["run_command", "view_file"]),
        ((NAMELESS_UNREAD, VIEWED), ["", "view_file"]),
        ((NAMELESS_UNREAD, NAMELESS_CLOSED, VIEWED), ["", "view_file"]),
        ((UNREAD, VIEWED, MEASURED), ["run_command", "view_file", "run_command"]),
        ((UNREAD, VIEWED, RUN_CLOSED), ["run_command", "view_file"]),
        ((VIEW_CLOSED, MEASURED, NAMELESS_UNREAD), ["view_file", "run_command", ""]),
        ((WRITE_CLOSED, UNREAD, WROTE_A, MEASURED), ["run_command", "write_to_file", "run_command"]),
    ],
)
def test_an_update_of_another_tool_never_hides_a_call_without_a_command(
    updates: tuple[dict[str, Any], ...], tools: list[str]
) -> None:
    assert [call["tool"] for call in recorded_calls(*updates)] == tools
    reason = scoped_refusal(*updates)
    assert reason is not None and reason.startswith(UNMEASURED_REFUSAL)


@pytest.mark.parametrize(
    ("updates", "expected"),
    [
        ((MEASURED, VIEWED, RUN_CLOSED), [("run_command", TARGETED), ("view_file", "")]),
        ((MEASURED, VIEW_CLOSED, RUN_CLOSED), [("run_command", TARGETED), ("view_file", "")]),
        ((MEASURED, VIEWED, MEASURED), [("view_file", ""), ("run_command", TARGETED)]),
        ((VIEWED, MEASURED), [("view_file", ""), ("run_command", TARGETED)]),
        ((RUN_CLOSED, MEASURED), [("run_command", TARGETED)]),
        ((RUN_CLOSED, VIEWED, MEASURED), [("view_file", ""), ("run_command", TARGETED)]),
        ((UNREAD, MEASURED), [("run_command", TARGETED)]),
        ((NAMELESS_CLOSED, MEASURED), [("run_command", TARGETED)]),
    ],
)
def test_a_measured_step_stays_measured_through_its_later_updates(
    updates: tuple[dict[str, Any], ...], expected: list[tuple[str, str]]
) -> None:
    assert [(call["tool"], call["command"]) for call in recorded_calls(*updates)] == expected
    assert scoped_refusal(*updates) is None


@pytest.mark.parametrize(
    "updates", [(WROTE_A, MEASURED, WROTE_B), (RUN_CLOSED, WROTE_A, MEASURED, WROTE_B)], ids=["adjacent", "filled"]
)
def test_a_file_written_before_another_tool_stays_recorded_beside_a_later_one(
    updates: tuple[dict[str, Any], ...],
) -> None:
    assert [(call["tool"], call["files"]) for call in recorded_calls(*updates)] == [
        ("write_to_file", ["src/a.py"]),
        ("run_command", []),
        ("write_to_file", ["src/b.py"]),
    ]
