from __future__ import annotations

from typing import Any

import pytest
from sandbox_executor.review_command_words import CANNOT_BE_JUDGED, COMMAND_TOOLS
from sandbox_executor.review_full_suite_command import command_refusal
from sandbox_executor.review_turn_trace import SCOPED_REVIEW, UNMEASURED_REFUSAL

from tests.review_scoped_fixtures import agy_event, claude_event, recorded_calls, scoped_refusal

FULL_SUITE_REFUSAL = f"{SCOPED_REVIEW} ran the full test suite"
NOT_JUDGED_REFUSAL = f"{SCOPED_REVIEW} {CANNOT_BE_JUDGED}"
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
    reason = scoped_refusal(event)
    assert reason is not None and reason.startswith(UNMEASURED_REFUSAL)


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
    [
        'set -- pytest; "$@"',
        'set -- pytest\n"$@"',
        "set -- pytest",
        '"$@"',
        "set -- uv run pytest; $@",
        "$@",
        '"$RUNNER" tests',
        'uv run "$TOOL"',
        "${CMD:-pytest}",
        "$(echo pytest)",
        "`echo pytest`",
        "./run_*.sh",
        "./ru?.sh",
        "tests/[a]ll.sh",
        'eval "$RUN"',
        'env "$RUNNER"',
        'xargs -0 "$RUNNER"',
        'timeout 60 "$RUNNER"',
        'nice -n 5 "$RUNNER"',
        'nohup "$RUNNER"',
        'sudo -u ci "$RUNNER"',
        'python -m "$MODULE"',
        "echo cHl0ZXN0 > /tmp/x.sh; sh /tmp/x.sh",
        "echo cHl0ZXN0 | base64 -d > /tmp/x.sh\nbash /tmp/x.sh",
        "cat > /tmp/r.sh <<'EOF'\nuv run pytest tests/test_a.py\nEOF\nbash /tmp/r.sh",
        "printf x | tee probe.py; uv run python probe.py",
        "cp /tmp/a.sh run.sh; ./run.sh",
        "mv /tmp/a.sh bin/; source bin/a.sh",
        "echo x > /tmp/x.sh; . /tmp/x.sh",
        "echo x > probe.py; uv run probe.py",
        "echo x > probe.py; echo $(python3 probe.py)",
    ],
)
def test_a_command_that_cannot_be_judged_is_refused(command: str) -> None:
    assert command_refusal(command) is not None


@pytest.mark.parametrize(
    "command",
    [
        '"$@"',
        '"$RUNNER" tests',
        'uv run "$TOOL"',
        "${CMD:-tool}",
        "echo cHl0ZXN0 > /tmp/x.sh; sh /tmp/x.sh",
        "cat > /tmp/r.sh <<'EOF'\ngrep -n x a.py\nEOF\nbash /tmp/r.sh",
    ],
)
def test_a_command_that_cannot_be_judged_is_named_as_such(command: str) -> None:
    reason = command_refusal(command)
    assert reason is not None and reason.startswith(CANNOT_BE_JUDGED)


@pytest.mark.parametrize(
    "command",
    [
        'cat "$f"',
        'grep -n x "$dir"/a.py',
        "uv run python -c 'print(1)'",
        "set -e",
        "set -o pipefail",
        "[ -f a.py ] && cat a.py",
        "echo x > notes.md; cat notes.md",
        "cat > report.md <<'EOF'\nran nothing\nEOF\ncat report.md",
        "echo $((1 + 2))",
        "grep '$(make check)' notes.md",
    ],
)
def test_a_literal_command_that_runs_no_written_script_is_accepted(command: str) -> None:
    assert command_refusal(command) is None


@pytest.mark.parametrize(
    ("editor", "runner"),
    [
        (claude_event("Edit", file_path="probe.py"), claude_event("Bash", command="uv run python probe.py")),
        (claude_event("Write", file_path="/repo/probe.py"), claude_event("Bash", command="python3 probe.py")),
        (agy_event(1, "write_to_file", TargetFile="probe.py"), agy_event(2, "run_command", cmd="uv run probe.py")),
    ],
)
def test_running_a_script_an_earlier_edit_wrote_is_refused(editor: dict[str, Any], runner: dict[str, Any]) -> None:
    reason = scoped_refusal(editor, runner)
    assert reason is not None and reason.startswith(NOT_JUDGED_REFUSAL)


def test_running_an_antigravity_written_script_in_a_later_step_is_refused() -> None:
    reason = scoped_refusal(
        agy_event(1, "write_to_file", TargetFile="/repo/probe.py", CodeContent="import pytest\n"),
        agy_event(2, "run_command", cmd="uv run python probe.py"),
    )
    assert reason == f"{NOT_JUDGED_REFUSAL} (it runs a script this review wrote or edited): uv run python probe.py"


def test_a_command_in_an_earlier_call_that_wrote_a_script_makes_its_later_run_refused() -> None:
    reason = scoped_refusal(
        claude_event("Bash", command="echo cHl0ZXN0 > /tmp/x.sh"), claude_event("Bash", command="sh /tmp/x.sh")
    )
    assert reason is not None and reason.startswith(NOT_JUDGED_REFUSAL)


def test_the_plain_form_on_an_edited_test_file_is_accepted() -> None:
    editor = claude_event("Edit", file_path="tests/test_a.py", old_string="a", new_string="b")
    assert scoped_refusal(editor, claude_event("Bash", command="uv run pytest tests/test_a.py")) is None
