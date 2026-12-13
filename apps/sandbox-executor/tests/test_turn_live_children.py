import logging
import signal
from pathlib import Path

import pytest
from sandbox_executor import turn_process_table, turns
from sandbox_executor.budgets import DEFAULT_TURN_SECONDS

from tests.test_turn_supervisor import CHILD_PID, Harness, TickStream

TEST_PID = CHILD_PID + 1


def _streamed_once(children: dict[int, str]) -> Harness:
    # why: one streamed token arms the short stall window before waiting on a quiet, zero-CPU, non-exiting child
    stream = TickStream()
    h = Harness(exit_at=None, stdout=stream)
    h.children = children
    h.on_tick = lambda now: stream.feed(b"tok ") if now <= 1 else None
    return h


def test_quiet_foreground_test_is_not_a_stall_but_is_bounded_by_the_turn_timeout() -> None:
    h = _streamed_once({TEST_PID: "uv run task test"})
    result = h.run(turn=300, stall=90)
    assert result.breach.budget_name == "stall"
    assert result.breach.budget_seconds == 300
    assert h.clock.now >= 300
    assert h.clock.now < 330
    assert h.signals == [(CHILD_PID, signal.SIGTERM)]


def test_watched_turn_with_a_quiet_foreground_test_breaches_the_turn_budget(tmp_path: Path) -> None:
    h = _streamed_once({TEST_PID: "uv run task test"})
    result = h.run(turn=300, stall=90, watch_path=str(tmp_path / "notes.md"))
    assert result.breach.budget_name == "turn"
    assert h.clock.now >= 300
    assert h.clock.now < 330


def test_without_a_live_child_the_stall_still_fires_at_the_stall_window() -> None:
    h = _streamed_once({})
    result = h.run(turn=300, stall=90)
    assert result.breach.budget_name == "stall"
    assert result.breach.budget_seconds == 90
    assert h.clock.now < 1 + 120


def test_unlimited_turn_with_a_live_child_is_bounded_by_the_default_turn() -> None:
    h = _streamed_once({TEST_PID: "uv run task test"})
    result = h.run(turn=None, stall=90)
    assert result.breach.budget_name == "stall"
    assert result.breach.budget_seconds == DEFAULT_TURN_SECONDS
    assert h.clock.now < DEFAULT_TURN_SECONDS + 30


def test_breach_warning_names_the_live_command(caplog: pytest.LogCaptureFixture) -> None:
    h = _streamed_once({TEST_PID: "uv run task test"})
    with caplog.at_level(logging.WARNING, logger="sandbox_executor.turns"):
        h.run(turn=300, stall=90)
    messages = [record.getMessage() for record in caplog.records]
    assert caplog.records
    assert any("uv run task test" in line for line in messages), messages


def test_failing_lister_does_not_fail_the_turn() -> None:
    h = Harness(exit_at=5)

    def broken(pid: int) -> dict[int, str]:
        raise OSError("proc vanished")

    h.child_lister = broken
    result = h.run()
    assert result.breach is None
    assert result.background_commands == ()


def test_command_left_running_after_exit_is_named_in_a_warning(caplog: pytest.LogCaptureFixture) -> None:
    h = Harness(exit_at=5)
    h.children = {CHILD_PID + 1: "uv run task test"}
    with caplog.at_level(logging.WARNING, logger="sandbox_executor.turns"):
        result = h.run(turn=300, stall=90)
    assert result.breach is None
    assert result.returncode == 0
    assert result.background_commands == ("uv run task test",)
    assert caplog.records
    messages = [record.getMessage() for record in caplog.records]
    warnings = [line for line in messages if "uv run task test" in line]
    assert warnings, messages
    assert "background" in warnings[0]
    assert "stall" not in warnings[0]
    assert h.signals == []


def test_clean_exit_without_leftovers_records_no_background_commands() -> None:
    h = Harness(exit_at=5)
    assert h.run().background_commands == ()


def test_process_command_reads_proc_cmdline(tmp_path: Path) -> None:
    (tmp_path / "77").mkdir()
    (tmp_path / "77" / "cmdline").write_bytes(b"uv\0run\0task\0test\0")
    (tmp_path / "79").mkdir()
    (tmp_path / "79" / "cmdline").write_bytes(b"x" * 500 + b"\0")
    assert turn_process_table.process_command(77, proc_root=str(tmp_path)) == "uv run task test"
    assert turn_process_table.process_command(78, proc_root=str(tmp_path)) is None
    assert (
        len(turn_process_table.process_command(79, proc_root=str(tmp_path))) == turn_process_table.COMMAND_DISPLAY_CHARS
    )


def test_descendant_commands_exclude_the_agent_and_unreadable_processes() -> None:
    wrapper_pid = 100
    agent_pid = 101
    foreground_test_pid = 102
    reparented_bg_pid = 103
    exited_pid = 104
    unrelated_pid = 200
    table = {
        wrapper_pid: (1, wrapper_pid, 1.0, 0.0),
        agent_pid: (wrapper_pid, wrapper_pid, 1.0, 0.0),
        foreground_test_pid: (agent_pid, wrapper_pid, 0.0, 0.0),
        reparented_bg_pid: (1, wrapper_pid, 0.0, 0.0),
        exited_pid: (agent_pid, wrapper_pid, 0.0, 0.0),
        unrelated_pid: (1, unrelated_pid, 0.0, 0.0),
    }
    names = {wrapper_pid: "MainThread", agent_pid: "codex"}
    commands = {
        wrapper_pid: "node codex",
        agent_pid: "codex",
        foreground_test_pid: "uv run task test",
        reparented_bg_pid: "sleep 30",
        unrelated_pid: "other",
    }
    assert turns.descendant_commands(wrapper_pid, lambda: table, name_of=names.get, command_of=commands.get) == {
        foreground_test_pid: "uv run task test",
        reparented_bg_pid: "sleep 30",
    }
    assert turns.descendant_commands(wrapper_pid, lambda: None) is None


SLEEP_AND_TEST = {9: "sleep 30", 3: "uv run task test"}
PID_SORTED_COMMANDS = "uv run task test (pid 3); sleep 30 (pid 9)"


def test_background_command_warning_lists_commands_sorted_by_pid(caplog: pytest.LogCaptureFixture) -> None:
    h = Harness(exit_at=5)
    h.children = SLEEP_AND_TEST
    with caplog.at_level(logging.WARNING, logger="sandbox_executor.turns"):
        result = h.run(turn=300, stall=90)
    assert result.background_commands == ("uv run task test", "sleep 30")
    messages = [record.getMessage() for record in caplog.records]
    assert any(PID_SORTED_COMMANDS in line for line in messages), messages


def test_live_commands_at_stop_are_sorted_by_pid(caplog: pytest.LogCaptureFixture) -> None:
    h = _streamed_once(SLEEP_AND_TEST)
    with caplog.at_level(logging.WARNING, logger="sandbox_executor.turns"):
        h.run(turn=300, stall=90)
    messages = [record.getMessage() for record in caplog.records]
    assert f"Live command(s) at stop: {PID_SORTED_COMMANDS}" in messages, messages
