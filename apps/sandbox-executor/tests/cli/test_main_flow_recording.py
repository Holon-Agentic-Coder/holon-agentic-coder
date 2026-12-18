from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Any

import pytest
from sandbox_executor import flow_run_rows
from sandbox_executor.cli import main
from sandbox_executor.cli.commands import flow as flow_command
from sandbox_executor.cli.commands import stats as stats_command
from sandbox_executor.cli.main import build_parser


def _write_intent(tmp_path: Any, slug: str) -> str:
    path = tmp_path / "intent.json"
    with open(path, "w", encoding="utf-8") as handle:
        json.dump({"slug": slug}, handle)
    return str(path)


def test_flow_command_writes_log_block_and_run_row(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    log_dir = tmp_path / "logs"
    intent_file = _write_intent(tmp_path, "main-recorded")

    def stub_run(args: argparse.Namespace) -> int:
        print("flow ran")
        return 0

    monkeypatch.setattr(flow_command, "run", stub_run)
    with pytest.raises(SystemExit) as exit_info:
        main(["--flow-log-dir", str(log_dir), "flow", intent_file])
    assert exit_info.value.code == 0

    log_text = (log_dir / "main-recorded.log").read_text(encoding="utf-8")
    assert "LAUNCH" in log_text
    assert "flow ran" in log_text
    assert "END exit_code=0" in log_text
    rows = flow_run_rows.read_run_rows(str(log_dir))
    assert len(rows) == 1
    assert rows[0]["slug"] == "main-recorded"


def test_non_flow_command_writes_nothing(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    log_dir = tmp_path / "logs"

    def stub_run(args: argparse.Namespace) -> int:
        return 0

    monkeypatch.setattr(stats_command, "run", stub_run)
    with pytest.raises(SystemExit) as exit_info:
        main(["--flow-log-dir", str(log_dir), "stats"])
    assert exit_info.value.code == 0
    assert not log_dir.exists()


def test_parked_exit_code_unchanged_and_recorded(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    log_dir = tmp_path / "logs"
    intent_file = _write_intent(tmp_path, "parked-flow")

    def stub_run(args: argparse.Namespace) -> int:
        sys.exit(3)

    monkeypatch.setattr(flow_command, "run", stub_run)
    with pytest.raises(SystemExit) as exit_info:
        main(["--flow-log-dir", str(log_dir), "flow", intent_file])
    assert exit_info.value.code == 3

    log_text = (log_dir / "parked-flow.log").read_text(encoding="utf-8")
    assert "END exit_code=3" in log_text
    rows = flow_run_rows.read_run_rows(str(log_dir))
    assert rows[0]["halt_kind"] == "limit_parked"


def test_zero_exit_flow_command_does_not_raise(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    log_dir = tmp_path / "logs"
    intent_file = _write_intent(tmp_path, "clean-flow")

    def stub_run(args: argparse.Namespace) -> int:
        return 0

    monkeypatch.setattr(flow_command, "run", stub_run)
    with pytest.raises(SystemExit) as exit_info:
        main(["--flow-log-dir", str(log_dir), "flow", intent_file])
    assert exit_info.value.code == 0
    assert os.path.exists(os.path.join(str(log_dir), flow_run_rows.RUN_ROWS_FILENAME))


def test_flow_log_dir_option_is_top_level() -> None:
    args = build_parser().parse_args(["--flow-log-dir", "/chosen", "stats"])
    assert args.flow_log_dir == "/chosen"
