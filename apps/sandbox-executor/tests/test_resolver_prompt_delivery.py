from __future__ import annotations

import errno
import os
import sys
from pathlib import Path
from typing import Any

from sandbox_executor.turns import TurnResult, run_turn

ARGUMENT_LIST_TOO_LONG = os.strerror(errno.E2BIG)


def _refuse_to_start(*_args: Any, **_kwargs: Any) -> None:
    raise OSError(errno.E2BIG, ARGUMENT_LIST_TOO_LONG, "agent")


def _refused_turn() -> TurnResult:
    return run_turn(["agent", "prompt"], popen_factory=_refuse_to_start)


def test_a_refused_start_records_the_operating_system_error() -> None:
    result = _refused_turn()

    assert result.returncode == 127
    assert result.stderr.startswith("Failed to start agent: ")
    assert result.start_error == ARGUMENT_LIST_TOO_LONG


def test_a_start_error_without_an_errno_keeps_the_exception_text() -> None:
    def refuse(*_args: Any, **_kwargs: Any) -> None:
        raise OSError("no process slots")

    assert run_turn(["agent"], popen_factory=refuse).start_error == "no process slots"


def test_a_missing_command_records_a_start_error(tmp_path: Path) -> None:
    result = run_turn([str(tmp_path / "no-such-agent")])

    assert result.returncode == 127
    assert result.start_error == os.strerror(errno.ENOENT)


def test_a_started_process_that_fails_has_no_start_error() -> None:
    result = run_turn([sys.executable, "-c", "raise SystemExit(3)"], poll_interval=0.01)

    assert result.returncode == 3
    assert result.start_error is None
