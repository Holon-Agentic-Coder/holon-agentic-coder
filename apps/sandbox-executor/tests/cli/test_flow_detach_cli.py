from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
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
    spawned: list[tuple[list[str], str, str]] = []

    def record_spawn(command: list[str], cwd: str, log_path: str) -> int:
        spawned.append((command, cwd, log_path))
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
    [(command, cwd, recorded_log_path)] = spawned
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
    assert recorded_log_path == log_path
    assert os.listdir(logs) == []


def test_detached_command_drops_only_the_detach_flag() -> None:
    command = flow_detach.detached_command(["flow", "--detach", "x.json", "--detach", "--checkpoint", "c"])
    assert command == [sys.executable, "-m", "sandbox_executor.cli", "flow", "x.json", "--checkpoint", "c"]


def test_detach_refuses_when_the_slug_cannot_be_resolved(tmp_path: Any, capsys: pytest.CaptureFixture[str]) -> None:
    intent_file = _write_intent(tmp_path, None)
    argv = ["--flow-log-dir", str(tmp_path / "logs"), "flow", intent_file, "--detach"]
    args = build_parser().parse_args(argv)
    spawned: list[list[str]] = []

    def record_spawn(command: list[str], cwd: str, log_path: str) -> int:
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


def _spawn_into_log(tmp_path: Any, monkeypatch: pytest.MonkeyPatch, slug: str, child_body: str) -> Any:
    # why: an inherited PYTHONPATH may name another checkout, so the child must import the code under test
    monkeypatch.setenv("PYTHONPATH", str(Path(flow_detach.__file__).parents[3]))
    # why: an ambient PYTHONUNBUFFERED would hide block-buffered child output in the log
    monkeypatch.delenv("PYTHONUNBUFFERED", raising=False)
    intent_file = _write_intent(tmp_path, slug)
    logs = tmp_path / "logs"
    logs.mkdir()
    log_path = logs / f"{slug}.log"
    log_path.write_text("earlier line\n", encoding="utf-8")
    child_script = (
        f"intent_file, logs = {intent_file!r}, {str(logs)!r}\n"
        "import argparse, os, subprocess, sys\n"
        "from sandbox_executor.flow_run_log import recording_flow_run\n" + child_body
    )
    pid = flow_detach.spawn_detached_flow(
        [sys.executable, "-c", child_script], cwd=str(tmp_path), log_path=str(log_path)
    )
    assert isinstance(pid, int)
    assert pid > 0
    assert pid != os.getpid()
    return log_path


def test_spawn_detached_flow_logs_each_recorded_and_grandchild_line_once(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    log_path = _spawn_into_log(
        tmp_path,
        monkeypatch,
        "once-flow",
        "args = argparse.Namespace(command='flow', intent_file=intent_file, flow_log_dir=logs)\n"
        "with recording_flow_run(args, sys.argv):\n"
        "    print('hello-out')\n"
        "    print('hello-err', file=sys.stderr)\n"
        "    subprocess.run([sys.executable, '-c', 'print(\"hello-grandchild\")'], check=True)\n",
    )
    text = _wait_for_log_text(log_path, "END exit_code=")
    lines = text.splitlines()
    assert lines[0] == "earlier line"
    assert lines.count("hello-out") == 1
    assert lines.count("hello-err") == 1
    assert lines.count("hello-grandchild") == 1
    assert lines.index("hello-out") < lines.index("hello-grandchild") < len(lines) - 1


def test_spawn_detached_flow_logs_a_refusal_raised_by_the_child_once(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    log_path = _spawn_into_log(
        tmp_path,
        monkeypatch,
        "refused-flow",
        "from sandbox_executor.cli import main\n"
        "from sandbox_executor.cli.commands import flow as flow_command\n"
        "from sandbox_executor.exit_errors import HolonExitError\n"
        "def refuse(args):\n"
        "    raise HolonExitError('detached-refusal-message', exit_code=3)\n"
        "flow_command.run = refuse\n"
        "main(['--flow-log-dir', logs, 'flow', intent_file])\n",
    )
    text = _wait_for_log_text(log_path, "detached-refusal-message")
    assert text.count("detached-refusal-message") == 1
    assert "END exit_code=3" in text


def test_spawn_detached_flow_starts_a_new_session_with_no_stdin(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    popen_calls: list[dict[str, Any]] = []

    def record_popen(command: list[str], **kwargs: Any) -> SimpleNamespace:
        popen_calls.append(kwargs)
        return SimpleNamespace(pid=77)

    monkeypatch.setattr(flow_detach.subprocess, "Popen", record_popen)
    pid = flow_detach.spawn_detached_flow(["x"], cwd=str(tmp_path), log_path=str(tmp_path / "l.log"))
    assert pid == 77
    [kwargs] = popen_calls
    assert kwargs["start_new_session"] is True
    assert kwargs["stdin"] is subprocess.DEVNULL
    assert kwargs["stdout"].name == str(tmp_path / "l.log")
    assert kwargs["stderr"] is subprocess.STDOUT
    assert kwargs["close_fds"] is True
    assert kwargs["cwd"] == str(tmp_path)
