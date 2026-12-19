from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from typing import Any

import pytest
from sandbox_executor.cli import main
from sandbox_executor.cli.commands import flow as flow_command
from sandbox_executor.cli.commands import flow_detach
from sandbox_executor.cli.main import build_parser

CHILD_OUTPUT_DEADLINE_SECONDS = 10.0


def _write_intent(tmp_path: Any, slug: str | None) -> str:
    path = tmp_path / "intent.json"
    intent = {"goal": "detach"} if slug is None else {"slug": slug, "goal": "detach"}
    path.write_text(json.dumps(intent), encoding="utf-8")
    return str(path)


def _fail_if_called(*args: Any, **kwargs: Any) -> int:
    raise AssertionError("must not be called")


def test_detach_option_defaults_off_and_is_set_by_the_flag(tmp_path: Any, capsys: pytest.CaptureFixture[str]) -> None:
    intent_file = _write_intent(tmp_path, "detach-option")
    parser = build_parser()
    assert parser.parse_args(["flow", intent_file]).detach is False
    assert parser.parse_args(["flow", intent_file, "--detach"]).detach is True
    with pytest.raises(SystemExit):
        parser.parse_args(["flow", "--help"])
    assert "--detach" in capsys.readouterr().out


def test_flow_without_detach_runs_in_the_foreground(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    intent_file = _write_intent(tmp_path, "foreground-flow")
    foreground_calls: list[argparse.Namespace] = []

    def stub_run(args: argparse.Namespace) -> int:
        foreground_calls.append(args)
        return 0

    monkeypatch.setattr(flow_command, "run", stub_run)
    monkeypatch.setattr(flow_detach, "spawn_detached_flow", _fail_if_called)
    with pytest.raises(SystemExit) as exit_info:
        main(["--flow-log-dir", str(tmp_path / "logs"), "flow", intent_file])
    assert exit_info.value.code == 0
    assert len(foreground_calls) == 1


def test_detach_prints_pid_and_log_path_and_does_not_run_the_flow(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    intent_file = _write_intent(tmp_path, "detached-flow")
    logs = str(tmp_path / "logs")
    spawned: list[tuple[list[str], str]] = []

    def record_spawn(command: list[str], cwd: str) -> int:
        spawned.append((command, cwd))
        return 4242

    monkeypatch.setattr(flow_command, "run", _fail_if_called)
    monkeypatch.setattr(flow_detach, "spawn_detached_flow", record_spawn)
    monkeypatch.chdir(tmp_path)
    cli_arguments = ["--flow-log-dir", logs, "flow", intent_file, "--detach", "--max-review-iterations", "2"]
    monkeypatch.setattr(sys, "argv", ["holon", *cli_arguments])
    with pytest.raises(SystemExit) as exit_info:
        main(cli_arguments)
    assert exit_info.value.code == 0

    log_path = os.path.join(logs, "detached-flow.log")
    output = capsys.readouterr().out
    assert "pid=4242" in output
    assert log_path in output
    [(command, cwd)] = spawned
    assert command == [
        sys.executable,
        "-m",
        "sandbox_executor.cli",
        "--flow-log-dir",
        logs,
        "flow",
        intent_file,
        "--max-review-iterations",
        "2",
    ]
    assert cwd == str(tmp_path)
    assert os.listdir(logs) == []


def test_detached_command_drops_only_the_detach_flag() -> None:
    command = flow_detach.detached_command(["flow", "--detach", "x.json", "--detach", "--checkpoint", "c"])
    assert command == [sys.executable, "-m", "sandbox_executor.cli", "flow", "x.json", "--checkpoint", "c"]


def test_detach_refuses_when_the_slug_cannot_be_resolved(tmp_path: Any, capsys: pytest.CaptureFixture[str]) -> None:
    intent_file = _write_intent(tmp_path, None)
    argv = ["--flow-log-dir", str(tmp_path / "logs"), "flow", intent_file, "--detach"]
    args = build_parser().parse_args(argv)
    spawned: list[list[str]] = []

    def record_spawn(command: list[str], cwd: str) -> int:
        spawned.append(command)
        return 1

    assert flow_detach.run(args, argv=argv, spawn=record_spawn) == 2
    assert "cannot detach: the flow slug or the flow log directory could not be resolved" in capsys.readouterr().err
    assert spawned == []


def _wait_for_log_text(log_path: Any, expected: str) -> str:
    deadline = time.monotonic() + CHILD_OUTPUT_DEADLINE_SECONDS
    text = log_path.read_text(encoding="utf-8")
    while expected not in text and time.monotonic() < deadline:
        time.sleep(0.05)
        text = log_path.read_text(encoding="utf-8")
    return text


def test_spawn_detached_flow_logs_each_recorded_line_once(tmp_path: Any) -> None:
    intent_file = _write_intent(tmp_path, "once-flow")
    logs = tmp_path / "logs"
    child_script = (
        "import argparse, sys\n"
        "from sandbox_executor.flow_run_log import recording_flow_run\n"
        f"args = argparse.Namespace(command='flow', intent_file={intent_file!r}, flow_log_dir={str(logs)!r})\n"
        "with recording_flow_run(args, sys.argv):\n"
        "    print('hello-out')\n"
        "    print('hello-err', file=sys.stderr)\n"
    )
    pid = flow_detach.spawn_detached_flow([sys.executable, "-c", child_script], cwd=str(tmp_path))
    assert isinstance(pid, int)
    assert pid > 0
    assert pid != os.getpid()
    log_path = logs / "once-flow.log"
    deadline = time.monotonic() + CHILD_OUTPUT_DEADLINE_SECONDS
    while not log_path.exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    text = _wait_for_log_text(log_path, "END exit_code=")
    lines = text.splitlines()
    assert lines.count("hello-out") == 1
    assert lines.count("hello-err") == 1


def test_spawn_detached_flow_starts_a_new_session_with_no_stdin(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    popen_calls: list[dict[str, Any]] = []

    class FakePopen:
        pid = 77

        def __init__(self, command: list[str], **kwargs: Any) -> None:
            popen_calls.append(kwargs)

    monkeypatch.setattr(flow_detach.subprocess, "Popen", FakePopen)
    pid = flow_detach.spawn_detached_flow(["x"], cwd=str(tmp_path))
    assert pid == 77
    [kwargs] = popen_calls
    assert kwargs["start_new_session"] is True
    assert kwargs["stdin"] is subprocess.DEVNULL
    assert kwargs["stdout"] is subprocess.DEVNULL
    assert kwargs["stderr"] is subprocess.DEVNULL
    assert kwargs["close_fds"] is True
    assert kwargs["cwd"] == str(tmp_path)
