from __future__ import annotations

import argparse
import json
import logging
import os
import subprocess
import sys
import threading
from io import StringIO
from typing import Any

import pytest
from sandbox_executor import flow_run_log, flow_run_rows
from sandbox_executor.cli.logging import configure_cli_logging


def _flow_args(**overrides: Any) -> argparse.Namespace:
    base: dict[str, Any] = {
        "command": "flow",
        "intent_file": None,
        "checkpoint": None,
        "from_stage": None,
        "flow_log_dir": None,
        "target_worktree": None,
    }
    base.update(overrides)
    return argparse.Namespace(**base)


def _write_json(path: Any, data: dict[str, Any]) -> str:
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(data, handle)
    return str(path)


def test_first_launch_records_block_tee_and_end_line(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    log_dir = tmp_path / "logs"
    intent_file = _write_json(tmp_path / "intent.json", {"slug": "launch-slug"})
    terminal_out, terminal_err = StringIO(), StringIO()
    monkeypatch.setattr(sys, "stdout", terminal_out)
    monkeypatch.setattr(sys, "stderr", terminal_err)
    argv = ["holon", "flow"]
    with flow_run_log.recording_flow_run(_flow_args(intent_file=intent_file, flow_log_dir=str(log_dir)), argv):
        print("out text")
        print("err text", file=sys.stderr)
    log_text = (log_dir / "launch-slug.log").read_text(encoding="utf-8")
    assert "LAUNCH" in log_text
    assert f"pid={os.getpid()}" in log_text
    assert "argv=['holon', 'flow']" in log_text
    assert "out text" in log_text
    assert "err text" in log_text
    assert "END exit_code=0" in log_text
    assert terminal_out.getvalue() == "out text\n"
    assert terminal_err.getvalue() == "err text\n"
    rows = flow_run_rows.read_run_rows(str(log_dir))
    assert len(rows) == 1
    assert rows[0]["slug"] == "launch-slug"
    assert rows[0]["attempt"] == 1
    assert rows[0]["exit_code"] == 0
    assert rows[0]["halt_kind"] == "none"
    assert rows[0]["resume_of"] is None


def test_resume_block_reads_slug_from_checkpoint(tmp_path: Any) -> None:
    log_dir = tmp_path / "logs"
    checkpoint_file = _write_json(tmp_path / "checkpoint.json", {"intent_slug": "resume-slug"})
    with flow_run_log.recording_flow_run(
        _flow_args(checkpoint=checkpoint_file, from_stage="plan", flow_log_dir=str(log_dir)), ["holon", "flow"]
    ):
        pass
    log_text = (log_dir / "resume-slug.log").read_text(encoding="utf-8")
    assert "RESUME" in log_text
    assert "LAUNCH" not in log_text


def test_resume_block_reads_nested_intent_slug_from_checkpoint(tmp_path: Any) -> None:
    log_dir = tmp_path / "logs"
    checkpoint_file = _write_json(tmp_path / "checkpoint.json", {"intent": {"slug": "nested-slug"}})
    with flow_run_log.recording_flow_run(
        _flow_args(checkpoint=checkpoint_file, flow_log_dir=str(log_dir)), ["holon", "flow"]
    ):
        pass
    assert (log_dir / "nested-slug.log").exists()


def test_unrecordable_slug_does_not_record_or_fail(tmp_path: Any) -> None:
    log_dir = tmp_path / "logs"
    intent_file = _write_json(tmp_path / "intent.json", {"title": "no slug here"})

    def body() -> int:
        return 7

    with flow_run_log.recording_flow_run(
        _flow_args(intent_file=intent_file, flow_log_dir=str(log_dir)), ["holon", "flow"]
    ):
        assert body() == 7
    assert not log_dir.exists()


def test_system_exit_code_reaches_end_line(tmp_path: Any) -> None:
    log_dir = tmp_path / "logs"
    intent_file = _write_json(tmp_path / "intent.json", {"slug": "parked-slug"})
    with (
        pytest.raises(SystemExit),
        flow_run_log.recording_flow_run(
            _flow_args(intent_file=intent_file, flow_log_dir=str(log_dir)), ["holon", "flow"]
        ),
    ):
        sys.exit(3)
    log_text = (log_dir / "parked-slug.log").read_text(encoding="utf-8")
    assert "END exit_code=3" in log_text
    rows = flow_run_rows.read_run_rows(str(log_dir))
    assert rows[0]["exit_code"] == 3
    assert rows[0]["halt_kind"] == "limit_parked"


def test_logging_inside_wrapped_run_reaches_terminal_and_log(tmp_path: Any, capsys: pytest.CaptureFixture[str]) -> None:
    configure_cli_logging()
    log_dir = tmp_path / "logs"
    intent_file = _write_json(tmp_path / "intent.json", {"slug": "logged-slug"})
    logger = logging.getLogger("sandbox_executor.flow_run_log_test")
    logger.setLevel(logging.INFO)
    argv = ["holon", "flow"]
    with flow_run_log.recording_flow_run(_flow_args(intent_file=intent_file, flow_log_dir=str(log_dir)), argv):
        logger.info("tee-me")
    captured = capsys.readouterr()
    log_text = (log_dir / "logged-slug.log").read_text(encoding="utf-8")
    assert "tee-me" in captured.err
    assert "tee-me" in log_text


def test_attempt_numbering_halt_kinds_and_malformed_line_skipping(tmp_path: Any) -> None:
    log_dir = str(tmp_path)
    first = flow_run_rows.append_run_row(
        log_dir,
        flow_run_rows.RunAttempt(slug="counted", pid=10, started_at="s1", ended_at="e1", exit_code=0),
    )
    second = flow_run_rows.append_run_row(
        log_dir,
        flow_run_rows.RunAttempt(slug="counted", pid=11, started_at="s2", ended_at="e2", exit_code=3),
    )
    other = flow_run_rows.append_run_row(
        log_dir,
        flow_run_rows.RunAttempt(slug="other", pid=12, started_at="s3", ended_at="e3", exit_code=1),
    )
    assert (first["attempt"], first["resume_of"]) == (1, None)
    assert (second["attempt"], second["resume_of"]) == (2, 1)
    assert other["attempt"] == 1
    assert flow_run_rows.halt_kind_for_exit_code(0) == "none"
    assert flow_run_rows.halt_kind_for_exit_code(3) == "limit_parked"
    assert flow_run_rows.halt_kind_for_exit_code(1) == "halt"
    assert flow_run_rows.halt_kind_for_exit_code(4) == "none"
    with open(os.path.join(log_dir, flow_run_rows.RUN_ROWS_FILENAME), "a", encoding="utf-8") as handle:
        handle.write("{malformed\n")
    rows = flow_run_rows.read_run_rows(log_dir)
    assert [row["slug"] for row in rows] == ["counted", "counted", "other"]


def test_concurrent_appends_keep_attempt_numbers_unique(tmp_path: Any) -> None:
    log_dir = str(tmp_path)
    barrier = threading.Barrier(8)
    attempts: list[dict[str, Any]] = []
    attempts_lock = threading.Lock()

    def append() -> None:
        barrier.wait(timeout=10)
        row = flow_run_rows.append_run_row(
            log_dir,
            flow_run_rows.RunAttempt(slug="raced", pid=1, started_at="s", ended_at="e", exit_code=0),
        )
        with attempts_lock:
            attempts.append(row)

    threads = [threading.Thread(target=append) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    numbers = sorted(int(row["attempt"]) for row in attempts)
    assert numbers == list(range(1, 9))
    assert len({row["attempt"] for row in attempts}) == 8


def test_explicit_flow_log_dir_wins_over_worktree(tmp_path: Any) -> None:
    args = _flow_args(flow_log_dir="/somewhere/logs", target_worktree=str(tmp_path))
    assert flow_run_log.resolve_flow_log_directory(args) == "/somewhere/logs"


def test_default_directory_resolves_under_git_common_dir(tmp_path: Any) -> None:
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    args = _flow_args(target_worktree=str(tmp_path))
    resolved = flow_run_log.resolve_flow_log_directory(args)
    assert resolved == os.path.join(os.path.realpath(tmp_path / ".git"), flow_run_log.LOG_DIRECTORY_NAME)


def test_directory_outside_git_repository_is_not_recorded(tmp_path: Any) -> None:
    args = _flow_args(target_worktree=str(tmp_path))
    assert flow_run_log.resolve_flow_log_directory(args) is None
