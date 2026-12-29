from __future__ import annotations

from typing import Any

import pytest
from sandbox_executor.review_command_words import COMMAND_TOOLS
from sandbox_executor.review_turn_trace import SCOPED_REVIEW, UNMEASURED_REFUSAL

from tests.review_scoped_fixtures import agy_event, claude_event, recorded_calls, scoped_refusal

FULL_SUITE_REFUSAL = f"{SCOPED_REVIEW} ran the full test suite"
TARGETED = claude_event("Bash", command="uv run pytest tests/test_a.py")

NON_COMMAND_EVENTS = [
    claude_event("TodoWrite", todos=[{"content": "read the diff", "status": "pending"}]),
    claude_event("Task", description="look", prompt="read src", subagent_type="general-purpose"),
    claude_event("Agent", description="look", prompt="read src"),
    claude_event("BashOutput", bash_id="b-1"),
    claude_event("KillShell", shell_id="b-1"),
    claude_event("mcp__github__get_pull_request", owner="o", repo="r", pullNumber=7),
    agy_event(1, "write_to_file", TargetFile="notes.md", CodeContent="ran nothing"),
    agy_event(1, "manage_task", TaskName="review"),
    agy_event(1, "schedule", Prompt="later"),
    agy_event(1, "invoke_subagent", Name="helper"),
    agy_event(1, "define_subagent", Name="helper"),
    agy_event(1, "send_message", Message="done"),
    agy_event(1, "search_web", query="pytest addopts"),
    claude_event("frobnicate_widgets", depth=3),
    agy_event(1, "frobnicate_widgets", depth=3),
]

UNMEASURED_EVENTS = [
    *(claude_event(tool) for tool in sorted(COMMAND_TOOLS)),
    *(agy_event(1, tool) for tool in sorted(COMMAND_TOOLS)),
    claude_event(None),
    agy_event(1, None),
]


@pytest.mark.parametrize("event", NON_COMMAND_EVENTS)
def test_a_tool_that_is_not_a_command_tool_never_refuses_the_review(event: dict[str, Any]) -> None:
    assert scoped_refusal(event) is None
    assert scoped_refusal(event, TARGETED) is None


@pytest.mark.parametrize("event", UNMEASURED_EVENTS)
def test_a_command_tool_or_nameless_event_without_command_text_is_refused_as_unmeasured(event: dict[str, Any]) -> None:
    (call,) = recorded_calls(event)
    tool_label = call["tool"] or "unknown"
    reason = scoped_refusal(event)
    assert reason == f"{UNMEASURED_REFUSAL}: a command call carried no command (tool {tool_label}, argument keys: none)"


@pytest.mark.parametrize(
    "event", [claude_event("frobnicate_widgets", command="uv run pytest"), agy_event(1, "frobnicate", cmd="pytest")]
)
def test_an_unknown_tool_with_a_command_field_is_judged_like_a_shell_call(event: dict[str, Any]) -> None:
    assert scoped_refusal(event) == f"{FULL_SUITE_REFUSAL}: {recorded_calls(event)[0]['command']}"


def test_a_turn_with_no_tool_events_is_still_refused() -> None:
    reason = scoped_refusal()
    assert reason is not None and reason.startswith(UNMEASURED_REFUSAL)


def test_write_to_file_is_recorded_as_an_edit_of_its_target_file() -> None:
    (call,) = recorded_calls(agy_event(1, "write_to_file", TargetFile="src/probe.py", CodeContent="print(1)\n"))
    assert (call["kind"], call["tool"], call["files"]) == ("edit", "write_to_file", ["src/probe.py"])


@pytest.mark.parametrize(
    "command",
    ['set -- pytest; "$@"', "p=pytest; $p", '"$RUNNER" tests', "echo cHl0ZXN0 > /tmp/x.sh; sh /tmp/x.sh"],
)
def test_a_program_word_the_text_cannot_read_is_left_to_the_pytest_guard(command: str) -> None:
    assert scoped_refusal(claude_event("Bash", command=command)) is None


def test_running_a_script_an_earlier_edit_wrote_is_left_to_the_pytest_guard() -> None:
    editor = agy_event(1, "write_to_file", TargetFile="/repo/probe.py", CodeContent="import pytest\n")
    assert scoped_refusal(editor, agy_event(2, "run_command", cmd="uv run python probe.py")) is None
