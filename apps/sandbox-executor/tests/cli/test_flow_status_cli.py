from __future__ import annotations

import json
import os
import subprocess
from typing import Any

import pytest
from sandbox_executor import flow_run_rows
from sandbox_executor.cli import main
from sandbox_executor.cli.commands import flow_status


def _append_row(log_dir: Any, slug: str, attempt: int, started_at: str, exit_code: int) -> None:
    row = {
        "slug": slug,
        "attempt": attempt,
        "pid": 100,
        "started_at": started_at,
        "ended_at": started_at,
        "exit_code": exit_code,
        "halt_kind": flow_run_rows.halt_kind_for_exit_code(exit_code),
        "resume_of": attempt - 1 if attempt > 1 else None,
    }
    with open(os.path.join(str(log_dir), flow_run_rows.RUN_ROWS_FILENAME), "a", encoding="utf-8") as handle:
        handle.write(json.dumps(row) + "\n")


def test_list_mode_shows_latest_attempt_per_slug_newest_first(
    tmp_path: Any, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    # why: the list mode also prints the sub-intent branches of the ambient repository, which vary by checkout
    monkeypatch.setattr(flow_status, "_list_known_sub_intents", lambda _worktree: [])
    _append_row(tmp_path, "older", 1, "2026-01-01T00:00:00Z", 0)
    _append_row(tmp_path, "newer", 1, "2026-02-01T00:00:00Z", 3)
    _append_row(tmp_path, "newer", 2, "2026-02-02T00:00:00Z", 1)
    # why: the listing also reads the target repository's sub-intent branches, so an empty repository isolates it
    empty_repo = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", str(empty_repo)], check=True)
    with pytest.raises(SystemExit) as exit_info:
        main(["--flow-log-dir", str(tmp_path), "flow-status", "--target-worktree", str(empty_repo)])
    assert exit_info.value.code == 0
    printed = capsys.readouterr().out.splitlines()
    assert len(printed) == 2
    assert printed[0].startswith("newer  attempt=2")
    assert "exit_code=1" in printed[0]
    assert "halt_kind=halt" in printed[0]
    assert "started_at=2026-02-02T00:00:00Z" in printed[0]
    assert "ended_at=2026-02-02T00:00:00Z" in printed[0]
    assert printed[1].startswith("older  attempt=1")


def test_tail_mode_prints_last_n_lines(tmp_path: Any, capsys: pytest.CaptureFixture[str]) -> None:
    log_path = tmp_path / "tail-slug.log"
    with open(log_path, "w", encoding="utf-8") as handle:
        for index in range(10):
            handle.write(f"line {index}\n")
    _append_row(tmp_path, "tail-slug", 1, "2026-01-01T00:00:00Z", 0)
    with pytest.raises(SystemExit) as exit_info:
        main(["--flow-log-dir", str(tmp_path), "flow-status", "tail-slug", "--tail", "3"])
    assert exit_info.value.code == 0
    assert capsys.readouterr().out.splitlines() == ["line 7", "line 8", "line 9"]


def test_tail_mode_default_prints_whole_short_log(tmp_path: Any, capsys: pytest.CaptureFixture[str]) -> None:
    log_path = tmp_path / "short-slug.log"
    with open(log_path, "w", encoding="utf-8") as handle:
        handle.write("only line\n")
    _append_row(tmp_path, "short-slug", 1, "2026-01-01T00:00:00Z", 0)
    with pytest.raises(SystemExit) as exit_info:
        main(["--flow-log-dir", str(tmp_path), "flow-status", "short-slug"])
    assert exit_info.value.code == 0
    assert capsys.readouterr().out.splitlines() == ["only line"]


def test_tail_rejects_zero_and_negative_values(tmp_path: Any, capsys: pytest.CaptureFixture[str]) -> None:
    log_path = tmp_path / "bounded-slug.log"
    with open(log_path, "w", encoding="utf-8") as handle:
        handle.write("line 0\n")
    _append_row(tmp_path, "bounded-slug", 1, "2026-01-01T00:00:00Z", 0)
    for tail in ("0", "-3"):
        with pytest.raises(SystemExit) as exit_info:
            main(["--flow-log-dir", str(tmp_path), "flow-status", "bounded-slug", "--tail", tail])
        assert exit_info.value.code == 2
    assert "positive integer" in capsys.readouterr().err


def test_unknown_slug_exits_with_two(tmp_path: Any, capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exit_info:
        main(["--flow-log-dir", str(tmp_path), "flow-status", "ghost-slug"])
    assert exit_info.value.code == 2
    assert "ghost-slug" in capsys.readouterr().out


def test_empty_directory_reports_no_runs_and_exits_zero(tmp_path: Any, capsys: pytest.CaptureFixture[str]) -> None:
    empty_repo = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", str(empty_repo)], check=True)
    with pytest.raises(SystemExit) as exit_info:
        main(["--flow-log-dir", str(tmp_path), "flow-status", "--target-worktree", str(empty_repo)])
    assert exit_info.value.code == 0
    assert "no flow runs recorded" in capsys.readouterr().out


def test_missing_directory_reports_no_runs_and_exits_zero(tmp_path: Any, capsys: pytest.CaptureFixture[str]) -> None:
    missing = tmp_path / "does-not-exist"
    empty_repo = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", str(empty_repo)], check=True)
    with pytest.raises(SystemExit) as exit_info:
        main(["--flow-log-dir", str(missing), "flow-status", "--target-worktree", str(empty_repo)])
    assert exit_info.value.code == 0
    assert "no flow runs recorded" in capsys.readouterr().out
