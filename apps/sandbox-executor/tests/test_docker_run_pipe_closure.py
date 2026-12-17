from __future__ import annotations

import logging
import os
import time
from collections.abc import Iterator
from pathlib import Path

import pytest
from sandbox_executor.launcher import run_tracking

_SCRIPTED_CLIENT = """#!/bin/sh
cat > "$RECORDED_STDIN_PATH"
exit 0
"""

RETURN_CEILING_SECONDS = 1.0

PAYLOAD = b"holon pipe-closure payload\n"


def _install_scripted_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    docker = bin_dir / "docker"
    docker.write_text(_SCRIPTED_CLIENT, encoding="utf-8")
    docker.chmod(0o755)
    recorded = tmp_path / "stdin.bytes"
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("RECORDED_STDIN_PATH", str(recorded))
    return recorded


@pytest.fixture
def tracked_run() -> Iterator[None]:
    run_tracking.start_run("pipe-closure", "pipe-closure-run")
    yield
    run_tracking.end_run()


def _run_scripted_client(stdin_payload: bytes | None) -> tuple[int, float]:
    identity_args = run_tracking.container_identity_args("executor")
    started = time.monotonic()
    code = run_tracking.run_tracked(["docker", "run", "--rm", "-i", *identity_args, "img"], stdin_payload=stdin_payload)
    return code, time.monotonic() - started


def _assert_prompt_clean_exit(code: int, elapsed: float, caplog: pytest.LogCaptureFixture) -> None:
    assert code == 0
    # why: the fake client exits on stdin EOF, so a return below the ceiling proves the 15s
    # why: entered state=removing grace window was never entered.
    assert elapsed < RETURN_CEILING_SECONDS
    run = run_tracking.active_run()
    assert run is not None
    assert run.pending_removal_containers == []
    assert [record for record in caplog.records if record.levelno >= logging.WARNING] == []


def test_client_without_payload_sees_end_of_input_immediately(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    tracked_run: None,
) -> None:
    recorded = _install_scripted_client(tmp_path, monkeypatch)
    with caplog.at_level(logging.INFO, logger=run_tracking.__name__):
        code, elapsed = _run_scripted_client(stdin_payload=None)
    _assert_prompt_clean_exit(code, elapsed, caplog)
    assert recorded.read_bytes() == b""


def test_untracked_run_still_forwards_stdin_payload(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # why: the untracked early-return branch must not silently drop a caller-supplied payload.
    recorded = _install_scripted_client(tmp_path, monkeypatch)
    assert run_tracking.active_run() is None
    code = run_tracking.run_tracked(["docker", "run", "-i", "img"], stdin_payload=PAYLOAD)
    assert code == 0
    assert recorded.read_bytes() == PAYLOAD


def test_client_receives_payload_then_pipe_closes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    tracked_run: None,
) -> None:
    recorded = _install_scripted_client(tmp_path, monkeypatch)
    with caplog.at_level(logging.INFO, logger=run_tracking.__name__):
        code, elapsed = _run_scripted_client(stdin_payload=PAYLOAD)
    _assert_prompt_clean_exit(code, elapsed, caplog)
    assert recorded.read_bytes() == PAYLOAD
